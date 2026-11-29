"""Fragment.com internal-API client.

Talks to Fragment's own web API (POST https://fragment.com/api?hash=<hash>)
using a customer's Fragment session cookies (KYC model: the purchase runs
under the customer's own Fragment account).

Protocol mapped 2026-11-29 from public open-source clients — see
docs/research-purchase-flow.md. Stdlib only; transport is isolated in
`_post` so it can be swapped (curl fallback) without touching callers.

This module NEVER sees a wallet seed. It prepares orders and payment
requests; signing happens in the customer's SDK (local signing).
"""

import json
import re
import time
import urllib.request
import urllib.parse

FRAGMENT_BASE = "https://fragment.com"
API_URL = FRAGMENT_BASE + "/api"
HASH_RE = re.compile(r"/api\?hash=([a-fA-F0-9]+)")
HASH_TTL_S = 120.0

REQUIRED_COOKIES = ("stel_ssid", "stel_dt", "stel_token")
WALLET_COOKIES = ("stel_ton_token",)  # extra, for wallet-connected ops

STARS_MIN = 50
STARS_MAX = 10_000_000
PREMIUM_MONTHS = (3, 6, 12)

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# Tonkeeper-style device fingerprint Fragment expects on link/confirm calls.
DEVICE_INFO = {
    "platform": "android",
    "appName": "Tonkeeper",
    "appVersion": "5.0.0",
    "maxProtocolVersion": 2,
    "features": ["SendTransaction", "SignData"],
}


