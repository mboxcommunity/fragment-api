"""Prepared-payment verification — the local-signing safety checklist.

Shared by the server (to sanity-check what it prepared) and by the
customer SDK (the real trust boundary: the SDK runs this BEFORE signing,
on the customer's own machine). Any failure raises UntrustedPayment and
nothing is signed or sent.

Checklist adapted from the public v3 local-signing design — see
docs/research-purchase-flow.md section (c).
"""

# Fragment's own receiving addresses, pinned in code (never trusted
# from a server response). Source: v3 guide via research doc (c)(3).
PINNED_FRAGMENT_ADDRESSES = {
    "UQBAjaOyi2wGWlk-EDkSabqqnF-MrrwMadnwqrurKpkla4QB",
    "UQCFJEP4WZ_mpdo0_kMEmsTgvrMHG7K_tWY16pQhKHwoOtFz",
    "UQBeab7D38RIwypegbN7YZgQzwDbb8QfMMwY8ouJc3qPl4CJ",
}

# Telegram collectible collections on TON (verified via tonapi
# 2026-11-29 — docs/research-auctions.md section (d)). Compared in raw
# form. Gift collections are per-design (dozens), so no pinned gift
# collection exists — gift transfers pin ownership + payload instead.
PINNED_COLLECTIONS = {
    "username": "EQCA14o1-VWhS2efqoh_9M1b_A9DtKTuoqfmkn83AbJzwnPi",
    "number": "EQAOQdwdw8kGftJCSFgOErM1mBjYPe4DBPq8-AhF6vr9si5N",
}

DEFAULT_MAX_FEE_PERCENT = 0.01      # our service fee (owner, 2026-11-29)
HARD_MAX_FEE_PERCENT = 5.0          # SDK-side absolute cap, user-configurable
MAX_SIGNED_TTL_S = 120              # signed message lifetime clamp


class UntrustedPayment(Exception):
    def __init__(self, check, detail=""):
        super().__init__(f"UNTRUSTED_PAYMENT [{check}] {detail}")
        self.code = "UNTRUSTED_PAYMENT"
        self.check = check


def _load_toncell():
    """toncell lives beside this module in both layouts (engine/ for
    the repo + server, fragment_api_sdk/ for the packaged SDK)."""
    try:
        import toncell
        return toncell
    except ImportError:
        from . import toncell as _tc
        return _tc


def verify_payment(order, payment, *, own_wallet_address,
                   own_usdt_wallet=None, pinned_service_wallets,
                   max_fee_percent=DEFAULT_MAX_FEE_PERCENT,
                   max_ton_per_order=None, max_usdt_per_order=None):
    """Verify a prepared payment against the client's own order.

    order:    {product, amount|months, username, currency, payment_method}
    payment:  {valid_until, network, from, messages:[{address, amount,
              payload?, role}]} — amounts are integer strings in the
              currency's smallest unit (nanoton / USDT 1e-6).
    Returns a summary dict {fragment_nano, fee_nano, total_nano} on success.
    Raises UntrustedPayment on any failed check.
    """
    msgs = payment.get("messages") or []

    # (2) payer binding + network
    if payment.get("network") not in ("-239", None):
        raise UntrustedPayment("network", str(payment.get("network")))
    if payment.get("from") and payment["from"] != own_wallet_address:
        raise UntrustedPayment("payer", "payment.from is not the own wallet")

    # (1) structure: KYC orders carry fragment (+ optional fee) legs only.
    roles = [m.get("role") for m in msgs]
    if "middle" in roles:
        raise UntrustedPayment("structure", "middle leg in a KYC order")
    if roles.count("fragment") != 1:
        raise UntrustedPayment("structure", f"roles={roles}")
    if any(r not in ("fragment", "fee") for r in roles):
        raise UntrustedPayment("structure", f"unknown role in {roles}")

    frag = msgs[roles.index("fragment")]
    fee = msgs[roles.index("fee")] if "fee" in roles else None

    currency = (order.get("currency") or "TON").upper()
    if currency == "TON":
        # (3) fragment leg must target a pinned Fragment address
        if frag.get("address") not in PINNED_FRAGMENT_ADDRESSES:
            raise UntrustedPayment("fragment_address", str(frag.get("address")))
    else:  # USDT: message goes to the client's OWN jetton wallet
        # (4) own USDT wallet only. The "__skip__" sentinel is used by
        # the SERVER-side sanity pass, which cannot know the customer's
        # jetton wallet address; the customer's SDK always passes the
        # real address and enforces this check before signing.
        if own_usdt_wallet is None:
            raise UntrustedPayment("usdt_wallet", "own USDT wallet unknown")
        if own_usdt_wallet != "__skip__" and \
                frag.get("address") != own_usdt_wallet:
            raise UntrustedPayment("usdt_wallet", str(frag.get("address")))
        # NOTE: the Fragment destination inside the jetton payload is
        # verified by the SDK's payload parser (SDK layer), not here.

    frag_amount = int(frag.get("amount") or 0)
    fee_amount = int(fee.get("amount") or 0) if fee else 0

    if fee is not None:
        # (5) fee leg only to a pinned service wallet
        if fee.get("address") not in pinned_service_wallets:
            raise UntrustedPayment("fee_address", str(fee.get("address")))
        # (6) fee ceiling, same currency
        if frag_amount > 0 and fee_amount * 100.0 / frag_amount > max_fee_percent:
            raise UntrustedPayment(
                "fee_ceiling",
                f"fee {fee_amount} > {max_fee_percent}% of {frag_amount}")

    # (7) mandatory per-order spend limits
    total = frag_amount + fee_amount
    if currency == "TON":
        if max_ton_per_order is None:
            raise UntrustedPayment("limits", "max_ton_per_order not set")
        if total > int(max_ton_per_order):
            raise UntrustedPayment("limits", f"total {total} over TON limit")
    else:
        if max_usdt_per_order is None:
            raise UntrustedPayment("limits", "max_usdt_per_order not set")
        if total > int(max_usdt_per_order):
            raise UntrustedPayment("limits", f"total {total} over USDT limit")

    return {"fragment_amount": frag_amount, "fee_amount": fee_amount,
            "total_amount": total, "currency": currency}


