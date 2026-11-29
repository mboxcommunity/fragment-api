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
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

from fragment_client import FragmentClient, FragmentError
from orders import OrderStore, fee_for
import verify as verify_mod
import webhooks

TONAPI_SEND = "https://tonapi.io/v2/blockchain/message"
TONAPI_BASE = "https://tonapi.io/v2"
USDT_MASTER = "EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs"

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

    # ---------- webhooks ----------
    def _notify(self, order):
        """Fire the order's webhook if it has one and is terminal.
        Best-effort: webhook failures never affect the order flow."""
        if not order or not order.get("callback_url"):
            return
        if order.get("status") not in TERMINAL_STATUSES:
            return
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
        })

    # ---------- order creation ----------
    def create_order(self, customer_id, cookies, account, product,
                     username, currency="TON", amount=None, months=None,
                     idempotency_key=None, max_cost=None,
                     callback_url=None):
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
            callback_url=callback_url)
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
            failed = self.store.update(order_id, status="failed",
                                       error="ORDER_EXPIRED")
            self._notify(failed)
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
    def wallet_balance(self, account):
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

    def wallet_transactions(self, account, limit=20):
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
        req = urllib.request.Request(TONAPI_BASE + path,
                                     headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read())
        except Exception as e:
            raise FragmentError("WALLET_LOOKUP_FAILED", str(e)[:200])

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
