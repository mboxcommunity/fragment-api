"""Core service orchestration for our Fragment API (local-signing model).

Flow per order:
  1. create_order — with the customer's Fragment cookies + the account
     object their SDK derived locally (address/stateInit/publicKey only,
     no secrets), run Fragment's chain and get the payment transaction.
  2. The Fragment messages are wrapped with roles; for TON orders our
     0.01% fee is appended as an extra `fee` leg (paid inside the same
     signed transaction). For USDT orders the fee is accrued in the
     ledger instead (collected at threshold) — no in-tx leg.
  3. The customer's SDK verifies (engine/verify.py), signs locally and
     returns the signed external-message BoC via submit_boc.
  4. We broadcast, call Fragment's confirmReq, poll to done, and settle
     the order. Uncertain outcomes become `ambiguous` — never re-paid.

The seed never reaches this service. Cookies are held by the API layer's
session store and passed in per call.
"""

import base64
import functools
import json
import time
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

from fragment_client import (ADS_PAGE, FRAGMENT_BASE, FragmentClient,
                             FragmentError, ITEM_TYPES)
from orders import OrderStore, fee_for
import protection
import toncell
import verify as verify_mod
import webhooks

TONAPI_SEND = "https://tonapi.io/v2/blockchain/message"
TONAPI_BASE = "https://tonapi.io/v2"
USDT_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"

# NFT transfer preparation (TEP-62): the message carries enough TON
# for the item contract's gas plus a small forward amount that rides
# to the new owner with the ownership notification. No service fee is
# charged on transfers.
TRANSFER_VALUE_NANO = 50_000_000     # 0.05 TON attached to the message
TRANSFER_FORWARD_NANO = 10_000_000   # 0.01 TON forwarded to new owner

# Decimal places of each currency's smallest unit (for max_cost).
CURRENCY_DP = {"TON": 9, "USDT": 6}

TERMINAL_STATUSES = ("success", "failed", "ambiguous")


def _parse_max_cost(value, currency):
    """max_cost arrives as a decimal string/number in whole currency
    units (e.g. "1.25" TON). Return the cap in smallest units."""
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ServiceError("VALIDATION_ERROR", "max_cost is not a number")
    if dec <= 0:
        raise ServiceError("VALIDATION_ERROR", "max_cost must be positive")
    dp = CURRENCY_DP.get(currency, 9)
    return int(dec * (10 ** dp))

# Our fee wallet (friendly form). Configurable at deploy; the SDK pins
# this address in its own release — a server can never rename it.
FEE_WALLET = "UQC3YLJkrL4hWykTbLNfR0oGjDm95f2wBhmllW5GdItX7fTA"  # owner's Fragment wallet (his choice, 2026-11-29)

PAYMENT_TTL_S = 600  # prepared-payment validity we advertise to the SDK


def _address_hex(address):
    """Normalize a TON address (raw '0:…' or friendly base64 form) to
    its lowercase 32-byte hash hex, for comparisons. None if the value
    cannot be parsed as an address."""
    if not address or not isinstance(address, str):
        return None
    if ":" in address:
        part = address.split(":", 1)[1].strip().lower()
        return part if len(part) == 64 else None
    try:
        raw = base64.urlsafe_b64decode(address + "=" * (-len(address) % 4))
    except Exception:
        return None
    if len(raw) != 36:  # tag + workchain + 32-byte hash + CRC16
        return None
    return raw[2:34].hex()


# Fragment's pinned receiving addresses (engine/verify.py), in hash-hex
# form for comparison against tonapi's raw-form addresses.
PINNED_FRAGMENT_HEX = {h for h in (_address_hex(a) for a in
                                   verify_mod.PINNED_FRAGMENT_ADDRESSES)
                       if h}
USDT_MASTER_HEX = _address_hex(USDT_MASTER)


