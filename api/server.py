"""Fragment API — REST server (stdlib only).

Hosts the local-signing Fragment API designed in ../SPEC.md:
  GET  /health
  GET  /api/v1/prices                 (house session; 503 if unconfigured)
  GET  /api/v1/commission/rates
  POST /api/v1/session                {cookies, account} -> token +
                                      webhook_secret (keyless only;
                                      API keys retired)
  POST /api/v1/stars/buy              Bearer session -> {order, payment}
  POST /api/v1/premium/buy            Bearer session -> {order, payment}
  POST /api/v1/premium/check-eligibility
  POST /api/v1/orders/{id}/submit     {boc} -> final order
  GET  /api/v1/orders/{id}
  GET  /api/v1/orders
  GET  /api/v1/wallet/balance         session wallet's on-chain balance
  GET  /api/v1/wallet/transactions    session wallet's on-chain history
                                      via tonapi (?limit=, default 20)
  POST /api/v1/queue                  {items: [buy intents]} -> job
  GET  /api/v1/queue/{id}             job status + per-item results
  GET  /api/v1/prices/feed            cached price snapshot (polling)
  GET  /api/v1/usernames/search       marketplace search (?query=&sort=
                                      &filter=&offset_id=)
  GET  /api/v1/usernames/{slug}       item detail (auction/sale state)
  POST /api/v1/usernames/{slug}/bid   {bid, max_cost?, ...} -> order
  POST /api/v1/usernames/{slug}/buy   fixed-price buy at listed price
  GET  /api/v1/usernames/owned        session wallet's username NFTs
  POST /api/v1/usernames/{slug}/transfer  {to_address} -> transfer order
  ... same set under /api/v1/numbers/... (slugs are digit strings)
  GET  /api/v1/gifts/search, /api/v1/gifts/{slug},
  POST /api/v1/gifts/{slug}/bid|buy|transfer
  POST /api/v1/ads/recharge           {account, amount} -> order

Phase 4 (Public Launch — simplified model, owner 2026-11-29):
- Keyless public access is the ONLY public mode; API keys are
  retired (session creation presenting one gets API_KEYS_RETIRED).
  The fee is per transaction only (0.01%, inside each payment).
- Flood guards: FLOOD_PER_IP_PER_HOUR per IP +
  FLOOD_PER_CUSTOMER_PER_HOUR per customer -> 429
  RATE_LIMIT_EXCEEDED (protection layer, engine/protection.py).
  Authenticated requests are metered per customer (usage_daily) and
  order lifecycle events go to an append-only audit log — both are
  internal/admin visibility; there is no public usage endpoint.
- Each session is issued a webhook_secret (returned once, in the
  session response); webhooks for that session's orders/jobs are
  HMAC-SHA256 signed with it (X-Fragment-Signature).
- On startup, queue jobs left non-terminal by a previous process are
  failed as QUEUE_INTERRUPTED (their session binding is memory-only
  and gone) and their webhooks fired — never silently stuck.
- On startup, orders left in 'submitted'/'processing' by a dead
  process are swept to 'ambiguous' (CRASH_RECOVERED) and their
  webhooks fired — a mid-submit kill can no longer strand an order
  in-flight forever (Phase 5 §5.1 fix).

Queue preparation runs up to QUEUE_PREP_CONCURRENCY items in parallel
per job; signing/submission stay per-order in the customer's SDK.

Envelope: {success: true, ...} | {success: false, error: {error_code,
message}} — the shape public Fragment-API clients already expect.
Run: FRAGMENT_API_DB=./api.db FRAGMENT_ORDERS_DB=./orders.db \
     FRAGMENT_FEE_WALLET=UQ… python3 server.py   (port $PORT or 8796)
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from auth import KeyStore, RateLimiter, SessionStore    # noqa: E402
from fragment_client import FragmentClient, FragmentError  # noqa: E402
from orders import OrderStore, FEE_PERCENT              # noqa: E402
from service import FragmentService, ServiceError       # noqa: E402
import protection                                       # noqa: E402
import webhooks                                         # noqa: E402

# Retired API-key store: kept instantiated so the historical key
# records stay readable/migrated; nothing authenticates with it.
KEYS = KeyStore(os.environ.get("FRAGMENT_API_DB", "api.db"))
ORDERS = OrderStore(os.environ.get("FRAGMENT_ORDERS_DB", "orders.db"))
SESSIONS = SessionStore()

# Audit #10: the origin sits behind a Cloudflare quick tunnel whose URL
# is a bearer locator — anyone holding it could bypass the Cloudflare
# edge (WAF/rate rules). The proxy Worker therefore attaches a shared
# secret header (Worker secret binding -> env on this host); requests
# without it are refused. Unset env = check disabled (local dev).
ORIGIN_AUTH = os.environ.get("FRAGMENT_ORIGIN_AUTH", "")
SERVICE = FragmentService(
    ORDERS,
    fee_wallet=os.environ.get("FRAGMENT_FEE_WALLET", ""),
    fee_percent=FEE_PERCENT)

# Flood guards (protection layer): per-IP and per-customer request
# caps, enforced in _gate() (+ the per-customer check at session
# creation, once the cookie identity is derived).
MAX_BODY_BYTES = 1_000_000


class BodyTooLarge(Exception):
    """Raised by _body() when Content-Length exceeds the cap."""


FLOOD_BY_IP = RateLimiter(limit=protection.FLOOD_PER_IP_PER_HOUR,
                          window_s=3600)
FLOOD_BY_CUSTOMER = RateLimiter(
    limit=protection.FLOOD_PER_CUSTOMER_PER_HOUR, window_s=3600)

# Customer identity: HMAC-SHA256(cookie value, server secret) —
# never a plain hash of the cookie; raw cookie values are never
# logged anywhere. The secret comes from the fragapi service
# environment (FRAGMENT_IDENTITY_SECRET) so it is stable across
# restarts; rotating it changes every customer id (accepted
# tradeoff — sessions are ephemeral). Without the env var (local
# dev only), an ephemeral per-process secret is generated.
IDENTITY_SECRET = os.environ.get("FRAGMENT_IDENTITY_SECRET") \
    or secrets.token_hex(32)


def _customer_id_for_cookie(ssid):
    digest = hmac.new(IDENTITY_SECRET.encode(), ssid.encode(),
                      hashlib.sha256).hexdigest()
    return "pub_" + digest[:16]


# Owner-only stats gate: the key comes from the fragapi service
# environment (FRAGMENT_ADMIN_KEY) and is never committed or
# logged. When unset, the admin route does not exist (404).
ADMIN_KEY = os.environ.get("FRAGMENT_ADMIN_KEY", "")

# Paths reachable without a session (not metered).
PUBLIC_PATHS = {"/health", "/api/v1/prices", "/api/v1/prices/feed",
                "/api/v1/commission/rates", "/api/v1/session"}

# Queue jobs need their session's cookies/account at processing time;
# cookies live in memory only, so the job -> session binding does too.
JOB_SESSIONS = {}
JOB_SESSIONS_LOCK = threading.Lock()

HOUSE_COOKIES = None
if os.environ.get("FRAGMENT_HOUSE_COOKIES"):
    try:
        HOUSE_COOKIES = json.loads(os.environ["FRAGMENT_HOUSE_COOKIES"])
    except ValueError:
        HOUSE_COOKIES = None

# Per-job parallelism for queue PREPARATION only (Fragment payment
# preparation calls). Signing + submission stay per-order in the SDK —
# a wallet's transaction sequence is never parallelized. Capped at
# the protection layer's per-customer purchase lane: preparation
# rides that lane, and running more preparations than the lane
# holds made the excess items fail CONCURRENCY_LIMIT after the
# lane's wait (Phase 5 test §5.2: 5 of 100 items dropped at 5).
QUEUE_PREP_CONCURRENCY = protection.PURCHASE_CONCURRENCY_PER_CUSTOMER

# House price cache (see _prices_snapshot): short TTL refresh, stale
# snapshots served (flagged) for up to PRICE_CACHE_MAX_STALE_S when a
# refresh fails; with no house session the feed is simply unavailable.
PRICE_CACHE_TTL_S = protection.PRICE_CACHE_TTL_S
PRICE_CACHE_MAX_STALE_S = 3600
_price_cache = {"data": None, "fetched_at": 0.0}
_price_cache_lock = threading.Lock()


def ok(**fields):
    return {"success": True, **fields}


def _normalize_slug(kind, slug):
    """Canonical item slug: usernames without '@', numbers digits
    only, gift slugs verbatim."""
    slug = (slug or "").strip()
    if kind == "username":
        return slug.lstrip("@").lower()
    if kind == "number":
        return "".join(c for c in slug if c.isdigit())
    return slug


def err(code, message=""):
    return {"success": False, "error": {"error_code": code,
                                        "message": message}}


def public_order(order):
    if not order:
        return None
    out = {k: order[k] for k in ("id", "product", "amount", "months",
                                 "username", "currency", "status",
                                 "fee_amount", "cost_amount", "error")
           if k in order}
    if order.get("detail_json"):
        try:
            out["detail"] = json.loads(order["detail_json"])
        except ValueError:
            pass
    if order.get("payment_json") and order["status"] == "prepared":
        out["payment"] = json.loads(order["payment_json"])
    return out


def public_job(job):
    if not job:
        return None
    items = json.loads(job["items_json"]) if job.get("items_json") else []
    results = json.loads(job["results_json"]) if job.get("results_json") \
        else []
    return {"id": job["id"], "status": job["status"],
            "error": job.get("error"), "items": items,
            "results": results}


def _process_job(job):
    """Prepare a queue job's items with up to QUEUE_PREP_CONCURRENCY
    preparations in flight at once. Preparation only: signing +
    submission stay per-order in the customer's SDK. Results are
    written against their own item (by index) regardless of the order
    preparations finish in; one item's failure never stalls the rest."""
    jid = job["id"]
    with JOB_SESSIONS_LOCK:
        sess = JOB_SESSIONS.get(jid)
    if not sess:
        ORDERS.update_job(jid, status="failed", error="SESSION_LOST")
        return
    ORDERS.update_job(jid, status="processing")
    items = json.loads(job["items_json"])
    results = [None] * len(items)

    def _prep(item):
        entry = {"product": item.get("product"),
                 "username": item.get("username")}
        try:
            order, payment = SERVICE.create_order(
                job["customer_id"], sess["cookies"], sess["account"],
                item.get("product") or "stars",
                item.get("username") or "",
                currency=(item.get("currency") or "TON").upper(),
                amount=item.get("amount"), months=item.get("months"),
                idempotency_key=item.get("idempotency_key"),
                max_cost=item.get("max_cost"),
                callback_url=item.get("callback_url"),
                session_id=sess.get("session_id"),
                webhook_secret=sess.get("webhook_secret"))
            entry.update({"status": order["status"],
                          "order_id": order["id"], "payment": payment})
        except (ServiceError, FragmentError) as e:
            entry.update({"status": "failed", "error": e.code})
        except Exception as e:  # transport-level failure (DNS/proxy/…)
            entry.update({"status": "failed",
                          "error": "FRAGMENT_UNREACHABLE",
                          "detail": str(e)[:120]})
        return entry

    with ThreadPoolExecutor(max_workers=QUEUE_PREP_CONCURRENCY) as pool:
        futures = {pool.submit(_prep, item): i
                   for i, item in enumerate(items)}
        for fut in as_completed(futures):
            results[futures[fut]] = fut.result()
            # Write the FULL array (nulls included): results[i] must
            # always describe items[i], even mid-processing. Filtering
            # out the unfinished entries shifted every later index.
            ORDERS.update_job(jid, results_json=json.dumps(results))
    done = ORDERS.update_job(jid, status="completed",
                             results_json=json.dumps(results))
    if done and done.get("callback_url"):
        secret = done.get("webhook_secret")
        webhooks.fire(done["callback_url"], {
            "order_id": jid, "status": "completed", "kind": "queue",
            "detail": {"results": [
                {k: r.get(k) for k in ("product", "username", "status",
                                        "order_id", "error")}
                for r in results]}}, secret=secret)
    with JOB_SESSIONS_LOCK:
        JOB_SESSIONS.pop(jid, None)


