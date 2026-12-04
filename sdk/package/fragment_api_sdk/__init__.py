"""Fragment API — Python SDK with local signing.

The seed is used ONLY on this machine: to derive the TON account object
(public parts are sent to the API) and to sign prepared payments after
the full verification checklist passes. It is never transmitted.

Signing/derivation run through the bundled Node helper (ton_helper.mjs,
@ton/ton) — Node 18+ must be available. Spend limits are MANDATORY:
nothing is signed until the caller sets per-order limits.

Usage:
    api = FragmentAPI(cookies={...}, seed="24 words…",
                      max_ton_per_order=5_000_000_000)
    order = api.buy_stars("@durov", 100)      # verified + signed locally

No API key is needed — sessions are keyless (your Fragment cookies
are the credential). API keys are retired: the server rejects any
request that presents one. Each session is issued a webhook_secret
at creation (see api.webhook_secret) for verifying webhook
deliveries.
"""

import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

try:
    from . import verify as _verify  # packaged layout (PyPI)
except ImportError:  # repo layout: shared checklist lives in ../engine
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
    import verify as _verify  # noqa: E402

DEFAULT_BASE = "https://fragment-api.mboxcommunity.org"
HELPER = os.path.join(os.path.dirname(__file__), "ton_helper.mjs")
if not os.path.exists(HELPER):  # repo layout fallback
    HELPER = os.path.join(os.path.dirname(__file__), "..", "engine",
                          "ton_helper.mjs")

# Explicit browser-like User-Agent: Cloudflare at our zone edge
# returns 1010/403 to urllib's default UA (found 2026-11-29 during
# wallet-transactions verification).
SDK_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# Our service fee wallet, pinned in the SDK (a server can never rename
# it): the operator's Fragment wallet.
PINNED_SERVICE_WALLETS = {
    "UQC3YLJkrL4hWykTbLNfR0oGjDm95f2wBhmllW5GdItX7fTA",
}


class SDKError(Exception):
    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def verify_webhook_signature(body, signature, secret):
    """Verify a webhook delivery's X-Fragment-Signature header.

    body: the RAW request body exactly as received (bytes, or str —
    encoded as UTF-8). signature: the X-Fragment-Signature header
    value ("sha256=<hex>"). secret: the session's webhook_secret
    (returned once at session creation; the SDK stores it as
    api.webhook_secret). Returns True only on an exact HMAC-SHA256
    match."""
    if isinstance(body, str):
        body = body.encode()
    if not signature or not secret:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature).strip())


class WebhookReplayGuard:
    """Verify webhook deliveries AND reject replays.

    verify_webhook_signature() alone proves a delivery is genuine —
    but a captured genuine delivery could be re-POSTed later and
    would verify again. This guard adds the two checks that stop
    that:

    - freshness: the payload's signed `ts` must be within max_age_s
      of now (default 300s — the service's delivery retries finish
      within ~30 seconds, so 5 minutes covers every retry while
      keeping the replay window small);
    - dedupe: the payload's signed `event_id` must not have been
      accepted before. Ids are kept for retention_s (default 24h).

    Usage:
        guard = WebhookReplayGuard()
        event = guard.verify(raw_body, request.headers[
            "X-Fragment-Signature"], WEBHOOK_SECRET)
        if event is None:
            reject(guard.last_reject)   # e.g. "DUPLICATE"
        # ... act on event["order_id"] / event["status"]

    `store` is any mutable mapping of event_id -> expiry (unix s).
    The default is an in-memory dict — fine for a single process.
    In production pass a persistent mapping (a database table, a
    Redis-backed dict, ...) so dedupe survives restarts, and keep
    entries for at least 24 hours.

    Deliveries from before event ids existed (no event_id/ts in the
    payload) are accepted once their signature verifies — dedupe is
    impossible for them; confirm important ones with
    GET /api/v1/orders/{id} instead.
    """

    def __init__(self, max_age_s=300, retention_s=24 * 3600,
                 store=None):
        self.max_age_s = max_age_s
        self.retention_s = retention_s
        self._seen = store if store is not None else {}
        self.last_reject = None

    def _reject(self, code):
        self.last_reject = code
        return None

    def verify(self, body, signature, secret):
        """Return the parsed event dict for a genuine, fresh,
        not-yet-seen delivery; otherwise None (see last_reject)."""
        self.last_reject = None
        if not verify_webhook_signature(body, signature, secret):
            return self._reject("BAD_SIGNATURE")
        try:
            event = json.loads(body)
        except Exception:
            return self._reject("MALFORMED")
        if not isinstance(event, dict):
            return self._reject("MALFORMED")
        event_id = event.get("event_id")
        ts = event.get("ts")
        if not event_id or not isinstance(ts, (int, float)):
            return event  # legacy delivery: signature-verified only
        now = time.time()
        if ts > now + self.max_age_s or now - ts > self.max_age_s:
            return self._reject("STALE")
        for k in [k for k, exp in list(self._seen.items())
                  if exp <= now]:
            del self._seen[k]
        if event_id in self._seen:
            return self._reject("DUPLICATE")
        self._seen[event_id] = now + self.retention_s
        return event


