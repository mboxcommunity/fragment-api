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

DEFAULT_MAX_FEE_PERCENT = 0.01      # our service fee ceiling (owner, 2026-11-29)
HARD_MAX_FEE_PERCENT = 5.0          # SDK-side absolute cap, user-configurable
MAX_SIGNED_TTL_S = 120              # signed message lifetime clamp


class UntrustedPayment(Exception):
    def __init__(self, check, detail=""):
        super().__init__(f"UNTRUSTED_PAYMENT [{check}] {detail}")
        self.code = "UNTRUSTED_PAYMENT"
        self.check = check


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
        # (4) own USDT wallet only
        if own_usdt_wallet is None:
            raise UntrustedPayment("usdt_wallet", "own USDT wallet unknown")
        if frag.get("address") != own_usdt_wallet:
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
