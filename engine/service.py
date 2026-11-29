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
import json
import time
import urllib.request

from fragment_client import FragmentClient, FragmentError
from orders import OrderStore, fee_for
import verify as verify_mod

TONAPI_SEND = "https://tonapi.io/v2/blockchain/message"

# Our fee wallet (friendly form). Configurable at deploy; the SDK pins
# this address in its own release — a server can never rename it.
FEE_WALLET = "UQC3YLJkrL4hWykTbLNfR0oGjDm95f2wBhmllW5GdItX7fTA"  # owner's Fragment wallet (his choice, 2026-11-29)

PAYMENT_TTL_S = 600  # prepared-payment validity we advertise to the SDK


class ServiceError(Exception):
    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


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

    # ---------- order creation ----------
    def create_order(self, customer_id, cookies, account, product,
                     username, currency="TON", amount=None, months=None,
                     idempotency_key=None):
        order, fresh = self.store.create(
            customer_id, product, username, currency,
            "usdt_ton" if currency == "USDT" else "ton",
            amount=amount, months=months, idempotency_key=idempotency_key)
        if not fresh:
            if order["status"] in ("prepared", "created") and order["payment_json"]:
                return order, json.loads(order["payment_json"])
            return order, None

        client = FragmentClient(cookies)
        if product == "stars":
            found = client.search_stars_recipient(username)
            if not found:
                self.store.update(order["id"], status="failed",
                                  error="USER_NOT_FOUND")
                raise ServiceError("USER_NOT_FOUND", username)
            req_id, link = client.create_stars_order(
                found["recipient"], int(amount), order["payment_method"],
                account)
        else:
            found = client.search_premium_recipient(username, int(months))
            if not found:
                self.store.update(order["id"], status="failed",
                                  error="USER_NOT_FOUND")
                raise ServiceError("USER_NOT_FOUND", username)
            req_id, link = client.create_premium_order(
                found["recipient"], int(months), order["payment_method"],
                account)

        messages = _roles_from_fragment_tx(link, currency)
        frag_total = sum(int(m["amount"]) for m in messages)
        fee = fee_for(frag_total, self.fee_percent) \
            if self.fee_percent is not None else fee_for(frag_total)
        if currency == "TON" and fee > 0:
            messages.append({"address": self.fee_wallet,
                             "amount": str(fee), "role": "fee"})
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
            max_ton_per_order=10**15, max_usdt_per_order=10**12) \
            if currency == "TON" else None

        order = self.store.set_prepared(order["id"], req_id, payment)
        return order, payment

    # ---------- signed submission ----------
    def submit_boc(self, customer_id, cookies, account, order_id, boc_b64):
        order = self.store.get(order_id)
        if not order or order["customer_id"] != customer_id:
            raise ServiceError("ORDER_NOT_FOUND", order_id)
        if order["status"] != "prepared":
            raise ServiceError("ORDER_NOT_PAYABLE", order["status"])
        payment = json.loads(order["payment_json"])
        if payment["valid_until"] < time.time():
            self.store.update(order_id, status="failed", error="ORDER_EXPIRED")
            raise ServiceError("ORDER_EXPIRED", order_id)
        try:
            base64.b64decode(boc_b64, validate=True)
        except Exception:
            raise ServiceError("INVALID_SIGNED_MESSAGE", "boc is not base64")

        self.store.update(order_id, status="submitted", boc=boc_b64)
        self._broadcast(boc_b64)
        self.store.update(order_id, status="processing")

        client = FragmentClient(cookies)
        link = {"confirm_method": None, "confirm_params": None}
        try:
            client.confirm(order["product"], order["req_id"], account,
                           boc_b64, link)
        except FragmentError as e:
            if e.code == "TON_TRANSACTION_CONFIRMATION_UNCERTAIN":
                self.store.update(order_id, status="ambiguous",
                                  error=e.code)
                return self.store.get(order_id)
            self.store.update(order_id, status="failed", error=e.code)
            raise ServiceError(e.code, e.message)
        return self.store.mark_success(order_id)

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