def queue_worker():
    """Single sequential worker: one job at a time, FIFO. (Items
    WITHIN a job are prepared in parallel — see _process_job.)"""
    while True:
        try:
            job = ORDERS.next_queued_job()
            if job:
                _process_job(job)
            else:
                time.sleep(2)
        except Exception as e:  # never let the worker die silently
            print(f"[queue] worker error: {str(e)[:200]}", flush=True)
            time.sleep(2)


def recover_interrupted_jobs():
    """Startup sweep: queue jobs left non-terminal by a previous
    process can never resume — their session (cookies) lived in that
    process's memory only. Fail them as QUEUE_INTERRUPTED and fire
    their webhooks so callers are never left silently stuck."""
    try:
        stale = ORDERS.interrupted_jobs()
    except Exception as e:
        print(f"[queue] recovery sweep failed: {str(e)[:160]}",
              flush=True)
        return
    for job in stale:
        done = ORDERS.update_job(job["id"], status="failed",
                                 error="QUEUE_INTERRUPTED")
        print(f"[queue] job {job['id']} marked QUEUE_INTERRUPTED "
              f"(was {job['status']})", flush=True)
        if done and done.get("callback_url"):
            secret = done.get("webhook_secret")
            webhooks.fire(done["callback_url"], {
                "order_id": job["id"], "status": "failed",
                "kind": "queue",
                "detail": {"error": "QUEUE_INTERRUPTED"}}, secret=secret)


