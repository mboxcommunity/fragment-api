# Fragment API — Telegram Stars, Premium, collectibles & Ads — your seed stays on your server

An independent Fragment purchasing API with **local signing**: our server
prepares the payment, your SDK verifies it and signs it **on your machine**.
Your wallet seed never leaves your server — no endpoint accepts a seed.

Beyond Stars/Premium, the API covers the Fragment marketplace:
**usernames** and **+888 anonymous numbers** (search, auction state,
bids, fixed-price buys, owned-NFT listing, wallet-to-wallet transfers),
**collectible gifts** (search, bids, buys, transfers), **Telegram Ads
credit** (TON), and a cached **price feed** — all through the same
prepare → verify → sign → submit pipeline.

- **API:** https://fragment-api.mboxcommunity.org
- **Web / docs:** https://fragment.mboxcommunity.org
- **Fee:** 0.01% flat on every purchase service, successful transactions only — see `docs/fee-policy.md`.
- **Mode:** KYC only. Purchases run under *your* Fragment account and
  *your* wallet. There is no no-KYC mode.

> Independent service — not affiliated with Telegram or Fragment. Fragment
> itself offers no official API; like every "Fragment API", this is
> third-party automation under your own account, and Fragment's terms apply.

## How it works

1. **Order** — you call the API with your Fragment session + recipient.
   The engine creates the order on Fragment and prepares the exact
   payment transaction.
2. **Verify** — your SDK checks the prepared payment against *your*
   request: pinned Fragment addresses, your own wallet only, fee within
   your cap, ≤120 s signature expiry, your mandatory spend limits.
   Any failure → nothing is signed.
3. **Sign locally** — the SDK signs with your seed on your server and
   submits the signed transaction; the engine confirms delivery with
   Fragment and closes the order. Uncertain outcomes are reconciled by
   order id — never re-paid blindly.

## Layout

| Path | What |
|---|---|
| `engine/` | Fragment internal-API client, order store, fee ledger, prepared-payment verification, TON helper, marketplace HTML parsers, TON cell toolkit |
| `api/` | REST server (`/api/v1/*`) + API-key/session auth |
| `sdk/` | Python SDK with local signing (`fragment-api-sdk`, 0.1.1) |
| `sdk/js/` | JavaScript/TypeScript SDK (`fragment-api-sdk`, 0.1.1) — same surface, TypeScript port of the checklist |
| `web/` | Landing + docs site |
| `docs/` | Protocol research notes (from public sources) |

## Endpoints (summary)

Purchases: `POST /api/v1/stars/buy`, `POST /api/v1/premium/buy`,
`POST /api/v1/orders/{id}/submit`, `GET /api/v1/orders[/{id}]`,
`POST /api/v1/queue` + `GET /api/v1/queue/{id}` (preparation: up to 5
items in parallel per job; signing stays per-order).
Wallet: `GET /api/v1/wallet/balance`, `GET /api/v1/wallet/transactions`
(on-chain via tonapi).
Marketplace (session required): `GET /api/v1/usernames/search`,
`GET /api/v1/usernames/{slug}`, `POST …/bid`, `POST …/buy`,
`GET /api/v1/usernames/owned`, `POST …/transfer` — mirrored under
`/api/v1/numbers/…` and (search/info/bid/buy/transfer) `/api/v1/gifts/…`.
Ads: `POST /api/v1/ads/recharge`. Prices: `GET /api/v1/prices`,
`GET /api/v1/prices/feed` (cached snapshot; `503 PRICES_UNAVAILABLE`
when no house session — prices are never invented).
Full reference: https://fragment.mboxcommunity.org/docs.html

## Quick start (SDK)

```python
from fragment_api_sdk import FragmentAPI

api = FragmentAPI(cookies={...}, seed="<24 words — stays on your server>",
                  max_ton_per_order=5_000_000_000)   # mandatory spend limit
# No API key needed — cookies are the credential. API keys are
# retired (the server rejects them with API_KEYS_RETIRED). Access is
# keyless-only, flood-guarded at 1,000 requests/hour per IP and per
# customer; the only charge is the 0.01% per-transaction fee. Each
# session returns a webhook_secret for verifying webhook deliveries.
order = api.buy_stars("@durov", 100)
print(order["status"])   # success

# Marketplace / gifts / ads / transfers — same local-signing flow
order = api.bid_username("shopname", "120")        # bid 120 TON
order = api.buy_number("88801234567")              # fixed-price buy
order = api.buy_ads_credit("@mychannel", "25")     # Ads credit, TON
order = api.transfer_username("myname", "UQ…recipient…")
```

JavaScript/TypeScript: see `sdk/js/` (`fragment-api-sdk`,
`FragmentAPI.create({cookies, seed, maxTonPerOrder})`, camelCase
methods mirroring the Python surface).

## Security model

- Local signing by design; cookies are session tokens (revocable, cannot move
  funds on their own) and are held in server memory only.
- Fragment + fee addresses are **pinned in the SDK release** — a server
  can never rename them at runtime.
- Fees travel as a separate leg inside your own signed transaction —
  verify every fee on-chain.

## License

MIT — see `LICENSE`.
