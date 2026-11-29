# Fragment API — Python SDK

Buy Telegram Stars and Premium through [Fragment API](https://fragment.mboxcommunity.org) with **local signing**: the service prepares each payment, this SDK verifies it against a pinned checklist and signs it on your machine. Your wallet seed never leaves your server.

## Install

```
pip install fragment-api-sdk
```

Requires Python 3.10+ and Node 18+ (used by the bundled TON signing helper).

## Usage

```python
from fragment_api_sdk import FragmentAPI

api = FragmentAPI(
    cookies={"stel_ssid": "…", "stel_dt": "…", "stel_token": "…"},  # your Fragment session
    seed="word1 word2 … word24",             # used ONLY locally — never transmitted
    max_ton_per_order=5_000_000_000,         # mandatory spend limit (nanotons)
)

order = api.buy_stars("@durov", 100)         # verify → sign locally → submit
print(order["status"])                       # success

order = api.buy_premium("@durov", 12)        # 3 | 6 | 12 months
```

**No API key is needed** — your Fragment cookies are the credential (an admin-issued `api_key="mfrag_…"` may still be passed optionally). New in 0.2.0: `max_cost` price caps on buys, `callback_url` webhooks on terminal order status, `wallet_balance()`, and batch preparation via `create_queue(items)` / `get_queue(job_id)`. New in 0.2.1: `wallet_transactions(limit=20)` — your wallet's on-chain transfer history via tonapi, with Fragment payments labelled.

Spend limits are mandatory — the SDK refuses to operate without them, and refuses to sign any payment that fails verification (order mismatch, unpinned destination, fee above cap, expired payment).

Full documentation: https://fragment.mboxcommunity.org/docs.html