def _transfer_entry(action, event, own_hex):
    """Flatten one tonapi transfer action into a history entry.

    Returns None for non-transfer actions and for transfers that do
    not involve the session wallet. Labelling is strict: only a
    counterparty matching one of Fragment's pinned addresses earns
    the fragment label — nothing else is inferred."""
    if action.get("status") not in (None, "ok"):
        return None
    atype = action.get("type")
    if atype not in ("TonTransfer", "JettonTransfer"):
        return None
    body = action.get(atype) or {}
    sender = _address_hex((body.get("sender") or {}).get("address"))
    recipient = _address_hex((body.get("recipient") or {}).get("address"))
    if not sender or not recipient or own_hex is None:
        return None
    if sender == own_hex:
        direction, counterparty = "out", recipient
    elif recipient == own_hex:
        direction, counterparty = "in", sender
    else:
        return None
    entry = {
        "timestamp": event.get("timestamp"),
        "lt": event.get("lt"),
        "hash": event.get("event_id"),
        "direction": direction,
        "counterparty": "0:" + counterparty,
        "ton_amount_nano": None,
        "ton_amount": None,
        "usdt_amount_raw": None,
        "usdt_amount": None,
    }
    if atype == "TonTransfer":
        nano = int(body.get("amount") or 0)
        entry["ton_amount_nano"] = nano
        entry["ton_amount"] = str(Decimal(nano) / Decimal(10 ** 9))
    else:
        jetton = body.get("jetton") or {}
        raw_amount = int(body.get("amount") or 0)
        if _address_hex(jetton.get("address")) == USDT_MASTER_HEX:
            entry["usdt_amount_raw"] = raw_amount
            entry["usdt_amount"] = str(
                Decimal(raw_amount) / Decimal(10 ** 6))
        else:
            decimals = int(jetton.get("decimals") or 0)
            entry["jetton"] = {"address": jetton.get("address"),
                               "symbol": jetton.get("symbol"),
                               "decimals": decimals}
            entry["jetton_amount_raw"] = raw_amount
            entry["jetton_amount"] = str(
                Decimal(raw_amount) / Decimal(10 ** decimals)) \
                if decimals else str(raw_amount)
    if body.get("comment"):
        entry["comment"] = body["comment"]
    if counterparty in PINNED_FRAGMENT_HEX:
        entry["fragment"] = True
        entry["kind"] = "fragment_payment"
    return entry