def verify_marketplace_payment(order, payment, *, own_wallet_address,
                               expected_principal_nano,
                               pinned_service_wallets,
                               max_fee_percent=DEFAULT_MAX_FEE_PERCENT,
                               max_ton_per_order=None):
    """Checklist for marketplace payments (bids, fixed-price buys, ads
    credit). The shape differs from Stars/Premium purchases: Fragment
    sends the payment to the item's auction/NFT contract, which is NOT
    one of the pinned purchase addresses — so instead of pinning the
    destination, the checklist pins the ECONOMICS, mirroring the
    reference client's prepare_transaction validation:

    (1) structure: fragment legs (+ at most one fee leg) only; a
        'middle' leg or any unknown role is refused.
    (2) payer binding + TON mainnet, same as purchases.
    (3) principal coverage: the fragment legs' total attached value
        must be >= the principal the client itself asked for (the bid
        / listed price / ads amount, in nanoton). Fragment may attach
        MORE (gas/reserve rides inside the transaction), never less.
    (4) fee leg only to a pinned service wallet, <= max_fee_percent
        of the principal.
    (5) mandatory per-order spend limit over the grand total.

    The order's own detail (slug/account + amount) is what the client
    requested; the server cannot lower the principal without failing
    (3), and cannot raise the total past (5).
    """
    msgs = payment.get("messages") or []
    if payment.get("network") not in ("-239", None):
        raise UntrustedPayment("network", str(payment.get("network")))
    if payment.get("from") and payment["from"] != own_wallet_address:
        raise UntrustedPayment("payer", "payment.from is not the own wallet")

    roles = [m.get("role") for m in msgs]
    if "middle" in roles:
        raise UntrustedPayment("structure", "middle leg in a KYC order")
    if any(r not in ("fragment", "fee") for r in roles):
        raise UntrustedPayment("structure", f"unknown role in {roles}")
    if roles.count("fragment") < 1:
        raise UntrustedPayment("structure", "no fragment leg")
    if roles.count("fee") > 1:
        raise UntrustedPayment("structure", "multiple fee legs")

    principal = int(expected_principal_nano)
    frag_total = sum(int(m.get("amount") or 0) for m in msgs
                     if m.get("role") == "fragment")
    fee = next((m for m in msgs if m.get("role") == "fee"), None)
    fee_amount = int(fee.get("amount") or 0) if fee else 0
    total = frag_total + fee_amount

    if frag_total < principal:
        raise UntrustedPayment(
            "principal",
            f"attached {frag_total} < principal {principal}")
    if fee is not None:
        if fee.get("address") not in pinned_service_wallets:
            raise UntrustedPayment("fee_address", str(fee.get("address")))
        if principal > 0 and fee_amount * 100.0 / principal \
                > max_fee_percent:
            raise UntrustedPayment(
                "fee_ceiling",
                f"fee {fee_amount} > {max_fee_percent}% of {principal}")
    if max_ton_per_order is None:
        raise UntrustedPayment("limits", "max_ton_per_order not set")
    if total > int(max_ton_per_order):
        raise UntrustedPayment("limits", f"total {total} over TON limit")
    return {"fragment_amount": frag_total, "fee_amount": fee_amount,
            "total_amount": total, "currency": "TON",
            "principal_amount": principal}


