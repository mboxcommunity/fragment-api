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

**No API key is needed** — your Fragment cookies are the credential. API keys are retired: the server rejects any request that presents one (`API_KEYS_RETIRED`). Version 0.1.1 is the full-featured SDK: Stars/Premium buys with `max_cost` caps, marketplace (usernames / +888 numbers / gifts) bid/buy/transfer, Telegram Ads recharge, `callback_url` webhooks signed with your session's `webhook_secret` (verify with `verify_webhook_signature(...)`; the SDK stores the secret as `api.webhook_secret`), on-chain `wallet_balance()` / `wallet_transactions()`, and batch preparation via `create_queue(items)` / `get_queue(job_id)`.

Spend limits are mandatory — the SDK refuses to operate without them, and refuses to sign any payment that fails verification (order mismatch, unpinned destination, fee above cap, expired payment).

Full documentation: https://fragment.mboxcommunity.org/docs.html
