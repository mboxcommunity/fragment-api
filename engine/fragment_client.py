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
import urllib.error
import urllib.request
import urllib.parse

import fragment_parse
import protection

FRAGMENT_BASE = "https://fragment.com"

# Marketplace item kinds (docs/research-auctions.md): Fragment's own
# type codes and item-page URL prefixes.
ITEM_TYPES = {"username": 1, "number": 3, "gift": 5}
SEARCH_KINDS = {  # search type -> (search page path, item kind)
    "usernames": ("/", "username"),
    "numbers": ("/numbers", "number"),
    "gifts": ("/gifts", "gift"),
}
ADS_PAGE = FRAGMENT_BASE + "/ads/pay"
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

    def __init__(self, cookies, transport=None, lane="purchase"):
        missing = [k for k in REQUIRED_COOKIES if not cookies.get(k)]
        if missing:
            raise FragmentError("INVALID_FRAGMENT_COOKIES",
                                f"missing cookies: {','.join(missing)}")
        self.cookies = dict(cookies)
        self._hash_cache = {}  # page_url -> (hash, fetched_at)
        self._transport = transport or self._urllib_post
        # Protection pool: "purchase" (default) or "read" — selects
        # the per-pool circuit breaker for this client's calls.
        self.lane = lane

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
        with urllib.request.urlopen(
                req, timeout=protection.UPSTREAM_TIMEOUT_S) as resp:
            return resp.read().decode("utf-8", "replace")

    def _fetch_page_raw(self, page_url):
        req = urllib.request.Request(page_url, method="GET")
        req.add_header("User-Agent", UA)
        req.add_header("Cookie", self._cookie_header())
        with urllib.request.urlopen(
                req, timeout=protection.UPSTREAM_TIMEOUT_S) as resp:
            return resp.read().decode("utf-8", "replace")

    # ---------- circuit breaker wiring (protection layer) ----------
    @staticmethod
    def _retry_after_s(exc):
        try:
            raw = exc.headers.get("Retry-After") if exc.headers else None
            return float(raw) if raw else None
        except (TypeError, ValueError):
            return None

    def _breaker_call(self, fn):
        """Run one upstream call under the Fragment circuit breaker.
        Classifies the outcome (429 / 5xx / timeout), converts
        transport failures to FragmentError, and fails fast with
        protection.FragmentUnavailable while the breaker is open."""
        breaker = protection.breaker_for(self.lane)
        probe = breaker.acquire()
        try:
            out = fn()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                breaker.record_failure(
                    "rate_limited", probe,
                    retry_after=self._retry_after_s(e))
                raise FragmentError(
                    "FRAGMENT_RATE_LIMITED",
                    "fragment returned HTTP 429") from e
            if e.code >= 500:
                breaker.record_failure("server_error", probe)
                raise FragmentError(
                    "FRAGMENT_SERVER_ERROR",
                    f"fragment returned HTTP {e.code}") from e
            breaker.abandon(probe)  # other 4xx: upstream is alive
            raise FragmentError(
                "FRAGMENT_HTTP_ERROR",
                f"fragment returned HTTP {e.code}") from e
        except FragmentError:
            breaker.abandon(probe)
            raise
        except Exception as e:  # URLError / timeout / OSError …
            breaker.record_failure("timeout", probe)
            raise FragmentError(
                "FRAGMENT_UNREACHABLE", str(e)[:200]) from e
        breaker.record_success(probe)
        return out

    def _guarded_post(self, url, data, headers):
        return self._breaker_call(
            lambda: self._transport(url, data, headers))

    def _fetch_page(self, page_url):
        return self._breaker_call(lambda: self._fetch_page_raw(page_url))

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
            raw = self._guarded_post(f"{API_URL}?hash={h}", data, {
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

    # ---------- link normalization ----------
    @staticmethod
    def _normalize_link(link):
        """Fragment's link methods return {transaction: {...},
        confirm_method, confirm_params}; lift the TON Connect fields
        to the top level (keeping confirm_*) so callers see one shape
        regardless of which flow produced the link."""
        if not isinstance(link, dict):
            return link
        inner = link.get("transaction")
        if not isinstance(inner, dict):
            return link
        out = dict(inner)
        out["confirm_method"] = link.get("confirm_method")
        out["confirm_params"] = link.get("confirm_params")
        return out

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
        return req_id, self._normalize_link(link)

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
        return req_id, self._normalize_link(link)

    # ---------- marketplace: search + item info ----------
    @staticmethod
    def item_url(kind, slug):
        return f"{FRAGMENT_BASE}/{kind}/{slug}"

    def search_auctions(self, search_type, query="", sort=None,
                        filter_=None, offset_id=None, extra=None):
        """searchAuctions on the kind's search page -> parsed items."""
        if search_type not in SEARCH_KINDS:
            raise FragmentError("VALIDATION_ERROR",
                                f"unknown search type {search_type}")
        page_path, kind = SEARCH_KINDS[search_type]
        params = {"type": search_type, "query": query or ""}
        if sort:
            params["sort"] = sort
        if filter_:
            params["filter"] = filter_
        if offset_id:
            params["offset_id"] = offset_id
        if extra:
            params.update(extra)
        out = self.call(FRAGMENT_BASE + page_path, "searchAuctions",
                        **params)
        html = out.get("html")
        if html is None:
            html = (out.get("body") or "") + (out.get("foot") or "")
        if kind == "gift":
            items = fragment_parse.parse_gift_items(html)
        else:
            items = fragment_parse.parse_auction_rows(html, kind)
        return {"items": items,
                "next_offset_id": out.get("next_offset_id")
                or fragment_parse.parse_next_offset(html)}

    def item_info(self, kind, slug):
        """Fetch + parse an item page (username/number/gift)."""
        if kind not in ITEM_TYPES:
            raise FragmentError("VALIDATION_ERROR",
                                f"unknown item kind {kind}")
        page = self.item_url(kind, slug)
        try:
            page_html = self._fetch_page(page)
        except Exception as e:
            raise FragmentError("ITEM_NOT_FOUND",
                                f"cannot fetch {page}: {str(e)[:120]}")
        state = fragment_parse.parse_state(page_html)
        if not state.get("username"):
            raise FragmentError("ITEM_NOT_FOUND", f"no such item: {slug}")
        info = fragment_parse.parse_bid_info(page_html)
        return {
            "kind": kind,
            "type": ITEM_TYPES[kind],
            "slug": state.get("username") or slug,
            "title": state.get("itemTitle"),
            "status": fragment_parse.parse_item_status(page_html),
            "highest_bid_ton": info.get("highest_bid"),
            "minimum_bid_ton": info.get("minimum_bid"),
            "bid_step_ton": info.get("bid_step"),
            "sell_price_ton": info.get("sell_price")
            or info.get("buy_now_price"),
            "owner_wallet": info.get("owner_wallet"),
            "purchased_at": info.get("purchased_at"),
            "auction_ends_at": fragment_parse.parse_auction_end(
                page_html),
            "ton_rate": state.get("tonRate"),
            "recent_bids": fragment_parse.parse_bid_history(page_html),
            "url": page,
        }

    # ---------- marketplace: bid / buy ----------
    def create_bid_order(self, kind, slug, bid_ton, account, device=None):
        """getBidLink for an auction bid. With bid == the listed sale
        price this is Fragment's fixed-price purchase (instant buy).
        Returns (confirm_req_id or "", normalized link)."""
        if kind not in ITEM_TYPES:
            raise FragmentError("VALIDATION_ERROR",
                                f"unknown item kind {kind}")
        page = self.item_url(kind, slug)
        link = self.call(page, "getBidLink",
                         type=str(ITEM_TYPES[kind]), username=slug,
                         bid=str(bid_ton),
                         account=json.dumps(account),
                         device=json.dumps(device or DEVICE_INFO),
                         transaction="1")
        link = self._normalize_link(link)
        req_id = (link.get("confirm_params") or {}).get("id") or ""
        return req_id, link

    # ---------- ads credit ----------
    def create_ads_order(self, ads_account, amount_ton, account,
                         device=None):
        """Telegram Ads recharge chain (TON only — Fragment exposes no
        other rail for ads). Returns (req_id, normalized link)."""
        page = ADS_PAGE
        self.call(page, "updateAdsState", mode="new", lv="false",
                  dh=str(time.time_ns()))
        init = self.call(page, "initAdsRechargeRequest",
                         account=ads_account, amount=str(amount_ton))
        req_id = init.get("req_id")
        if not req_id:
            raise FragmentError("NO_REQ_ID", json.dumps(init)[:200])
        link = self.call(page, "getAdsRechargeLink",
                         account=json.dumps(account),
                         device=json.dumps(device or DEVICE_INFO),
                         transaction="1", id=req_id, show_sender="0")
        return req_id, self._normalize_link(link)

    # ---------- confirmation ----------
    def confirm(self, product, req_id, account, boc_b64, link):
        """Tell Fragment the payment was broadcast, then poll until done.
        Returns True on confirmed delivery; raises on timeout/unknown —
        callers must reconcile, never re-pay."""
        page = (FRAGMENT_BASE + "/stars/buy" if product == "stars"
                else FRAGMENT_BASE + "/premium/gift")
        state_method = ("updateStarsBuyState" if product == "stars"
                        else "updatePremiumState")
        return self.confirm_flow(page, state_method, req_id, account,
                                 boc_b64, link)

    def confirm_flow(self, page, state_method, req_id, account, boc_b64,
                     link, timeout_s=60.0):
        """confirmReq (+ optional state polling) for any flow.

        state_method=None mirrors Fragment's marketplace actions: the
        confirmReq response is the whole confirmation — the bid/order
        then settles on-chain. With a state method, poll until the
        page reports mode == "done"."""
        method = link.get("confirm_method") or "confirmReq"
        params = dict(link.get("confirm_params") or {})
        params.setdefault("id", req_id)
        params.setdefault("account", json.dumps(account))
        params.setdefault("device", json.dumps(DEVICE_INFO))
        params.setdefault("boc", boc_b64)
        self.call(page, method, **params)
        if state_method is None:
            return True
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            out = self.call(page, state_method, id=req_id, mode="confirm",
                            lv="false", dh=str(time.time_ns()))
            if out.get("mode") == "done" and not out.get("need_update"):
                return True
            time.sleep(2.0)
        raise FragmentError("TON_TRANSACTION_CONFIRMATION_UNCERTAIN",
                            f"req {req_id} not confirmed within "
                            f"{int(timeout_s)}s")