class ServiceError(Exception):
    def __init__(self, code, message="", http=None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.http = http  # optional HTTP status override for the API layer


def _lane(lane):
    """Per-customer upstream concurrency lane (protection layer).
    Purchases run in the RESERVED 'purchase' pool; reads/search in
    the 'read' pool — a search flood can never consume purchase
    capacity. Methods using this decorator take customer_id first."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, customer_id, *args, **kwargs):
            try:
                with protection.UPSTREAM_GUARD.slot(customer_id, lane):
                    return fn(self, customer_id, *args, **kwargs)
            except protection.BusyError as e:
                raise ServiceError("CONCURRENCY_LIMIT", e.message,
                                   http=429)
        return wrapper
    return deco


def _require_fragment_up():
    """Fail purchase preparation fast while the PURCHASE pool's
    circuit breaker is open — before any order row exists, so an
    outage can never produce a half-prepared order. (The read pool's
    breaker is separate and never consulted here.)"""
    if protection.breaker_for("purchase").is_open():
        raise ServiceError("FRAGMENT_UNAVAILABLE",
                           "fragment circuit open; try again shortly",
                           http=503)


def _jetton_amount(payload_b64):
    """Jetton amount (smallest units) inside a TEP-74 transfer
    payload. For USDT orders this — not the message's attached
    TON value, which is jetton gas money — is the purchase
    principal the fee and the recorded cost must be based on.
    Fragment delivers payloads as UNPADDED BASE64URL (TON
    Connect convention): normalize before decoding, or a
    standard decoder silently garbles/truncates the cell."""
    if not payload_b64:
        raise ServiceError("VALIDATION_ERROR",
                           "USDT payment carries no jetton payload")
    boc = payload_b64.replace("-", "+").replace("_", "/")
    boc += "=" * (-len(boc) % 4)
    try:
        s = toncell.Slice(toncell.from_boc(boc))
        if s.read_uint(32) != 0x0F8A7EA5:
            raise ServiceError(
                "VALIDATION_ERROR",
                "USDT payload is not a jetton transfer")
        s.read_uint(64)  # query id
        return s.read_coins()
    except ServiceError:
        raise
    except Exception:
        raise ServiceError("VALIDATION_ERROR",
                           "USDT payload is not parseable")


def _roles_from_fragment_tx(link, currency):
    """Convert Fragment's TON Connect transaction into our message list
    with roles. Fragment's messages are passed through verbatim."""
    msgs = []
    for m in link.get("messages", []):
        msg = {"address": m.get("address"), "amount": str(m.get("amount")),
               "role": "fragment"}
        if m.get("payload"):
            msg["payload"] = m["payload"]
        if m.get("stateInit"):
            msg["stateInit"] = m["stateInit"]
        msgs.append(msg)
    return msgs


class FragmentService:
    def __init__(self, store, fee_wallet=FEE_WALLET, fee_percent=None):
        self.store = store
        self.fee_wallet = fee_wallet
        self.fee_percent = fee_percent  # None -> orders.FEE_PERCENT
        # Marketplace search/detail cache (protection layer): absorbs
        # search floods; stale entries are served while the read
        # pool's breaker is open.
        self._search_cache = protection.TTLCache(
            protection.SEARCH_CACHE_TTL_S)

    # ---------- webhooks ----------
    def _notify(self, order):
        """Fire the order's webhook if it has one and is terminal.
        Best-effort: webhook failures never affect the order flow.
        Deliveries are HMAC-signed with the webhook secret the order
        snapshotted from its session at creation (orders created
        before session secrets existed have none and go unsigned)."""
        if not order or not order.get("callback_url"):
            return
        if order.get("status") not in TERMINAL_STATUSES:
            return
        secret = order.get("webhook_secret")
        webhooks.fire(order["callback_url"], {
            "order_id": order["id"],
            "status": order["status"],
            "kind": order["product"],
            "detail": {
                "username": order.get("username"),
                "amount": order.get("amount"),
                "months": order.get("months"),
                "currency": order.get("currency"),
                "fee_amount": order.get("fee_amount"),
                "cost_amount": order.get("cost_amount"),
                "error": order.get("error"),
            },
        }, secret=secret)

    # ---------- order creation ----------
    @_lane("purchase")
    def create_order(self, customer_id, cookies, account, product,
                     username, currency="TON", amount=None, months=None,
                     idempotency_key=None, max_cost=None,
                     callback_url=None, session_id=None,
                     webhook_secret=None):
        _require_fragment_up()
        cap = None
        if max_cost is not None:
            if currency != "TON":
                # For USDT orders the purchase amount lives inside
                # Fragment's opaque payment payload, so a whole-unit cap
                # cannot be checked server-side; TON orders are exact.
                raise ServiceError(
                    "VALIDATION_ERROR",
                    "max_cost is supported for TON orders only")
            cap = _parse_max_cost(max_cost, currency)  # validates form
        order, fresh = self.store.create(
            customer_id, product, username, currency,
            "usdt_ton" if currency == "USDT" else "ton",
            amount=amount, months=months, idempotency_key=idempotency_key,
            callback_url=callback_url, session_id=session_id,
            webhook_secret=webhook_secret)
        if not fresh:
            if order["status"] in ("prepared", "created") and order["payment_json"]:
                return order, json.loads(order["payment_json"])
            return order, None

        client = FragmentClient(cookies)
        if product == "stars":
            found = client.search_stars_recipient(username)
            if not found:
                failed = self.store.update(order["id"], status="failed",
                                           error="USER_NOT_FOUND")
                self._notify(failed)
                raise ServiceError("USER_NOT_FOUND", username)
            req_id, link = client.create_stars_order(
                found["recipient"], int(amount), order["payment_method"],
                account)
        else:
            found = client.search_premium_recipient(username, int(months))
            if not found:
                failed = self.store.update(order["id"], status="failed",
                                           error="USER_NOT_FOUND")
                self._notify(failed)
                raise ServiceError("USER_NOT_FOUND", username)
            req_id, link = client.create_premium_order(
                found["recipient"], int(months), order["payment_method"],
                account)

        messages = _roles_from_fragment_tx(link, currency)
        frag_total = sum(int(m["amount"]) for m in messages)
        if currency == "USDT":
            # The message amount is the attached TON (jetton gas),
            # NOT the price — the USDT principal lives inside the
            # jetton payload. Basing the fee on the message amount
            # accrued 0.01% of 0.05 TON in USDT units (5,000 micro
            # instead of 75 on a 0.75 USDT order) — found live
            # 2026-11-30; the recorded cost was wrong the same way.
            frag_total = _jetton_amount(messages[0].get("payload"))
        fee = fee_for(frag_total, self.fee_percent) \
            if self.fee_percent is not None else fee_for(frag_total)
        if currency == "TON" and fee > 0:
            messages.append({"address": self.fee_wallet,
                             "amount": str(fee), "role": "fee"})

        if cap is not None:
            total = sum(int(m["amount"]) for m in messages)
            if total > cap:
                failed = self.store.update(
                    order["id"], status="failed",
                    error="PRICE_EXCEEDS_MAX_COST")
                self._notify(failed)
                raise ServiceError(
                    "PRICE_EXCEEDS_MAX_COST",
                    f"prepared total {total} exceeds max_cost {max_cost}")
        payment = {
            "valid_until": int(time.time()) + PAYMENT_TTL_S,
            "network": "-239",
            "from": account.get("address"),
            "messages": messages,
        }
        if currency == "USDT" and fee > 0:
            payment["fee_accrued"] = fee  # ledger collection, no in-tx leg

        # Server-side sanity: our own preparation must pass the same
        # checklist the SDK will run (minus payer/limit checks).
        order_view = {"product": product, "currency": currency}
        verify_mod.verify_payment(
            order_view, payment, own_wallet_address=account.get("address"),
            own_usdt_wallet=None if currency == "TON" else "__skip__",
            pinned_service_wallets={self.fee_wallet},
            max_fee_percent=verify_mod.HARD_MAX_FEE_PERCENT,
            max_ton_per_order=10**15, max_usdt_per_order=10**12)

        order = self.store.set_prepared(
            order["id"], req_id, payment,
            cost_amount=frag_total if currency == "USDT" else None,
            fee_amount=fee if currency == "USDT" else None)
        return order, payment

    # ---------- marketplace reads ----------
    def marketplace_search(self, customer_id, cookies, search_type,
                           query="", sort=None, filter_=None,
                           offset_id=None, extra=None):
        """Cached (SEARCH_CACHE_TTL_S) so search floods don't reach
        Fragment 1:1. On upstream failure — including the read pool's
        breaker being open — the last cached result is served stale
        when one exists."""
        key = ("search", search_type, query, sort, filter_, offset_id,
               json.dumps(extra, sort_keys=True) if extra else None)
        fresh = self._search_cache.get(key)
        if fresh is not None:
            return fresh
        try:
            with protection.UPSTREAM_GUARD.slot(customer_id, "read"):
                client = FragmentClient(cookies, lane="read")
                out = client.search_auctions(
                    search_type, query=query, sort=sort,
                    filter_=filter_, offset_id=offset_id, extra=extra)
        except protection.BusyError as e:
            stale = self._search_cache.get_stale(key)
            if stale is not None:
                return stale
            raise ServiceError("CONCURRENCY_LIMIT", e.message, http=429)
        except (protection.FragmentUnavailable, FragmentError) as e:
            stale = self._search_cache.get_stale(key)
            if stale is not None:
                return stale
            if isinstance(e, protection.FragmentUnavailable):
                raise ServiceError("FRAGMENT_UNAVAILABLE", e.message,
                                   http=503)
            raise
        out["source"] = "fragment.com searchAuctions (HTML, parsed)"
        self._search_cache.put(key, out)
        return out

    def marketplace_info(self, customer_id, cookies, kind, slug):
        key = ("info", kind, slug)
        fresh = self._search_cache.get(key)
        if fresh is not None:
            return fresh
        try:
            with protection.UPSTREAM_GUARD.slot(customer_id, "read"):
                client = FragmentClient(cookies, lane="read")
                out = client.item_info(kind, slug)
        except protection.BusyError as e:
            stale = self._search_cache.get_stale(key)
            if stale is not None:
                return stale
            raise ServiceError("CONCURRENCY_LIMIT", e.message, http=429)
        except FragmentError as e:
            if e.code == "ITEM_NOT_FOUND":
                raise ServiceError("ITEM_NOT_FOUND", e.message, http=404)
            stale = self._search_cache.get_stale(key)
            if stale is not None:
                return stale
            raise
        except protection.FragmentUnavailable as e:
            stale = self._search_cache.get_stale(key)
            if stale is not None:
                return stale
            raise ServiceError("FRAGMENT_UNAVAILABLE", e.message,
                               http=503)
        self._search_cache.put(key, out)
        return out

    # ---------- marketplace orders (bid / fixed-price buy) ----------
    @_lane("purchase")
    def create_marketplace_order(self, customer_id, cookies, account,
                                 kind, slug, bid_ton=None, buy=False,
                                 idempotency_key=None, max_cost=None,
                                 callback_url=None, session_id=None,
                     webhook_secret=None):
        """Prepare a bid (or fixed-price buy) for a username / number /
        gift. TON only — Fragment's marketplace settles in TON.

        For buy=True the bid is taken from the item's own listed sale
        price (Fragment treats a bid at the sale price as an instant
        purchase); the caller's bid_ton is ignored."""
        _require_fragment_up()
        if kind not in ITEM_TYPES:
            raise ServiceError("VALIDATION_ERROR", f"unknown kind {kind}")
        client = FragmentClient(cookies)
        if buy:
            info = self.marketplace_info(customer_id, cookies,
                                         kind, slug)
            price = info.get("sell_price_ton")
            if not price:
                raise ServiceError(
                    "NOT_FOR_SALE",
                    f"{slug} has no listed sale price "
                    f"(status: {info.get('status')})")
            bid_ton = price
        try:
            bid_dec = Decimal(str(bid_ton))
        except (InvalidOperation, ValueError):
            raise ServiceError("VALIDATION_ERROR", "bid is not a number")
        if bid_dec <= 0 or bid_dec > 10 ** 12:
            raise ServiceError("VALIDATION_ERROR", "bid out of range")
        principal = int(bid_dec * 10 ** 9)
        if Decimal(principal) != bid_dec * 10 ** 9:
            raise ServiceError("VALIDATION_ERROR",
                               "bid has more than 9 decimal places")
        cap = _parse_max_cost(max_cost, "TON") if max_cost is not None \
            else None
        product = "buy" if buy else "bid"
        detail = {"kind": kind, "slug": slug,
                  "bid_ton": str(bid_dec), "principal_nano": principal,
                  "page": client.item_url(kind, slug)}
        order, fresh = self.store.create(
            customer_id, product, slug, "TON", "ton",
            amount=principal, idempotency_key=idempotency_key,
            callback_url=callback_url, detail=detail,
            session_id=session_id,
            webhook_secret=webhook_secret)
        if not fresh:
            if order["status"] in ("prepared", "created") \
                    and order["payment_json"]:
                return order, json.loads(order["payment_json"])
            return order, None

        req_id, link = client.create_bid_order(kind, slug, str(bid_dec),
                                               account)
        return self._prepare_ton_payment(
            order, account, detail, req_id, link, principal, cap)

    # ---------- ads credit ----------
    @_lane("purchase")
    def create_ads_order(self, customer_id, cookies, account,
                         ads_account, amount_ton, idempotency_key=None,
                         max_cost=None, callback_url=None,
                         session_id=None, webhook_secret=None):
        """Prepare a Telegram Ads recharge (TON only). ads_account is
        the Ads account identifier exactly as Fragment's ads UI shows
        it; Fragment resolves it server-side."""
        _require_fragment_up()
        if not ads_account or not isinstance(ads_account, str):
            raise ServiceError("VALIDATION_ERROR", "account is required")
        try:
            amt_dec = Decimal(str(amount_ton))
        except (InvalidOperation, ValueError):
            raise ServiceError("VALIDATION_ERROR", "amount is not a number")
        if amt_dec <= 0 or amt_dec > 10 ** 9:
            raise ServiceError("VALIDATION_ERROR", "amount out of range")
        principal = int(amt_dec * 10 ** 9)
        if Decimal(principal) != amt_dec * 10 ** 9:
            raise ServiceError("VALIDATION_ERROR",
                               "amount has more than 9 decimal places")
        cap = _parse_max_cost(max_cost, "TON") if max_cost is not None \
            else None
        detail = {"ads_account": ads_account, "amount_ton": str(amt_dec),
                  "principal_nano": principal, "page": ADS_PAGE,
                  "state_method": "updateAdsState"}
        order, fresh = self.store.create(
            customer_id, "ads", ads_account, "TON", "ton",
            amount=principal, idempotency_key=idempotency_key,
            callback_url=callback_url, detail=detail,
            session_id=session_id,
            webhook_secret=webhook_secret)
        if not fresh:
            if order["status"] in ("prepared", "created") \
                    and order["payment_json"]:
                return order, json.loads(order["payment_json"])
            return order, None
        client = FragmentClient(cookies)
        req_id, link = client.create_ads_order(ads_account, str(amt_dec),
                                               account)
        return self._prepare_ton_payment(
            order, account, detail, req_id, link, principal, cap)

    def _prepare_ton_payment(self, order, account, detail, req_id, link,
                             principal, cap):
        """Shared tail for Fragment TON payments (marketplace + ads):
        role-wrap the link's messages, append our fee leg on the
        principal, enforce max_cost, sanity-verify with the same
        checklist the SDK runs, and store the prepared payment."""
        messages = _roles_from_fragment_tx(link, "TON")
        if not messages:
            failed = self.store.update(order["id"], status="failed",
                                       error="EMPTY_PAYMENT")
            self._notify(failed)
            raise ServiceError("EMPTY_PAYMENT",
                               "Fragment returned no payment messages")
        fee = fee_for(principal, self.fee_percent) \
            if self.fee_percent is not None else fee_for(principal)
        if fee > 0:
            messages.append({"address": self.fee_wallet,
                             "amount": str(fee), "role": "fee"})
        if cap is not None:
            total = sum(int(m["amount"]) for m in messages)
            if total > cap:
                failed = self.store.update(
                    order["id"], status="failed",
                    error="PRICE_EXCEEDS_MAX_COST")
                self._notify(failed)
                raise ServiceError(
                    "PRICE_EXCEEDS_MAX_COST",
                    f"prepared total {total} exceeds max_cost cap {cap}")
        detail = dict(detail)
        detail["confirm"] = {
            "method": link.get("confirm_method"),
            "params": link.get("confirm_params"),
        }
        self.store.update(order["id"],
                          detail_json=json.dumps(detail))
        payment = {"valid_until": int(time.time()) + PAYMENT_TTL_S,
                   "network": "-239", "from": account.get("address"),
                   "messages": messages}
        # Server-side sanity: our preparation must pass the same
        # marketplace checklist the SDK will run.
        verify_mod.verify_marketplace_payment(
            detail, payment, own_wallet_address=account.get("address"),
            expected_principal_nano=principal,
            pinned_service_wallets={self.fee_wallet},
            max_fee_percent=verify_mod.HARD_MAX_FEE_PERCENT,
            max_ton_per_order=10 ** 15)
        order = self.store.set_prepared(order["id"], req_id, payment)
        return order, payment

    # ---------- owned assets (on-chain via tonapi) ----------
    @_lane("read")
    def owned_assets(self, customer_id, account, kind):
        """NFTs of the pinned Telegram collection owned by the
        session wallet, read on-chain via tonapi. Fragment's account
        pages show the same data; the chain is the address-bound
        source (docs/research-auctions.md section (d))."""
        if kind not in verify_mod.PINNED_COLLECTIONS:
            raise ServiceError("VALIDATION_ERROR",
                               f"owned listing not available for {kind}")
        address = (account or {}).get("address")
        if not address:
            raise ServiceError("INVALID_ACCOUNT", "account.address required")
        collection = verify_mod.PINNED_COLLECTIONS[kind]
        quoted = urllib.parse.quote(address, safe="")
        coll_q = urllib.parse.quote(collection, safe="")
        try:
            data = self._tonapi_get(
                f"/accounts/{quoted}/nfts?collection={coll_q}&limit=100")
        except FragmentError:
            raise
        except Exception as e:
            raise FragmentError("WALLET_LOOKUP_FAILED", str(e)[:200])
        items = []
        for it in data.get("nft_items") or []:
            items.append(self._nft_view(it, kind))
        return {"address": address, "kind": kind,
                "collection": collection, "items": items,
                "count": len(items),
                "source": "on-chain via tonapi (Telegram collection)"}

    def _nft_view(self, it, kind=None):
        meta = it.get("metadata") or {}
        name = meta.get("name") or ""
        slug = None
        if kind == "username":
            slug = name.lstrip("@").lower() or None
        elif kind == "number":
            digits = "".join(c for c in name if c.isdigit())
            slug = digits or None
        elif kind == "gift":
            image = meta.get("image") or ""
            m = image.rsplit("/gift/", 1)
            if len(m) == 2:
                slug = m[1].split(".")[0] or None
        raw_addr = (it.get("address") or "")
        return {
            "name": name or None,
            "slug": slug,
            "nft_address": toncell.friendly_address(raw_addr)
            if raw_addr else None,
            "nft_address_raw": raw_addr or None,
            "dns": it.get("dns"),
            "collection_address": (it.get("collection") or {}).get(
                "address"),
            "image": meta.get("image"),
        }

    def _find_owned_nft(self, account, kind, slug=None, nft_address=None):
        """Locate one owned NFT item (tonapi view) or raise
        NFT_NOT_OWNED. Usernames/numbers scan their pinned collection;
        gifts scan the wallet's NFTs unfiltered (per-design
        collections) and match by slug from the metadata image."""
        address = (account or {}).get("address")
        if not address:
            raise ServiceError("INVALID_ACCOUNT", "account.address required")
        quoted = urllib.parse.quote(address, safe="")
        if kind in verify_mod.PINNED_COLLECTIONS:
            coll_q = urllib.parse.quote(
                verify_mod.PINNED_COLLECTIONS[kind], safe="")
            path = f"/accounts/{quoted}/nfts?collection={coll_q}&limit=100"
        else:
            path = f"/accounts/{quoted}/nfts?limit=100"
        try:
            data = self._tonapi_get(path)
        except FragmentError:
            raise
        except Exception as e:
            raise FragmentError("WALLET_LOOKUP_FAILED", str(e)[:200])
        want_raw = toncell.raw_address(nft_address) if nft_address \
            else None
        for it in data.get("nft_items") or []:
            view = self._nft_view(it, kind)
            if want_raw:
                if view["nft_address_raw"] \
                        and toncell.raw_address(view["nft_address_raw"]) \
                        == want_raw:
                    return view
            elif slug and view["slug"] == slug:
                return view
        raise ServiceError(
            "NFT_NOT_OWNED",
            f"no {kind} NFT matching "
            f"{nft_address or slug} in the session wallet",
            http=404)

    # ---------- NFT transfer preparation ----------
    @_lane("purchase")
    def create_transfer_order(self, customer_id, account, kind, slug,
                              to_address, nft_address=None,
                              callback_url=None, session_id=None,
                     webhook_secret=None):
        """Prepare a wallet-to-wallet NFT transfer (TEP-62). Fragment
        exposes no /api method for wallet-address transfers; the item
        contracts implement the standard TON NFT interface, so the
        prepared message is built here and verified + signed locally
        by the owner's SDK like every other payment."""
        _require_fragment_up()
        if kind not in ITEM_TYPES:
            raise ServiceError("VALIDATION_ERROR", f"unknown kind {kind}")
        try:
            to_raw = toncell.raw_address(to_address)
        except Exception:
            raise ServiceError("VALIDATION_ERROR",
                               "to_address is not a TON address")
        view = self._find_owned_nft(account, kind, slug=slug,
                                    nft_address=nft_address)
        nft_raw = view["nft_address_raw"]
        payload = toncell.nft_transfer_payload(
            to_raw, account["address"],
            forward_amount=TRANSFER_FORWARD_NANO)
        detail = {"kind": kind, "slug": view["slug"] or slug,
                  "name": view["name"],
                  "nft_address": nft_raw, "to_address": to_raw,
                  "amount_nano": TRANSFER_VALUE_NANO,
                  "collection_address": view["collection_address"]}
        order, fresh = self.store.create(
            customer_id, "transfer", view["slug"] or slug or "", "TON",
            "ton", amount=TRANSFER_VALUE_NANO,
            callback_url=callback_url, detail=detail,
            session_id=session_id,
            webhook_secret=webhook_secret)
        payment = {"valid_until": int(time.time()) + PAYMENT_TTL_S,
                   "network": "-239", "from": account.get("address"),
                   "messages": [{"address": nft_raw,
                                 "amount": str(TRANSFER_VALUE_NANO),
                                 "payload": payload,
                                 "role": "transfer"}]}
        # Server-side sanity with the same checklist the SDK runs.
        verify_mod.verify_transfer(
            detail, payment, own_wallet_address=account.get("address"),
            nft_owner_address=account.get("address"),
            nft_collection_address=view["collection_address"],
            max_ton_per_order=10 ** 15)
        order = self.store.set_prepared(order["id"], "", payment)
        return order, payment

    # ---------- signed submission ----------
    @_lane("purchase")
    def submit_boc(self, customer_id, cookies, account, order_id, boc_b64):
        order = self.store.get(order_id)
        if not order or order["customer_id"] != customer_id:
            raise ServiceError("ORDER_NOT_FOUND", order_id)
        if order["status"] != "prepared":
            raise ServiceError("ORDER_NOT_PAYABLE", order["status"])
        payment = json.loads(order["payment_json"])
        if payment["valid_until"] < time.time():
            failed = self.store.update(order_id, status="failed",
                                       error="ORDER_EXPIRED")
            self._notify(failed)
            raise ServiceError("ORDER_EXPIRED", order_id)
        try:
            base64.b64decode(boc_b64, validate=True)
        except Exception:
            raise ServiceError("INVALID_SIGNED_MESSAGE", "boc is not base64")

        self.store.update(order_id, status="submitted", boc=boc_b64)
        try:
            self._broadcast(boc_b64)
        except ServiceError:
            # The broadcast request may or may not have reached the
            # chain — its outcome is uncertain, so the order becomes
            # ambiguous (reconcile on-chain by tx hash; NEVER re-pay).
            amb = self.store.update(order_id, status="ambiguous",
                                    error="BROADCAST_UNCERTAIN")
            self._notify(amb)
            return amb
        self.store.update(order_id, status="processing")

        detail = {}
        if order.get("detail_json"):
            try:
                detail = json.loads(order["detail_json"])
            except ValueError:
                detail = {}
        product = order["product"]

        if product == "transfer":
            # The broadcast IS the transfer: the NFT item contract
            # settles it on-chain. No Fragment confirmation exists.
            done = self.store.mark_success(order_id)
            self._notify(done)
            return done

        client = FragmentClient(cookies)
        confirm_info = detail.get("confirm") or {}
        link = {"confirm_method": confirm_info.get("method"),
                "confirm_params": confirm_info.get("params")}
        try:
            if product in ("bid", "buy"):
                # Marketplace actions have no state method: confirmReq
                # is the whole confirmation (reference client behaviour).
                client.confirm_flow(detail.get("page") or FRAGMENT_BASE,
                                    None, order["req_id"], account,
                                    boc_b64, link)
            elif product == "ads":
                client.confirm_flow(ADS_PAGE, "updateAdsState",
                                    order["req_id"], account, boc_b64,
                                    link)
            else:
                client.confirm(product, order["req_id"], account,
                               boc_b64,
                               {"confirm_method": None,
                                "confirm_params": None})
        except protection.FragmentUnavailable as e:
            # The breaker is open: the confirmation never reached
            # Fragment, but the payment is already broadcast —
            # ambiguous; reconcile on-chain, never re-pay.
            amb = self.store.update(order_id, status="ambiguous",
                                    error="FRAGMENT_UNAVAILABLE")
            self._notify(amb)
            return amb
        except FragmentError as e:
            # Marketplace payments settle on-chain via the auction
            # contract itself; a confirmReq failure after a successful
            # broadcast cannot be read as "not paid" — reconcile.
            # Transport-level confirm failures (unreachable / 429 /
            # 5xx) are equally uncertain: the confirmation may have
            # landed. Only a definitive Fragment business error fails
            # the order.
            if product in ("bid", "buy") or e.code in (
                    "TON_TRANSACTION_CONFIRMATION_UNCERTAIN",
                    "FRAGMENT_UNREACHABLE", "FRAGMENT_RATE_LIMITED",
                    "FRAGMENT_SERVER_ERROR"):
                amb = self.store.update(order_id, status="ambiguous",
                                        error=e.code)
                self._notify(amb)
                return amb
            failed = self.store.update(order_id, status="failed",
                                       error=e.code)
            self._notify(failed)
            raise ServiceError(e.code, e.message)
        done = self.store.mark_success(order_id)
        self._notify(done)
        return done

    # ---------- wallet ----------
    @_lane("read")
    def wallet_balance(self, customer_id, account):
        """On-chain balance of the session's own wallet.

        Fragment is non-custodial and its web API exposes no balance or
        history method (checked against every public client), so the
        balance is read from the TON blockchain via tonapi for the
        wallet address bound to the caller's session."""
        address = (account or {}).get("address")
        if not address:
            raise ServiceError("INVALID_ACCOUNT", "account.address required")
        quoted = urllib.parse.quote(address, safe="")
        try:
            info = self._tonapi_get(f"/blockchain/accounts/{quoted}")
            jettons = self._tonapi_get(f"/accounts/{quoted}/jettons")
        except FragmentError:
            raise
        except Exception as e:
            raise FragmentError("WALLET_LOOKUP_FAILED", str(e)[:200])
        ton_nano = int(info.get("balance") or 0)
        usdt_raw = 0
        for j in jettons.get("balances") or []:
            if (j.get("jetton") or {}).get("address") == USDT_MASTER:
                usdt_raw = int(j.get("balance") or 0)
                break
        return {
            "address": address,
            "ton_balance_nano": ton_nano,
            "ton_balance": str(Decimal(ton_nano) / Decimal(10 ** 9)),
            "usdt_balance_raw": usdt_raw,
            "usdt_balance": str(Decimal(usdt_raw) / Decimal(10 ** 6)),
            "source": "on-chain via tonapi (Fragment holds no balance)",
        }

    @_lane("read")
    def wallet_transactions(self, customer_id, account, limit=20):
        """On-chain transfer history of the session's own wallet.

        Fragment exposes no history API, so — like the balance — the
        history is read from the TON blockchain via tonapi for the
        wallet address bound to the caller's session: recent account
        events, flattened to their TON / jetton transfer actions.
        Transfers whose counterparty is one of Fragment's pinned
        receiving addresses (engine/verify.py) are labelled as
        Fragment payments; nothing else is inferred."""
        address = (account or {}).get("address")
        if not address:
            raise ServiceError("INVALID_ACCOUNT", "account.address required")
        limit = max(1, min(int(limit), 100))
        quoted = urllib.parse.quote(address, safe="")
        try:
            data = self._tonapi_get(
                f"/accounts/{quoted}/events?limit={limit}")
        except FragmentError:
            raise
        except Exception as e:
            raise FragmentError("WALLET_LOOKUP_FAILED", str(e)[:200])
        own_hex = _address_hex(address)
        entries = []
        for event in data.get("events") or []:
            for action in event.get("actions") or []:
                entry = _transfer_entry(action, event, own_hex)
                if entry:
                    entries.append(entry)
        return {
            "address": address,
            "transactions": entries,
            "count": len(entries),
            "source": "tonapi (on-chain wallet history)",
        }

    @staticmethod
    def _tonapi_get(path):
        """Chain read (tonapi) with retry + exponential backoff —
        this is the reconciliation path, so transient provider
        failures must not lose a reconciliation. Attempts and backoff
        live in protection (CHAIN_READ_ATTEMPTS / CHAIN_READ_BACKOFF_S).
        Chain reads are never blocked by the Fragment breakers."""
        last = None
        for attempt in range(protection.CHAIN_READ_ATTEMPTS):
            req = urllib.request.Request(
                TONAPI_BASE + path, headers={"Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.loads(resp.read())
            except Exception as e:  # provider failure: back off, retry
                last = e
                if attempt + 1 < protection.CHAIN_READ_ATTEMPTS:
                    time.sleep(protection.CHAIN_READ_BACKOFF_S
                               * (2 ** attempt))
        raise FragmentError("WALLET_LOOKUP_FAILED", str(last)[:200])

    @staticmethod
    def _broadcast(boc_b64):
        req = urllib.request.Request(
            TONAPI_SEND, data=json.dumps({"boc": boc_b64}).encode(),
            method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp.read()
        except Exception as e:
            raise ServiceError("TRANSFER_NOT_SENT", str(e)[:200])

    # ---------- read models ----------
    def get_order(self, customer_id, order_id):
        order = self.store.get(order_id)
        if not order or order["customer_id"] != customer_id:
            raise ServiceError("ORDER_NOT_FOUND", order_id)
        return order

    def list_orders(self, customer_id, limit=50, offset=0):
        return self.store.list_orders(customer_id, limit, offset)