def _helper(cmd, payload):
    out = subprocess.run(["node", HELPER, cmd, json.dumps(payload)],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise SDKError("TON_HELPER_FAILED", (out.stderr or out.stdout)[:200])
    return json.loads(out.stdout)


def _tonapi_get(path):
    req = urllib.request.Request("https://tonapi.io/v2" + path)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", SDK_UA)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _tonapi_seqno(address_friendly):
    data = _tonapi_get(f"/blockchain/accounts/{address_friendly}")
    return int(data.get("seqno") or 0)


class FragmentAPI:
    def __init__(self, api_key=None, cookies=None, seed=None,
                 wallet_type="v4r2",
                 base=DEFAULT_BASE, max_ton_per_order=None,
                 max_usdt_per_order=None, max_fee_percent=1.0):
        if max_ton_per_order is None and max_usdt_per_order is None:
            raise SDKError("LIMITS_REQUIRED",
                           "set max_ton_per_order / max_usdt_per_order")
        if not cookies or not seed:
            raise SDKError("VALIDATION_ERROR",
                           "cookies and seed are required")
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.cookies = cookies
        self.seed = seed
        self.wallet_type = wallet_type
        self.max_ton_per_order = max_ton_per_order
        self.max_usdt_per_order = max_usdt_per_order
        self.max_fee_percent = max_fee_percent
        self._session_token = None
        self.webhook_secret = None  # set by _open_session()
        acct = _helper("derive", {"seed": seed, "wallet_type": wallet_type})
        self.account = {"address": acct["address"],
                        "chain": "-239",
                        "walletStateInit": acct["state_init"],
                        "publicKey": acct["public_key"]}
        self._account_full = acct

    # ---------- HTTP ----------
    def _call(self, method, path, body=None, auth=False):
        req = urllib.request.Request(self.base + path, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", SDK_UA)
        if auth:
            if not self._session_token:
                self._open_session()
            req.add_header("Authorization", f"Bearer {self._session_token}")
        data = json.dumps(body).encode() if body is not None else None
        try:
            with urllib.request.urlopen(req, data=data, timeout=60) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                payload = json.loads(raw)
            except ValueError:
                raise SDKError("HTTP_ERROR", f"status {e.code}")
            err = payload.get("error") or {}
            raise SDKError(err.get("error_code", "HTTP_ERROR"),
                           err.get("message", ""))
        except Exception as e:
            raise SDKError("NETWORK_ERROR", str(e)[:200])

    def _open_session(self):
        # Keyless only — API keys are retired; the server rejects a
        # request that presents one (API_KEYS_RETIRED), so the SDK
        # never sends the legacy api_key argument any more.
        body = {"cookies": self.cookies, "account": self.account}
        out = self._call("POST", "/api/v1/session", body)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "AUTH_FAILED"),
                           err.get("message", ""))
        self._session_token = out["session_token"]
        # Session-scoped webhook secret (issued once, at creation):
        # webhooks for this session's orders are signed with it.
        # Verify deliveries with verify_webhook_signature(body,
        # signature, api.webhook_secret).
        self.webhook_secret = out.get("webhook_secret")

    # ---------- public ----------
    def buy_stars(self, username, amount, currency="TON",
                  idempotency_key=None, max_cost=None, callback_url=None):
        return self._buy("stars", username, currency,
                         amount=int(amount), months=None,
                         idempotency_key=idempotency_key,
                         max_cost=max_cost, callback_url=callback_url)

    def buy_premium(self, username, months, currency="TON",
                    idempotency_key=None, max_cost=None,
                    callback_url=None):
        return self._buy("premium", username, currency,
                         amount=None, months=int(months),
                         idempotency_key=idempotency_key,
                         max_cost=max_cost, callback_url=callback_url)

    def get_order(self, order_id):
        out = self._call("GET", f"/api/v1/orders/{order_id}", auth=True)
        return out.get("order")

    def wallet_balance(self):
        """On-chain TON + USDT balance of your session wallet."""
        out = self._call("GET", "/api/v1/wallet/balance", auth=True)
        return out.get("wallet")

    def wallet_transactions(self, limit=20):
        """On-chain transfer history of your session wallet (tonapi).

        Fragment exposes no history API, so the history is read from
        the blockchain for your wallet's address. Returns the wallet
        object: {address, transactions: [{timestamp, lt, hash,
        direction, counterparty, ton_amount / usdt_amount (+ raw
        forms), …}], count, source}. Transfers to or from Fragment's
        pinned addresses carry "fragment": true and
        "kind": "fragment_payment". limit: 1–100 recent events."""
        out = self._call(
            "GET", f"/api/v1/wallet/transactions?limit={int(limit)}",
            auth=True)
        return out.get("wallet")

    def create_queue(self, items, callback_url=None):
        """Queue several buy intents for preparation. The server
        prepares up to 5 items of a job in parallel; signing +
        submission stay per-order (see sign_prepared).

        items: [{"product": "stars"|"premium", "username": …,
                 "amount"|"months": …, "currency": …, "max_cost": …,
                 "callback_url": …}, …]
        Returns the job; poll get_queue() — each prepared order still
        needs signing + submission (see the buy flow).
        """
        out = self._call("POST", "/api/v1/queue",
                         {"items": items, "callback_url": callback_url},
                         auth=True)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "QUEUE_FAILED"),
                           err.get("message", ""))
        return out.get("queue")

    def get_queue(self, job_id):
        out = self._call("GET", f"/api/v1/queue/{job_id}", auth=True)
        return out.get("queue")

    # ---------- prices ----------
    def prices(self):
        """House-session Stars prices (cached server-side)."""
        out = self._call("GET", "/api/v1/prices")
        return out

    def prices_feed(self):
        """Polling snapshot: {available, snapshot_at, stale, ttl_s,
        stars_ton}. Raises SDKError PRICES_UNAVAILABLE when the house
        session is absent/expired — prices are never invented."""
        out = self._call("GET", "/api/v1/prices/feed")
        return out

    # ---------- marketplace: usernames / numbers / gifts ----------
    def search_usernames(self, query="", sort=None, filter=None,
                         offset_id=None):
        return self._search("usernames", query, sort, filter, offset_id)

    def search_numbers(self, query="", sort=None, filter=None,
                       offset_id=None):
        return self._search("numbers", query, sort, filter, offset_id)

    def search_gifts(self, query="", sort=None, filter=None,
                     offset_id=None, collection=None, view=None):
        extra = {}
        if collection:
            extra["collection"] = collection
        if view:
            extra["view"] = view
        return self._search("gifts", query, sort, filter, offset_id,
                            extra)

    def _search(self, plural, query, sort, filter_, offset_id,
                extra=None):
        params = {"query": query or ""}
        if sort:
            params["sort"] = sort
        if filter_:
            params["filter"] = filter_
        if offset_id:
            params["offset_id"] = offset_id
        if extra:
            params.update(extra)
        qs = urllib.parse.urlencode(params)
        out = self._call("GET", f"/api/v1/{plural}/search?{qs}",
                         auth=True)
        return {"items": out.get("items"),
                "next_offset_id": out.get("next_offset_id")}

    def username_info(self, slug):
        return self._item_info("usernames", slug)

    def number_info(self, number):
        return self._item_info("numbers", number)

    def gift_info(self, slug):
        return self._item_info("gifts", slug)

    def _item_info(self, plural, slug):
        out = self._call("GET", f"/api/v1/{plural}/{slug}", auth=True)
        return out.get("item")

    def bid_username(self, slug, bid, **kw):
        """Bid `bid` TON on a username auction (verified + signed)."""
        return self._marketplace("usernames", slug, "bid", bid=bid, **kw)

    def bid_number(self, number, bid, **kw):
        return self._marketplace("numbers", number, "bid", bid=bid, **kw)

    def bid_gift(self, slug, bid, **kw):
        return self._marketplace("gifts", slug, "bid", bid=bid, **kw)

    def buy_username(self, slug, **kw):
        """Buy a listed username at its sale price (instant buy)."""
        return self._marketplace("usernames", slug, "buy", **kw)

    def buy_number(self, number, **kw):
        return self._marketplace("numbers", number, "buy", **kw)

    def buy_gift(self, slug, **kw):
        return self._marketplace("gifts", slug, "buy", **kw)

    def _marketplace(self, plural, slug, action, bid=None,
                     idempotency_key=None, max_cost=None,
                     callback_url=None):
        body = {"idempotency_key": idempotency_key,
                "max_cost": max_cost, "callback_url": callback_url}
        if action == "bid":
            body["bid"] = str(bid)
        out = self._call("POST", f"/api/v1/{plural}/{slug}/{action}",
                         body, auth=True)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "ORDER_FAILED"),
                           err.get("message", ""))
        order, payment = out["order"], out["payment"]
        detail = order.get("detail") or {}
        # Trust boundary: the marketplace checklist pins the economics
        # (principal coverage, fee ceiling, spend limit) — see
        # verify.verify_marketplace_payment.
        _verify.verify_marketplace_payment(
            detail, payment,
            own_wallet_address=self.account["address"],
            expected_principal_nano=detail.get("principal_nano"),
            pinned_service_wallets=PINNED_SERVICE_WALLETS,
            max_fee_percent=self.max_fee_percent,
            max_ton_per_order=self.max_ton_per_order)
        return self.sign_prepared(order, payment)

    # ---------- ads credit ----------
    def buy_ads_credit(self, account, amount, idempotency_key=None,
                       max_cost=None, callback_url=None):
        """Recharge a Telegram Ads account with `amount` TON of credit
        via Fragment (TON only). `account` is the Ads account
        identifier exactly as Fragment's ads UI shows it."""
        out = self._call("POST", "/api/v1/ads/recharge", {
            "account": account, "amount": str(amount),
            "idempotency_key": idempotency_key, "max_cost": max_cost,
            "callback_url": callback_url}, auth=True)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "ORDER_FAILED"),
                           err.get("message", ""))
        order, payment = out["order"], out["payment"]
        detail = order.get("detail") or {}
        _verify.verify_marketplace_payment(
            detail, payment,
            own_wallet_address=self.account["address"],
            expected_principal_nano=detail.get("principal_nano"),
            pinned_service_wallets=PINNED_SERVICE_WALLETS,
            max_fee_percent=self.max_fee_percent,
            max_ton_per_order=self.max_ton_per_order)
        return self.sign_prepared(order, payment)

    # ---------- owned assets + NFT transfers ----------
    def owned_usernames(self):
        out = self._call("GET", "/api/v1/usernames/owned", auth=True)
        return out.get("owned")

    def owned_numbers(self):
        out = self._call("GET", "/api/v1/numbers/owned", auth=True)
        return out.get("owned")

    def transfer_username(self, slug, to_address):
        return self._transfer("usernames", slug, to_address)

    def transfer_number(self, number, to_address):
        return self._transfer("numbers", number, to_address)

    def transfer_gift(self, slug, to_address, nft_address=None):
        return self._transfer("gifts", slug, to_address,
                              nft_address=nft_address)

    def _transfer(self, plural, slug, to_address, nft_address=None):
        body = {"to_address": to_address}
        if nft_address:
            body["nft_address"] = nft_address
        out = self._call("POST", f"/api/v1/{plural}/{slug}/transfer",
                         body, auth=True)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "ORDER_FAILED"),
                           err.get("message", ""))
        order, payment = out["order"], out["payment"]
        detail = order.get("detail") or {}
        # Independent on-chain read (tonapi, SDK-side): the item must
        # be in OUR wallet, in the pinned collection for its kind.
        owner, collection = self._tonapi_nft_owner(
            detail.get("nft_address"), detail.get("kind"))
        _verify.verify_transfer(
            detail, payment,
            own_wallet_address=self.account["address"],
            nft_owner_address=owner, nft_collection_address=collection,
            max_ton_per_order=self.max_ton_per_order)
        return self.sign_prepared(order, payment)

    def _tonapi_nft_owner(self, nft_address_raw, kind):
        """Find the item in our own wallet's NFT list via tonapi.
        Returns (owner_raw, collection_raw); owner is our own address
        by construction. Raises if the item is not in the wallet."""
        own = self.account["address"]
        path = f"/accounts/{own}/nfts?limit=100"
        pinned = _verify.PINNED_COLLECTIONS.get(kind or "")
        if pinned:
            path += f"&collection={pinned}"
        data = _tonapi_get(path)
        for it in data.get("nft_items") or []:
            if (it.get("address") or "").lower() \
                    == (nft_address_raw or "").lower():
                return own, (it.get("collection") or {}).get("address")
        raise SDKError("NFT_NOT_FOUND_ONCHAIN",
                       f"{nft_address_raw} not in the wallet's NFTs")

    # ---------- flow ----------
    def sign_prepared(self, order, payment):
        """Sign an ALREADY VERIFIED prepared payment and submit it.
        Callers must run the matching verify checklist first (the buy
        methods above do). Kept public so queue-prepared orders can be
        signed + submitted one by one."""
        seqno = _tonapi_seqno(self._account_full["address_friendly"])
        valid_until = min(int(payment["valid_until"]),
                          int(time.time()) + _verify.MAX_SIGNED_TTL_S)
        signed = _helper("sign", {
            "seed": self.seed, "wallet_type": self.wallet_type,
            "seqno": seqno, "valid_until": valid_until,
            "messages": payment["messages"]})
        out = self._call("POST", f"/api/v1/orders/{order['id']}/submit",
                         {"boc": signed["boc"]}, auth=True)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "SUBMIT_FAILED"),
                           err.get("message", ""))
        return out["order"]

    def _buy(self, product, username, currency, amount, months,
             idempotency_key, max_cost=None, callback_url=None):
        path = "/api/v1/premium/buy" if product == "premium" \
            else "/api/v1/stars/buy"
        out = self._call("POST", path, {
            "username": username, "currency": currency, "amount": amount,
            "months": months, "idempotency_key": idempotency_key,
            "max_cost": max_cost, "callback_url": callback_url},
            auth=True)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "ORDER_FAILED"),
                           err.get("message", ""))
        order, payment = out["order"], out["payment"]

        # THE trust boundary: verify before signing (checklist in
        # engine/verify.py). Any failure raises and nothing is sent.
        _verify.verify_payment(
            {"product": product, "currency": currency}, payment,
            own_wallet_address=self.account["address"],
            own_usdt_wallet=None,  # USDT payload check: see note in verify
            pinned_service_wallets=PINNED_SERVICE_WALLETS,
            max_fee_percent=self.max_fee_percent,
            max_ton_per_order=self.max_ton_per_order,
            max_usdt_per_order=self.max_usdt_per_order)
        return self.sign_prepared(order, payment)