class FragmentError(Exception):
    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FragmentClient:
    """One client per customer Fragment session (cookies)."""

    def __init__(self, cookies, transport=None):
        missing = [k for k in REQUIRED_COOKIES if not cookies.get(k)]
        if missing:
            raise FragmentError("INVALID_FRAGMENT_COOKIES",
                                f"missing cookies: {','.join(missing)}")
        self.cookies = dict(cookies)
        self._hash_cache = {}  # page_url -> (hash, fetched_at)
        self._transport = transport or self._urllib_post

    # ---------- transport ----------
    def _cookie_header(self):
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def _urllib_post(self, url, data, headers):
        body = urllib.parse.urlencode(data).encode()
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        req.add_header("User-Agent", UA)
        req.add_header("Cookie", self._cookie_header())
        for k, v in headers.items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")

    def _fetch_page(self, page_url):
        req = urllib.request.Request(page_url, method="GET")
        req.add_header("User-Agent", UA)
        req.add_header("Cookie", self._cookie_header())
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read().decode("utf-8", "replace")

    # ---------- hash handling ----------
    def _get_hash(self, page_url, force=False):
        now = time.time()
        cached = self._hash_cache.get(page_url)
        if not force and cached and now - cached[1] < HASH_TTL_S:
            return cached[0]
        html = self._fetch_page(page_url)
        m = HASH_RE.search(html)
        if not m:
            raise FragmentError("HASH_NOT_FOUND", f"no api hash on {page_url}")
        self._hash_cache[page_url] = (m.group(1), now)
        return m.group(1)

    # ---------- core call ----------
    def call(self, page_url, method, **params):
        """Call a Fragment api method bound to a page. Retries once with a
        fresh hash on Fragment's 'Bad request' (stale hash) error. POST
        network failures are never auto-replayed."""
        for attempt in (0, 1):
            h = self._get_hash(page_url, force=(attempt == 1))
            data = {"method": method}
            data.update({k: v for k, v in params.items() if v is not None})
            raw = self._transport(f"{API_URL}?hash={h}", data, {
                "X-Requested-With": "XMLHttpRequest",
                "Referer": page_url,
                "x-aj-referer": page_url,
            })
            try:
                out = json.loads(raw)
            except ValueError:
                raise FragmentError("BAD_RESPONSE", raw[:200])
            err = out.get("error")
            if err:
                if err == "Bad request" and attempt == 0:
                    continue  # stale hash — refresh once
                raise FragmentError("FRAGMENT_ERROR", str(err))
            return out
        raise FragmentError("FRAGMENT_ERROR", "Bad request after hash refresh")

    # ---------- prices ----------
    def stars_prices(self, quantity):
        out = self.call(FRAGMENT_BASE + "/stars/buy", "updateStarsPrices",
                        stars="0", quantity=str(quantity))
        return out

    # ---------- recipient search ----------
    def search_stars_recipient(self, username):
        out = self.call(FRAGMENT_BASE + "/stars/buy", "searchStarsRecipient",
                        query=username, quantity="")
        return out.get("found")

    def search_premium_recipient(self, username, months):
        out = self.call(FRAGMENT_BASE + "/premium/gift",
                        "searchPremiumGiftRecipient",
                        query=username, months=str(months))
        return out.get("found")

    # ---------- order creation ----------
    def create_stars_order(self, recipient, quantity, payment_method,
                           account, device=None):
        """Run the Stars chain; return (req_id, payment_request dict)."""
        if not (STARS_MIN <= int(quantity) <= STARS_MAX):
            raise FragmentError("VALIDATION_ERROR",
                                f"stars amount must be {STARS_MIN}..{STARS_MAX}")
        page = FRAGMENT_BASE + "/stars/buy"
        self.call(page, "updateStarsBuyState", mode="new", lv="false",
                  dh=str(time.time_ns()))
        init = self.call(page, "initBuyStarsRequest", recipient=recipient,
                         quantity=str(quantity), payment_method=payment_method)
        req_id = init.get("req_id")
        if not req_id:
            raise FragmentError("NO_REQ_ID", json.dumps(init)[:200])
        link = self.call(page, "getBuyStarsLink",
                         account=json.dumps(account),
                         device=json.dumps(device or DEVICE_INFO),
                         transaction="1", id=req_id, show_sender="0")
        return req_id, link

    def create_premium_order(self, recipient, months, payment_method,
                             account, device=None):
        if int(months) not in PREMIUM_MONTHS:
            raise FragmentError("VALIDATION_ERROR", "months must be 3, 6 or 12")
        page = FRAGMENT_BASE + "/premium/gift"
        self.call(page, "updatePremiumState", mode="new", lv="false",
                  dh=str(time.time_ns()))
        init = self.call(page, "initGiftPremiumRequest", recipient=recipient,
                         months=str(months), payment_method=payment_method)
        req_id = init.get("req_id")
        if not req_id:
            raise FragmentError("NO_REQ_ID", json.dumps(init)[:200])
        link = self.call(page, "getGiftPremiumLink",
                         account=json.dumps(account),
                         device=json.dumps(device or DEVICE_INFO),
                         transaction="1", id=req_id, show_sender="0")
        return req_id, link

    # ---------- confirmation ----------
    def confirm(self, product, req_id, account, boc_b64, link):
        """Tell Fragment the payment was broadcast, then poll until done.
        Returns True on confirmed delivery; raises on timeout/unknown —
        callers must reconcile, never re-pay."""
        page = (FRAGMENT_BASE + "/stars/buy" if product == "stars"
                else FRAGMENT_BASE + "/premium/gift")
        method = link.get("confirm_method") or "confirmReq"
        params = dict(link.get("confirm_params") or {})
        params.setdefault("id", req_id)
        params.setdefault("account", json.dumps(account))
        params.setdefault("device", json.dumps(DEVICE_INFO))
        params.setdefault("boc", boc_b64)
        self.call(page, method, **params)
        state_method = ("updateStarsBuyState" if product == "stars"
                        else "updatePremiumState")
        deadline = time.time() + 60.0
        while time.time() < deadline:
            out = self.call(page, state_method, id=req_id, mode="confirm",
                            lv="false", dh=str(time.time_ns()))
            if out.get("mode") == "done" and not out.get("need_update"):
                return True
            time.sleep(2.0)
        raise FragmentError("TON_TRANSACTION_CONFIRMATION_UNCERTAIN",
                            f"req {req_id} not confirmed within 60s")
