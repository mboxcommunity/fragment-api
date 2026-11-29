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

No API key is needed — sessions are keyless by default (your Fragment
cookies are the credential). An admin-issued api_key may still be
passed; it is optional.
"""

import json
import os
import subprocess
import sys
import time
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


def _helper(cmd, payload):
    out = subprocess.run(["node", HELPER, cmd, json.dumps(payload)],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise SDKError("TON_HELPER_FAILED", (out.stderr or out.stdout)[:200])
    return json.loads(out.stdout)


def _tonapi_seqno(address_friendly):
    url = f"https://tonapi.io/v2/blockchain/accounts/{address_friendly}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read())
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
        body = {"cookies": self.cookies, "account": self.account}
        if self.api_key:  # optional — sessions are keyless by default
            body["api_key"] = self.api_key
        out = self._call("POST", "/api/v1/session", body)
        if not out.get("success"):
            err = out.get("error") or {}
            raise SDKError(err.get("error_code", "AUTH_FAILED"),
                           err.get("message", ""))
        self._session_token = out["session_token"]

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
        """Queue several buy intents for sequential preparation.

        items: [{"product": "stars"|"premium", "username": …,
                 "amount"|"months": …, "currency": …, "max_cost": …,
                 "callback_url": …}, …]
        Returns the job; poll get_queue() — each prepared order still
        needs signing + submission (see sign_prepared / the buy flow).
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

    # ---------- flow ----------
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
