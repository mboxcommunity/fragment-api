# Fragment API — Telegram Stars & Premium, without your seed

An independent Fragment purchasing API with **local signing**: our server
prepares the payment, your SDK verifies it and signs it **on your machine**.
Your wallet seed never leaves your server — no endpoint accepts a seed.

- **API:** https://fragment-api.mboxcommunity.org
- **Web / docs:** https://fragment.mboxcommunity.org
- **Fee:** 0.01% (KYC mode) — a ceiling, not an intro rate. It will never
  increase; as volume grows it may decrease.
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
| `engine/` | Fragment internal-API client, order store, fee ledger, prepared-payment verification, TON helper |
| `api/` | REST server (`/api/v1/*`) + API-key/session auth |
| `sdk/` | Python SDK with local signing |
| `web/` | Landing + docs site |
| `docs/` | Protocol research notes (from public sources) |

## Quick start (SDK)

```python
from fragment_api_sdk import FragmentAPI

api = FragmentAPI(api_key="mfrag_…", cookies={...}, seed="<24 words — stays on your server>",
                  max_ton_per_order=5_000_000_000)   # mandatory spend limit
order = api.buy_stars("@durov", 100)
print(order["status"])   # success
```

## Security model

- Seed-free by design; cookies are session tokens (revocable, cannot move
  funds on their own) and are held in server memory only.
- Fragment + fee addresses are **pinned in the SDK release** — a server
  can never rename them at runtime.
- Fees travel as a separate leg inside your own signed transaction —
  verify every fee on-chain.

## License

MIT — see `LICENSE`.