def recover_inflight_orders():
    """Startup sweep: orders left in 'submitted'/'processing' by a
    previous process were mid-submit when it died (Phase 5 §5.1: a
    kill bypasses submit_boc's in-process exception handling, which
    was the only path to 'ambiguous'). The broadcast may have landed
    and the confirm outcome is unknowable, so — exactly like an
    in-process broadcast/confirm failure — they become 'ambiguous':
    never auto-retried, never re-paid, reconciled by order id +
    on-chain history. No fee is booked (fees book only on the
    transition into 'success'). Webhooks are fired so callers learn
    the terminal state instead of waiting on a stuck order."""
    try:
        stale = ORDERS.inflight_orders()
    except Exception as e:
        print(f"[orders] recovery sweep failed: {str(e)[:160]}",
              flush=True)
        return
    for order in stale:
        done = ORDERS.update(order["id"], status="ambiguous",
                             error="CRASH_RECOVERED")
        print(f"[orders] order {order['id']} marked ambiguous "
              f"(was {order['status']}, crash recovery)", flush=True)
        if done:
            SERVICE._notify(done)


def _fetch_prices():
    """Live house-session price scrape (the /prices data source)."""
    client = FragmentClient(HOUSE_COOKIES, lane="read")
    out = {}
    for qty in (50, 100, 500, 1000):
        raw = client.stars_prices(qty)
        html = str(raw.get("cur_price") or "")
        text = re.sub(r"<[^>]+>", " ", html)
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", text)
        out[str(qty)] = {"ton": m.group(1) if m else None, "raw": html}
    return out


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _prices_snapshot():
    """Cached house prices -> (data, fetched_at, stale) or None when
    unavailable (no house session, or refresh failing with no usable
    snapshot). Prices are NEVER invented: no snapshot, no data."""
    if not HOUSE_COOKIES:
        return None
    now = time.time()
    with _price_cache_lock:
        if _price_cache["data"] is not None \
                and now - _price_cache["fetched_at"] < PRICE_CACHE_TTL_S:
            return _price_cache["data"], _price_cache["fetched_at"], False
    try:
        data = _fetch_prices()
    except Exception:
        data = None
    with _price_cache_lock:
        if data is not None:
            _price_cache["data"] = data
            _price_cache["fetched_at"] = time.time()
            return data, _price_cache["fetched_at"], False
        if _price_cache["data"] is not None and \
                now - _price_cache["fetched_at"] \
                <= PRICE_CACHE_MAX_STALE_S:
            return _price_cache["data"], _price_cache["fetched_at"], True
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- plumbing ----------
    def log_message(self, *a):
        pass

    def _send(self, code, payload, headers=None):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY_BYTES:
            raise BodyTooLarge()
        if n == 0:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def _session(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return SESSIONS.get(auth[7:])
        return None

    def _client_ip(self):
        # Trust ONLY CF-Connecting-IP: Cloudflare overwrites it on every
        # request. X-Forwarded-For's first entry is client-controlled and
        # must never feed the rate limiter (spoofing = limit bypass +
        # unbounded limiter keys). Fall back to the direct peer.
        return (self.headers.get("CF-Connecting-IP")
                or self.client_address[0])

    def _gate(self):
        """Protection flood guards + internal usage metering, applied
        once per request before routing. Returns True when the
        request may proceed; False when a 429 was already sent.
        Per-IP guard covers every API request; the per-customer guard
        covers authenticated requests (session creation checks it
        itself, once the cookie identity is derived). Metering
        (usage_daily) is internal visibility only."""
        path = self.path.split("?", 1)[0]
        if not path.startswith("/api/v1/"):
            return True
        if not FLOOD_BY_IP.allow(self._client_ip()):
            self._send(429, err("RATE_LIMIT_EXCEEDED",
                                "per-IP flood guard"))
            return False
        if path in PUBLIC_PATHS:
            return True
        s = self._session()
        if not s:
            return True
        if not FLOOD_BY_CUSTOMER.allow(s["customer_id"]):
            self._send(429, err("RATE_LIMIT_EXCEEDED",
                                "per-customer flood guard"))
            return False
        try:
            ORDERS.bump_usage(s["customer_id"], s.get("session_id"))
        except Exception:
            pass  # metering must never break the API
        return True

    def _origin_ok(self):
        if not ORIGIN_AUTH:
            return True
        return hmac.compare_digest(
            self.headers.get("X-Origin-Auth") or "", ORIGIN_AUTH)

    # ---------- routes ----------
    def do_GET(self):
        try:
            if not self._origin_ok():
                return self._send(403, err("FORBIDDEN",
                                           "origin check failed"))
            if not self._gate():
                return
            if self.path == "/health":
                return self._send(200, ok(status="up"))
            if self.path == "/api/v1/admin/stats":
                return self._admin_stats()
            if self.path == "/api/v1/commission/rates":
                return self._send(200, ok(
                    kyc_percent=FEE_PERCENT, no_kyc=None,
                    note="KYC only."))
            if self.path == "/api/v1/prices":
                return self._prices()
            if self.path == "/api/v1/prices/feed":
                return self._prices_feed()
            if self.path == "/api/v1/wallet/balance":
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                return self._send(200, ok(
                    wallet=SERVICE.wallet_balance(s["customer_id"],
                                              s["account"])))
            if self.path.split("?", 1)[0] == "/api/v1/wallet/transactions":
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                qs = urllib.parse.parse_qs(
                    urllib.parse.urlsplit(self.path).query)
                try:
                    limit = int((qs.get("limit") or ["20"])[0])
                except ValueError:
                    return self._send(400, err(
                        "VALIDATION_ERROR", "limit must be an integer"))
                return self._send(200, ok(
                    wallet=SERVICE.wallet_transactions(s["customer_id"],
                                                       s["account"],
                                                       limit)))
            path = self.path.split("?", 1)[0]
            m = re.fullmatch(r"/api/v1/(usernames|numbers|gifts)/search",
                             path)
            if m:
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                return self._market_search(s, m.group(1))
            m = re.fullmatch(r"/api/v1/(usernames|numbers)/owned", path)
            if m:
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                kind = m.group(1)[:-1]  # usernames -> username
                return self._send(200, ok(
                    owned=SERVICE.owned_assets(s["customer_id"],
                                               s["account"], kind)))
            m = re.fullmatch(
                r"/api/v1/(usernames|numbers|gifts)/([A-Za-z0-9_.\-]+)",
                path)
            if m:
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                kind = m.group(1)[:-1]
                slug = _normalize_slug(kind, m.group(2))
                return self._send(200, ok(item=SERVICE.marketplace_info(
                    s["customer_id"], s["cookies"], kind, slug)))
            m = re.fullmatch(r"/api/v1/queue/([A-Za-z0-9_]+)", self.path)
            if m:
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                job = ORDERS.get_job(m.group(1))
                if not job or job["customer_id"] != s["customer_id"]:
                    return self._send(404, err("QUEUE_NOT_FOUND"))
                return self._send(200, ok(queue=public_job(job)))
            m = re.fullmatch(r"/api/v1/orders/([A-Za-z0-9_]+)", self.path)
            if m:
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                order = SERVICE.get_order(s["customer_id"], m.group(1))
                return self._send(200, ok(order=public_order(order)))
            if self.path == "/api/v1/orders":
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                rows = SERVICE.list_orders(s["customer_id"])
                return self._send(200, ok(
                    orders=[public_order(r) for r in rows]))
            return self._send(404, err("NOT_FOUND", self.path))
        except ServiceError as e:
            return self._send(e.http or 400, err(e.code, e.message))
        except protection.FragmentUnavailable as e:
            return self._send(503, err("FRAGMENT_UNAVAILABLE",
                                       e.message))
        except FragmentError as e:
            return self._send(502, err(e.code, e.message))

    def do_POST(self):
        try:
            if not self._origin_ok():
                return self._send(403, err("FORBIDDEN",
                                           "origin check failed"))
            if not self._gate():
                return
            if self.path == "/api/v1/session":
                return self._make_session()
            if self.path == "/api/v1/queue":
                return self._make_queue()
            m = re.fullmatch(r"/api/v1/orders/([A-Za-z0-9_]+)/submit",
                             self.path)
            if m:
                return self._submit(m.group(1))
            if self.path in ("/api/v1/stars/buy", "/api/v1/premium/buy"):
                return self._buy(premium=self.path.startswith(
                    "/api/v1/premium"))
            if self.path == "/api/v1/premium/check-eligibility":
                return self._eligibility()
            if self.path == "/api/v1/ads/recharge":
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                return self._ads_recharge(s)
            m = re.fullmatch(
                r"/api/v1/(usernames|numbers|gifts)/([A-Za-z0-9_.\-]+)"
                r"/(bid|buy|transfer)", self.path)
            if m:
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                return self._market_action(s, m.group(1)[:-1],
                                           m.group(2), m.group(3))
            return self._send(404, err("NOT_FOUND", self.path))
        except BodyTooLarge:
            return self._send(413, err("PAYLOAD_TOO_LARGE",
                                       "request body exceeds 1 MB"))
        except ServiceError as e:
            return self._send(e.http or 400, err(e.code, e.message))
        except protection.FragmentUnavailable as e:
            return self._send(503, err("FRAGMENT_UNAVAILABLE",
                                       e.message))
        except FragmentError as e:
            return self._send(502, err(e.code, e.message))

    # ---------- handlers ----------
    def _admin_stats(self):
        """Owner-only usage visibility (see OrderStore.admin_stats).
        The key is compared in constant time and the route 404s
        when no key is configured, so its existence is not
        advertised to unauthenticated callers."""
        if not ADMIN_KEY:
            return self._send(404, err("NOT_FOUND"))
        given = self.headers.get("X-Admin-Key") or ""
        if not given:
            # The stats page sends the key as a Bearer token (the
            # public proxy's CORS allow-list already covers the
            # Authorization header; X-Admin-Key is for direct use).
            auth = self.headers.get("Authorization") or ""
            if auth.startswith("Bearer "):
                given = auth[len("Bearer "):]
        if not hmac.compare_digest(given, ADMIN_KEY):
            return self._send(401, err("UNAUTHORIZED",
                                       "admin key required"))
        return self._send(200, ok(stats=ORDERS.admin_stats()))

    def _prices(self):
        snap = _prices_snapshot()
        if snap is None:
            return self._send(503, err(
                "PRICES_UNAVAILABLE",
                "house session not configured or refresh failed"))
        data, fetched_at, stale = snap
        return self._send(200, ok(stars_ton=data,
                                  fetched_at=_iso(fetched_at),
                                  stale=stale, ttl_s=PRICE_CACHE_TTL_S))

    def _prices_feed(self):
        """Polling-friendly snapshot of the house price cache."""
        snap = _prices_snapshot()
        if snap is None:
            return self._send(503, err(
                "PRICES_UNAVAILABLE",
                "house session not configured or refresh failed"))
        data, fetched_at, stale = snap
        return self._send(
            200, ok(available=True, snapshot_at=_iso(fetched_at),
                    stale=stale, ttl_s=PRICE_CACHE_TTL_S, stars_ton=data),
            headers={"Cache-Control":
                     f"public, max-age={PRICE_CACHE_TTL_S}"})

    def _market_search(self, s, plural):
        qs = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query)

        def q(name):
            v = (qs.get(name) or [None])[0]
            return v if v not in (None, "") else None

        extra = {}
        if plural == "gifts":
            for name in ("collection", "view"):
                if q(name):
                    extra[name] = q(name)
        out = SERVICE.marketplace_search(
            s["customer_id"], s["cookies"], plural,
            query=q("query") or "",
            sort=q("sort"), filter_=q("filter"),
            offset_id=q("offset_id"), extra=extra or None)
        return self._send(200, ok(**out))

    def _market_action(self, s, kind, slug_raw, action):
        slug = _normalize_slug(kind, slug_raw)
        body = self._body()
        if action == "transfer":
            to_address = body.get("to_address") or ""
            if not to_address:
                return self._send(400, err("VALIDATION_ERROR",
                                           "to_address"))
            order, payment = SERVICE.create_transfer_order(
                s["customer_id"], s["account"], kind, slug, to_address,
                nft_address=body.get("nft_address"),
                callback_url=body.get("callback_url"),
                session_id=s.get("session_id"),
            webhook_secret=s.get("webhook_secret"))
            return self._send(200, ok(order=public_order(order),
                                      payment=payment))
        order, payment = SERVICE.create_marketplace_order(
            s["customer_id"], s["cookies"], s["account"], kind, slug,
            bid_ton=body.get("bid"), buy=(action == "buy"),
            idempotency_key=body.get("idempotency_key"),
            max_cost=body.get("max_cost"),
            callback_url=body.get("callback_url"),
            session_id=s.get("session_id"),
            webhook_secret=s.get("webhook_secret"))
        return self._send(200, ok(order=public_order(order),
                                  payment=payment))

    def _ads_recharge(self, s):
        body = self._body()
        if body.get("amount") is None:
            return self._send(400, err("VALIDATION_ERROR", "amount"))
        order, payment = SERVICE.create_ads_order(
            s["customer_id"], s["cookies"], s["account"],
            body.get("account") or "", body.get("amount"),
            idempotency_key=body.get("idempotency_key"),
            max_cost=body.get("max_cost"),
            callback_url=body.get("callback_url"),
            session_id=s.get("session_id"),
            webhook_secret=s.get("webhook_secret"))
        return self._send(200, ok(order=public_order(order),
                                  payment=payment))

    def _make_session(self):
        body = self._body()
        cookies = body.get("cookies") or {}
        account = body.get("account") or {}
        if body.get("api_key"):
            # API keys are retired from the public surface (owner
            # 2026-11-29): keyless access is the only mode.
            return self._send(401, err(
                "API_KEYS_RETIRED",
                "API keys are no longer accepted; open a keyless "
                "session with your Fragment cookies instead"))
        # Keyless: the public customer id is derived from the caller's
        # own Fragment cookie, so the session can only ever act on
        # that cookie's account.
        ssid = cookies.get("stel_ssid") or ""
        if not ssid:
            return self._send(400, err("INVALID_FRAGMENT_COOKIES",
                                       "stel_ssid"))
        customer = _customer_id_for_cookie(ssid)
        if not FLOOD_BY_CUSTOMER.allow(customer):
            return self._send(429, err(
                "RATE_LIMIT_EXCEEDED",
                "per-customer flood guard"))
        missing = [k for k in ("stel_ssid", "stel_dt", "stel_token")
                   if not cookies.get(k)]
        if missing:
            return self._send(400, err("INVALID_FRAGMENT_COOKIES",
                                       ",".join(missing)))
        if not account.get("address"):
            return self._send(400, err("INVALID_ACCOUNT",
                                       "account.address required"))
        token, session = SESSIONS.create(customer, cookies, account)
        return self._send(200, ok(
            session_token=token, customer_id=customer,
            webhook_secret=session.get("webhook_secret")))

    def _make_queue(self):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        items = body.get("items")
        if not isinstance(items, list) or not items:
            return self._send(400, err("VALIDATION_ERROR",
                                       "items must be a non-empty list"))
        if len(items) > 20:
            return self._send(400, err("VALIDATION_ERROR",
                                       "at most 20 items per queue job"))
        for item in items:
            if not isinstance(item, dict) or not item.get("username") \
                    or item.get("product") not in ("stars", "premium"):
                return self._send(400, err(
                    "VALIDATION_ERROR",
                    "each item needs product (stars|premium) + username"))
        if ORDERS.count_active_jobs(s["customer_id"]) \
                >= protection.MAX_ACTIVE_JOBS_PER_CUSTOMER:
            return self._send(429, err(
                "QUEUE_FULL",
                "too many active queue jobs for this customer"))
        job = ORDERS.create_job(s["customer_id"], items,
                                callback_url=body.get("callback_url"),
                                session_id=s.get("session_id"),
            webhook_secret=s.get("webhook_secret"))
        with JOB_SESSIONS_LOCK:
            JOB_SESSIONS[job["id"]] = s
        return self._send(200, ok(queue=public_job(job)))

    def _buy(self, premium):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        username = body.get("username") or ""
        if not username:
            return self._send(400, err("VALIDATION_ERROR", "username"))
        order, payment = SERVICE.create_order(
            s["customer_id"], s["cookies"], s["account"],
            "premium" if premium else "stars", username,
            currency=(body.get("currency") or "TON").upper(),
            amount=body.get("amount"), months=body.get("months"),
            idempotency_key=body.get("idempotency_key"),
            max_cost=body.get("max_cost"),
            callback_url=body.get("callback_url"),
            session_id=s.get("session_id"),
            webhook_secret=s.get("webhook_secret"))
        return self._send(200, ok(order=public_order(order),
                                  payment=payment))

    def _eligibility(self):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        client = FragmentClient(s["cookies"], lane="read")
        found = client.search_premium_recipient(
            body.get("username") or "", int(body.get("months") or 3))
        return self._send(200, ok(eligible=bool(found), found=found))

    def _submit(self, order_id):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        order = SERVICE.submit_boc(s["customer_id"], s["cookies"],
                                   s["account"], order_id,
                                   body.get("boc") or "")
        return self._send(200, ok(order=public_order(order)))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8796"))
    recover_interrupted_jobs()
    recover_inflight_orders()
    threading.Thread(target=queue_worker, daemon=True).start()
    Handler.timeout = 30  # Slowloris guard: drop stalled connections
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
