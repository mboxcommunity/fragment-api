"""Fragment API — REST server (stdlib only).

Hosts the local-signing Fragment API designed in ../SPEC.md:
  GET  /health
  GET  /api/v1/prices                 (house session; 503 if unconfigured)
  GET  /api/v1/commission/rates
  POST /api/v1/session                {cookies, account, api_key?} -> token
                                      (no API key needed; keys optional)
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

Envelope: {success: true, ...} | {success: false, error: {error_code,
message}} — the shape public Fragment-API clients already expect.
Run: FRAGMENT_API_DB=./api.db FRAGMENT_ORDERS_DB=./orders.db \
     FRAGMENT_FEE_WALLET=UQ… python3 server.py   (port $PORT or 8796)
"""

import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from auth import KeyStore, RateLimiter, SessionStore    # noqa: E402
from fragment_client import FragmentClient, FragmentError  # noqa: E402
from orders import OrderStore, FEE_PERCENT              # noqa: E402
from service import FragmentService, ServiceError       # noqa: E402
import webhooks                                         # noqa: E402

KEYS = KeyStore(os.environ.get("FRAGMENT_API_DB", "api.db"))
ORDERS = OrderStore(os.environ.get("FRAGMENT_ORDERS_DB", "orders.db"))
SESSIONS = SessionStore()
SERVICE = FragmentService(
    ORDERS,
    fee_wallet=os.environ.get("FRAGMENT_FEE_WALLET", ""),
    fee_percent=FEE_PERCENT)

# Keyless session creation limits (in-memory, per process).
KEYLESS_BY_COOKIE = RateLimiter(limit=10, window_s=3600)
KEYLESS_BY_IP = RateLimiter(limit=30, window_s=3600)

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


def ok(**fields):
    return {"success": True, **fields}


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
    """Prepare every item of one queue job, in order. Preparation only:
    signing + submission stay per-order in the customer's SDK."""
    jid = job["id"]
    with JOB_SESSIONS_LOCK:
        sess = JOB_SESSIONS.get(jid)
    if not sess:
        ORDERS.update_job(jid, status="failed", error="SESSION_LOST")
        return
    ORDERS.update_job(jid, status="processing")
    items = json.loads(job["items_json"])
    results = []
    for item in items:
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
                callback_url=item.get("callback_url"))
            entry.update({"status": order["status"],
                          "order_id": order["id"], "payment": payment})
        except (ServiceError, FragmentError) as e:
            entry.update({"status": "failed", "error": e.code})
        except Exception as e:  # transport-level failure (DNS/proxy/…)
            entry.update({"status": "failed",
                          "error": "FRAGMENT_UNREACHABLE",
                          "detail": str(e)[:120]})
        results.append(entry)
        ORDERS.update_job(jid, results_json=json.dumps(results))
    done = ORDERS.update_job(jid, status="completed",
                             results_json=json.dumps(results))
    if done and done.get("callback_url"):
        webhooks.fire(done["callback_url"], {
            "order_id": jid, "status": "completed", "kind": "queue",
            "detail": {"results": [
                {k: r.get(k) for k in ("product", "username", "status",
                                        "order_id", "error")}
                for r in results]}})
    with JOB_SESSIONS_LOCK:
        JOB_SESSIONS.pop(jid, None)


def queue_worker():
    """Single sequential worker: one job at a time, FIFO."""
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


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # ---------- plumbing ----------
    def log_message(self, *a):
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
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
        return (self.headers.get("CF-Connecting-IP")
                or (self.headers.get("X-Forwarded-For") or "")
                .split(",")[0].strip()
                or self.client_address[0])

    # ---------- routes ----------
    def do_GET(self):
        try:
            if self.path == "/health":
                return self._send(200, ok(status="up"))
            if self.path == "/api/v1/commission/rates":
                return self._send(200, ok(
                    kyc_percent=FEE_PERCENT, no_kyc=None,
                    note="KYC only."))
            if self.path == "/api/v1/prices":
                return self._prices()
            if self.path == "/api/v1/wallet/balance":
                s = self._session()
                if not s:
                    return self._send(401, err("UNAUTHORIZED"))
                return self._send(200, ok(
                    wallet=SERVICE.wallet_balance(s["account"])))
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
                    wallet=SERVICE.wallet_transactions(s["account"],
                                                       limit)))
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
            return self._send(400, err(e.code, e.message))
        except FragmentError as e:
            return self._send(502, err(e.code, e.message))

    def do_POST(self):
        try:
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
            return self._send(404, err("NOT_FOUND", self.path))
        except ServiceError as e:
            return self._send(400, err(e.code, e.message))
        except FragmentError as e:
            return self._send(502, err(e.code, e.message))

    # ---------- handlers ----------
    def _prices(self):
        if not HOUSE_COOKIES:
            return self._send(503, err(
                "PRICES_UNAVAILABLE", "house session not configured"))
        client = FragmentClient(HOUSE_COOKIES)
        out = {}
        for qty in (50, 100, 500, 1000):
            raw = client.stars_prices(qty)
            html = str(raw.get("cur_price") or "")
            text = re.sub(r"<[^>]+>", " ", html)
            m = re.search(r"([0-9]+(?:\.[0-9]+)?)", text)
            out[str(qty)] = {"ton": m.group(1) if m else None, "raw": html}
        return self._send(200, ok(stars_ton=out))

    def _make_session(self):
        body = self._body()
        cookies = body.get("cookies") or {}
        account = body.get("account") or {}
        api_key = body.get("api_key") or ""
        if api_key:
            customer = KEYS.lookup(api_key)
            if not customer:
                return self._send(401, err("INVALID_API_KEY"))
        else:
            # Keyless: no API key needed. The public customer id is
            # derived from the caller's own Fragment cookie, so the
            # session can only ever act on that cookie's account.
            ssid = cookies.get("stel_ssid") or ""
            if not ssid:
                return self._send(400, err("INVALID_FRAGMENT_COOKIES",
                                           "stel_ssid"))
            cookie_id = hashlib.sha256(ssid.encode()).hexdigest()
            if not KEYLESS_BY_COOKIE.allow(cookie_id) \
                    or not KEYLESS_BY_IP.allow(self._client_ip()):
                return self._send(429, err(
                    "RATE_LIMIT_EXCEEDED",
                    "keyless session creation is rate-limited"))
            customer = "pub_" + cookie_id[:16]
        missing = [k for k in ("stel_ssid", "stel_dt", "stel_token")
                   if not cookies.get(k)]
        if missing:
            return self._send(400, err("INVALID_FRAGMENT_COOKIES",
                                       ",".join(missing)))
        if not account.get("address"):
            return self._send(400, err("INVALID_ACCOUNT",
                                       "account.address required"))
        token = SESSIONS.create(customer, cookies, account)
        return self._send(200, ok(session_token=token,
                                  customer_id=customer))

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
        job = ORDERS.create_job(s["customer_id"], items,
                                callback_url=body.get("callback_url"))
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
            callback_url=body.get("callback_url"))
        return self._send(200, ok(order=public_order(order),
                                  payment=payment))

    def _eligibility(self):
        s = self._session()
        if not s:
            return self._send(401, err("UNAUTHORIZED"))
        body = self._body()
        client = FragmentClient(s["cookies"])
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
    threading.Thread(target=queue_worker, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
