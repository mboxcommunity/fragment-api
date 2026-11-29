# Fragment API — Fee Policy (Technical Specification)

**Simple Pricing. One Rate. All Services.**

Fragment API charges just **0.01% per successful transaction** across all
supported services. No complicated pricing tiers. No hidden transaction
fees. Just transparent, usage-based pricing.

## The rate

- **One rate: 0.01%** of the transaction value, on every supported purchase
  service — Telegram Stars, Telegram Premium, collectible usernames,
  +888 numbers, Telegram Gifts, and Telegram Ads credit.
- Category-specific rates may be reviewed later as volume grows; the
  current policy is one flat rate for everything.

## Examples

| Transaction value | API fee |
|---|---|
| 50 TON | 0.005 TON |
| 100 TON | 0.01 TON |
| 1,000 TON | 0.1 TON |
| 3,699 TON | 0.3699 TON |

## Rules

1. **Successful transactions only.** A failed, expired or refunded order is
   never charged a fee.
2. **No double charging.** Retries and status reconciliation never book a
   fee twice. The fee is recorded exactly once, at the moment an order
   transitions to success.
3. **Rounding: always down.** The fee is computed with integer math in the
   payment currency's smallest unit (nanoTON for TON, micro-units for
   USDT) and rounds down — in the customer's favour.
4. **No minimum fee.** If the computed fee rounds to zero, no fee leg is
   added and nothing is charged.
5. **Fee currency = payment currency.** Fees are charged in TON or USDT —
   the currency the purchase is paid in — never in the delivered product.
   A Stars purchase does not pay its fee in Stars; "0.005 Stars equivalent"
   for a 50-Stars order means 0.01% of that order's TON/USDT value.
6. **TON orders:** the fee travels as its own leg inside the customer's
   signed transaction and is verifiable on-chain.
7. **USDT orders:** the fee is recorded in the order ledger and settled
   periodically.
8. **NFT transfers carry no service fee.**
9. **Transparency.** Every order record shows the transaction value, the
   fee charged and the resulting net amount. The customer's SDK enforces
   its own fee cap independently — a payment whose fee exceeds the cap is
   never signed.