def verify_transfer(order, payment, *, own_wallet_address,
                    nft_owner_address=None, nft_collection_address=None,
                    max_ton_per_order=None):
    """Checklist for a prepared NFT transfer (usernames/numbers/gifts).

    A transfer is one message from the owner's wallet to the NFT item
    contract carrying the standard TEP-62 transfer body. The SDK
    supplies nft_owner_address / nft_collection_address from its OWN
    tonapi read of the item (never from our server), and this checklist
    verifies:

    (1) structure: exactly one 'transfer' message, no other legs.
    (2) payer binding + TON mainnet.
    (3) destination == the order's NFT item address.
    (4) attached value == the order's declared value, and the total
        is within the mandatory per-order spend limit.
    (5) the payload decodes as a TEP-62 transfer whose new_owner is
        exactly the order's recipient and whose forward_amount is
        smaller than the attached value.
    (6) ownership: the item's on-chain owner (SDK's own read) is the
        client's own wallet.
    (7) collection: for usernames/numbers the item's collection must
        be the pinned Telegram collection. Gift collections are
        per-design, so for gifts (6)+(5) are the provenance checks.
    """
    toncell = _load_toncell()

    msgs = payment.get("messages") or []
    if payment.get("network") not in ("-239", None):
        raise UntrustedPayment("network", str(payment.get("network")))
    if payment.get("from") and payment["from"] != own_wallet_address:
        raise UntrustedPayment("payer", "payment.from is not the own wallet")
    if len(msgs) != 1 or msgs[0].get("role") != "transfer":
        raise UntrustedPayment("structure",
                               f"roles={[m.get('role') for m in msgs]}")
    msg = msgs[0]

    def _raw(addr):
        try:
            return toncell.raw_address(addr)
        except Exception:
            raise UntrustedPayment("address", f"unparseable: {addr}")

    if _raw(msg.get("address")) != _raw(order.get("nft_address")):
        raise UntrustedPayment("nft_address", str(msg.get("address")))
    amount = int(msg.get("amount") or 0)
    if amount != int(order.get("amount_nano") or 0):
        raise UntrustedPayment("amount",
                               f"{amount} != {order.get('amount_nano')}")
    if max_ton_per_order is None:
        raise UntrustedPayment("limits", "max_ton_per_order not set")
    if amount > int(max_ton_per_order):
        raise UntrustedPayment("limits", f"total {amount} over TON limit")

    payload = msg.get("payload")
    if not payload:
        raise UntrustedPayment("payload", "transfer payload missing")
    try:
        body = toncell.parse_nft_transfer_payload(payload)
    except Exception as e:
        raise UntrustedPayment("payload", f"undecodable: {e}")
    if body["op"] != toncell.NFT_TRANSFER_OP:
        raise UntrustedPayment("payload", f"op {body['op']:#x}")
    if body["new_owner"] is None \
            or _raw(body["new_owner"]) != _raw(order.get("to_address")):
        raise UntrustedPayment("payload", "new_owner mismatch")
    if body["forward_amount"] >= amount:
        raise UntrustedPayment("payload", "forward_amount >= value")

    if not nft_owner_address:
        raise UntrustedPayment("ownership", "no independent owner read")
    if _raw(nft_owner_address) != _raw(own_wallet_address):
        raise UntrustedPayment("ownership",
                               "NFT is not owned by the own wallet")
    kind = order.get("kind")
    if kind in PINNED_COLLECTIONS:
        if not nft_collection_address:
            raise UntrustedPayment("collection", "no collection read")
        if _raw(nft_collection_address) \
                != _raw(PINNED_COLLECTIONS[kind]):
            raise UntrustedPayment("collection",
                                   str(nft_collection_address))
    return {"total_amount": amount, "currency": "TON",
            "nft_address": order.get("nft_address"),
            "to_address": order.get("to_address")}
