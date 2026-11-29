# Fragment Purchase Flow — Protocol Research

Researched 2026-11-29 from public open-source clients only. Purpose: design our own
local-signing Fragment API service (KYC-only, fee 0.01% ceiling) on
fragment-api.mboxcommunity.org / fragment.mboxcommunity.org.

Sources:
- **S1** bbbuilt/fragment-stars-api (client SDK for fragment-api.space, server-side signing) — https://github.com/bbbuilt/fragment-stars-api
- **S2** fragment-api-lib (PyPI) + API v3 guide (fragment-api.net, local-signing design) — https://pypi.org/project/fragment-api-lib/ and https://fragment-api.net/en/api-v3
- **S3** fragment-api-py (PyPI / GitHub S1qwy/fragment-api-py, direct Fragment.com automation) — https://pypi.org/project/fragment-api-py/ and https://github.com/S1qwy/fragment-api-py

---

## (a) Order-creation flow and endpoints

### Fragment.com's own internal API (from S3 source)

All Fragment web operations go through one endpoint:

- `POST https://fragment.com/api?hash=<hash>` with `application/x-www-form-urlencoded`
  body `{method: <name>, ...params}`, header `X-Requested-With: XMLHttpRequest`,
  `referer` / `x-aj-referer` set to the page the call belongs to.
  (S3: `FragmentAPI/types/constants.py` — `FRAGMENT_API_URL = "https://fragment.com/api"`;
  `FragmentAPI/utils/http.py` — `FragmentTransport.call`.)
- The `hash` is **scraped from the target page's HTML** with regex `/api\?hash=([a-fA-F0-9]+)`,
  cached per page for 120 s (`HASH_TTL = 120.0`); if Fragment answers `error: "Bad request"`,
  the hash is force-refreshed once and the call retried once. Network failures on POST are
  never auto-replayed. (S3: `FragmentAPI/utils/http.py`.)
- HTTP transport in S3 uses curl_cffi with Chrome impersonation.

**Session cookies required** (S3: `FragmentAPI/types/constants.py`):
- Base session: `stel_ssid`, `stel_dt`, `stel_token`
  (`REQUIRED_COOKIE_KEYS`).
- Wallet-connected operations additionally: `stel_ton_token`
  (`REQUIRED_COOKIE_KEYS_WALLET`).
- fragment-api.space's KYC mode requires the same four: `stel_token`, `stel_ssid`,
  `stel_ton_token`, `stel_dt` (S1: `docs/no-kyc-vs-kyc.md`).

**Stars purchase sequence** (S3: `FragmentAPI/methods/purchases.py`, `_FLOWS["stars"]`,
page `https://fragment.com/stars/buy`):

1. `updateStarsBuyState` `{mode: "new", lv: "false", dh: <time_ns>}` — initialise page state.
2. `searchStarsRecipient` `{query: <username>, quantity: ""}` → `{found: {recipient, name, photo, myself}}`.
3. (Quote at any time: `updateStarsPrices` `{stars: "0", quantity: N}` → `cur_price` HTML.)
4. `initBuyStarsRequest` `{recipient, quantity, payment_method}` → `{req_id, amount}`.
5. `getBuyStarsLink` `{account: <JSON TON Connect account>, device: <JSON device fingerprint>, transaction: 1, id: req_id, show_sender: 0/1}`
   → a TON Connect-style transaction object (see (b)).

**Premium gift sequence** (page `https://fragment.com/premium/gift`):
`updatePremiumState` → `searchPremiumGiftRecipient` `{query, months}` →
`initGiftPremiumRequest` `{recipient, months, payment_method}` → `getGiftPremiumLink` (same params as Stars link).

Same pattern exists for giveaways (`initGiveawayStarsRequest`/`getGiveawayStarsLink`,
`initGiveawayPremiumRequest`/`getGiveawayPremiumLink`), Ads (`initAdsRechargeRequest`) and
Gateway (`initGatewayRechargeRequest`). (S3: `purchases.py` `_FLOWS`.)

**The `account` object** sent to the link call is a standard TON Connect account derived
offline from the payer seed: `{address (raw 0:…), chain: "-239", walletStateInit (base64 BoC), publicKey (hex)}`
(S3: `FragmentAPI/utils/auth.py` — `derive_account`). The `device` object is a Tonkeeper
fingerprint JSON (`DEVICE_INFO` in constants: platform android, appName Tonkeeper, features
SendTransaction/SignData).

**Fragment-side wallet login (how `stel_ton_token` is minted)** (S3: `utils/auth.py`):
the fragment.com homepage HTML embeds `Wallet.init(...)` containing a `ton_proof` challenge
string; the client signs it as a TON Connect ton_proof for domain `fragment.com` and calls
`checkTonProofAuth` `{account, device, proof}` → session cookies are set. Telegram login is
separate: oauth.telegram.org flow, then `logIn` `{auth: <tgAuthResult>}`. `linkWallet` links
the connected wallet to the account.

Limits visible in S3 constants: Stars min 50, max 10,000,000; Premium months ∈ {3, 6, 12};
gas reserve 0.05 TON (`GAS_RESERVE_NANOTON = 50_000_000`); USDT-on-TON master
`EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs`.

### fragment-api.space REST shapes (S1, server-side signing model)

Base `https://api.fragment-api.space`, **no API key** on client routes; the wallet seed is
sent Base64 in the request body and the service signs server-side.

| Method | Path | Notes |
|---|---|---|
| GET | `/health` | availability |
| GET | `/api/v1/prices` | TON + USDT-on-TON prices |
| GET | `/api/v1/commission/rates` | commission rates |
| POST | `/api/v1/stars/buy` | body `{username, amount (50–1,000,000), seed, payment_method: "ton"\|"usdt_ton", account_index?, wallet_address?, fragment_cookies? (Base64 JSON), fragment_local_storage?, max_cost?}` → `data.request_id` |
| GET | `/api/v1/queue/{request_id}` | poll until `completed` / `failed` / `timeout` (`queued`, `processing` are not final) |
| POST | `/api/v1/premium/buy` | body `{username, duration: 3\|6\|12, seed, payment_method}` — returns a **final result directly** (no polling contract) |
| POST | `/api/v1/premium/check-eligibility` | eligibility check |
| POST | `/api/v1/wallet/resolve` | resolve BIP39 12-word V5R1 `account_index` from seed+address (or verify pairing) |

Supported seeds (S1 README): 24-word TON mnemonic, supported 32-byte key, 12-word BIP39
mnemonic for V5R1 (default `account_index` 0). Seeds must never be sent as URL parameters.

`max_cost` (KYC Stars only): positive decimal string (TON ≤9 dp, USDT ≤6 dp); if checkout
exceeds it the API refuses to sign and the queue reports `FRAGMENT_PRICE_CHANGED`.

### fragment-api.net API v3 endpoints (S2, local-signing model)

Base `https://api.fragment-api.net`. JSON bodies; every answer has `success`, errors add
`error_code` + `message`. Auth key in `Authorization: Bearer <auth_key>` header.

| Method | Path | Auth |
|---|---|---|
| GET | `/v3/auth/challenge` | none → `{nonce, expires_at}` |
| POST | `/v3/auth` | none → `{auth_key, wallet}` |
| DELETE | `/v3/auth` | key (revoke) |
| GET | `/v3/config` | none → `{network, fee_wallet, fee_percent, middle_wallet, no_kyc_fee_percent, fragment_addresses, usdt_jetton_master}` |
| GET | `/v3/wallet` | key → `{address, wallet_type, state, seqno, balance_nano, usdt_raw}` |
| GET | `/v3/user_info?username=` | key → `{found, name, recipient_id, photo}` |
| POST | `/v3/orders` | key → `{order, payment, recipient_id}` |
| GET | `/v3/orders?limit&offset` | key |
| GET | `/v3/orders/{id}` | key (includes payment request while unpaid) |
| POST | `/v3/orders/submit` | key, body `{orders: [ids], boc}` |

---

## (b) What a prepared payment request contains

### From Fragment itself (S3)

`getBuyStarsLink` / `getGiftPremiumLink` returns a TON Connect `sendTransaction`-shaped
object: `{from, validUntil, network, messages: [{address, amount (nanoton string), payload (base64 BoC), stateInit?}], confirm_method?, confirm_params?}`.
S3's `prepare_transaction` (`FragmentAPI/utils/wallet.py`) deep-copies
`transaction.messages` into its prepared form, validates each message has a parseable
address, reads `validUntil` (defaults to now+300 s if absent), and rejects the invoice if
the Fragment-quoted principal exceeds the total attached native value. **The payload BoC is
opaque** — no public client constructs or parses it; it is produced only by Fragment's link
call and passed through verbatim. For USDT payments the message goes to the payer's own
jetton wallet and the payload is a jetton transfer whose destination is Fragment's address.

### From the v3 local-signing service (S2)

`POST /v3/orders` response:

```json
{
  "success": true,
  "order": {"id": "…", "ref_id": "Ref#…", "status": "created", "product": "stars",
            "amount": 50, "username": "durov", "cost": 0.75, "currency": "TON",
            "payment_method": "ton", "valid_until": 1790000900},
  "payment": {"valid_until": 1790000900, "network": "-239", "from": "0:…",
              "messages": [
                {"address": "EQBAjaOy…", "amount": "750000000", "payload": "<base64 BoC>", "role": "fragment"},
                {"address": "UQ…", "amount": "15000000", "payload": "<base64 BoC>", "role": "fee"}
              ]},
  "recipient_id": "…"
}
```

Message **roles**: `fragment` (KYC — Fragment's own message as-is; for USDT it targets the
client's USDT wallet carrying a transfer to Fragment), `fee` (KYC — service fee in TON or a
USDT transfer to the fee wallet; absent when no fee), `middle` (no-KYC — price+fee in one
TON transfer to the service wallet; the service then pays Fragment itself). A repeat POST
with the same `idempotency_key` returns the same order + payment request; if that order
expired unpaid, a fresh one is created.

**Signing (S2 guide step 4):** build the wallet external message with exactly
`payment.messages` in order, **send mode 3** on every message, `seqno` from `GET /v3/wallet`,
`valid_until = min(payment.valid_until, now + 120 s)`; include StateInit while the wallet is
not yet active (first payment deploys it). The signed external message BoC (base64, ≤64 KB)
is what gets submitted. One signed message can pay several orders (W5: up to 127 KYC orders;
v4r2: max 4 messages total).

---

## (c) Local-signing verification checklist (S2)

From fragment-api-lib's README ("What is checked before signing") and the v3 guide step 3.
Any failure → `FragmentAPIError` with `error_code = UNTRUSTED_PAYMENT`, nothing is sent.

1. **Order identity** — the returned order is the one the client asked for: product, amount,
   recipient, KYC-or-not, currency — checked against the client's own request, not the
   server's copy. Message structure must follow (a KYC order never contains a `middle` leg).
2. **Payer binding** — the payment is from the client's own wallet and contains exactly the
   legs that order needs: KYC = Fragment leg (+ fee leg); no-KYC = one payment to the
   service's wallet.
3. **Pinned Fragment addresses** — the `fragment` leg goes only to a Fragment address
   **pinned in the client library**, never an address the server names. Pinned in the SDK
   (v3 guide): `UQBAjaOyi2wGWlk-EDkSabqqnF-MrrwMadnwqrurKpkla4QB`,
   `UQCFJEP4WZ_mpdo0_kMEmsTgvrMHG7K_tWY16pQhKHwoOtFz`,
   `UQBeab7D38RIwypegbN7YZgQzwDbb8QfMMwY8ouJc3qPl4CJ`. For USDT, the Fragment address must be
   the transfer destination *inside the payload* while the message itself goes to the
   client's own USDT wallet.
4. **Own USDT wallet only** — a USDT transfer message goes only to the client's own USDT
   wallet address, which the library computes itself from the USDT master + wallet code (so
   no other token of the client's can be moved); unused gas returns to the client.
5. **Pinned service wallets** — `fee` and `middle` legs go only to service wallets built
   into the client release (or ones the user adds), never to a wallet the server names.
   fragment-api.net's pinned service wallet: `UQDXImli_ztqzCuDYTDLH0z6PU56BhYtTHHdAWS2SfuJtCAT`.
   `GET /v3/config` lists the server's wallets but "should not be your source of trust".
6. **Fee ceiling** — fee ≤ `max_fee_percent` of the purchase (SDK default **5%**), in the
   same currency.
7. **Per-order spend limits (mandatory)** — total cost ≤ `max_ton_per_order` (and
   `max_usdt_per_order` for USDT). Nothing is signed without limits set, because what
   Fragment's invoice actually buys cannot be verified client-side; the limit bounds the
   damage a compromised server can do with one order.
8. **Short expiry + seqno discipline** — the signed message expires within
   `external_ttl_seconds` (default 120, max 300); a payment may be re-signed only with the
   **same seqno**, so it can never be paid twice.

**Auth (ton_proof)** (S2 guide step 1): `GET /v3/auth/challenge` returns a one-time nonce
(valid 5 min, single use). The client signs a TON Connect `ton_proof`:
payload = `fragment-api/v3:<nonce>:<sha256 hex of the cookie string>` (empty tail without
cookies); domain = the API host (`api.fragment-api.net`) — a proof for another domain is
refused; timestamp within ±5 min. Message format:
`"ton-proof-item-v2/" ‖ workchain (int32 BE) ‖ address hash (32 B) ‖ domain length (uint32 LE) ‖ domain ‖ timestamp (uint64 LE) ‖ payload`,
signed as `Ed25519(privkey, sha256(0xffff ‖ "ton-connect" ‖ sha256(message)))`.
`POST /v3/auth` `{public_key, wallet_type, fragment_cookies (≤8 KB, KYC only), proof{timestamp, domain, payload, signature}}`
→ `auth_key` (64 chars). Key expires after 30 idle days, 365 days max; the server stores the
cookies encrypted under that key. Wallet types: **v4r2** (default) and **W5 (v5r1)**; seeds:
24-word TON mnemonic or 12-word BIP39 multi-currency (derivation path `m/44'/607'/0'`).

Server-side submit checks (S2 guide step 5): order belongs to this wallet
(`ORDER_WALLET_MISMATCH`), message addressed to the wallet and signed by its key, StateInit
matches the address, every message matches the request exactly (address, amount, payload,
mode 3 — nothing added/missing), `valid_until` not passed and not after the order deadline,
orders unpaid. Then the server broadcasts and waits for on-chain confirmation.

---

## (d) How delivery is confirmed

**Direct Fragment flow (S3):** after broadcasting the signed BOC, the client calls the
transaction's confirm method — default `confirmReq` with `{id: req_id, account: <JSON>, device: <JSON>, boc: <signed BOC>}`
(the link response may override via `confirm_method` / `confirm_params`) — then **polls the
flow's state method** (`updateStarsBuyState` / `updatePremiumState`) with
`{id: req_id, mode, lv: "false", dh: <time_ns>}` every 2 s for up to 60 s
(`CONFIRMATION_INTERVAL = 2.0`, `CONFIRMATION_TIMEOUT = 60.0`, max 30 attempts) until the
response has `mode == "done"` and `need_update == false` and the returned req_id matches.
Only then is the receipt `confirmed`. Client-side states: Prepared → Broadcast → Confirmed /
Unknown. Automatic payments journal the signed BOC durably before broadcast
(`~/.fragment-api`); recovery via `list_payments()` / `get_payment(operation_id)` /
`reconcile_payment(operation_id)` — never re-pay after an uncertain broadcast.

**v3 service (S2):** the server broadcasts and waits on-chain itself. Order statuses:
`created` → `processing` → `success` / `failed`. Submit outcomes: `TRANSFER_FAILED` (per-order
statuses in the answer), `TRANSFER_AMBIGUOUS` (orders stay `processing` — check later via
`GET /v3/orders/{id}`, never sign again), `TRANSFER_NOT_SENT` (+ `resign: true` when the
message expired unlanded — re-sign with the same seqno; otherwise resubmit the same BoC),
`TON_SERVICE_UNAVAILABLE`, `INVALID_SIGNED_MESSAGE` (with `reason`), `INSUFFICIENT_BALANCE`
(with `need_ton_nano` / `need_usdt_raw`), `ORDER_EXPIRED`. The service "never marks such an
order failed and never pays it again on a guess".

**fragment-api.space (S1):** Stars — poll `GET /api/v1/queue/{request_id}` until final
(`completed` / `failed` / `timeout`); a timeout/failed status alone does not prove whether
funds moved — inspect error details + wallet history, and never auto-repeat a POST whose
response was lost (SDK ≥2.1.7 exposes `exc.request_id` on polling errors for reconciliation).
Premium — the buy call returns the final result directly.

---

## (e) Commission / fee mechanics

**fragment-api.space (S1, `docs/no-kyc-vs-kyc.md`):**
- KYC mode: **0% forever**. No-KYC mode: **0.25%**.
- No-KYC commission is **accumulated per TON wallet** as `commission_balance_ton` and
  **collected when it reaches 1 TON** (the threshold is a collection threshold, not an
  extra fee): for TON purchases it is folded into the main no-KYC prepayment; for
  USDT-on-TON Stars purchases the base price stays in USDT and the accumulated commission
  is collected with one TON transaction. KYC purchases never accrue commission debt.
- If a collection transaction's relay status is uncertain, the API blocks further no-KYC
  purchases from that wallet rather than risk a duplicate transfer.
- Errors: `COMMISSION_DEBT_PAYMENT_REQUIRED` (threshold reached but wallet can't pay
  balance+gas), `COMMISSION_COLLECTION_PENDING` (previous collection uncertain — check
  explorer, contact support with request_id, don't buy blindly).
- Rate limit: **300 no-KYC payment invoices per wallet per hour**
  (`RATE_LIMIT_EXCEEDED`, honour `Retry-After`).

**fragment-api.net v3 (S2):** the fee is an explicit extra **message leg inside the payment
itself** (`role: "fee"`), so it is paid in the same signed transaction; percents are
published via `GET /v3/config` (`fee_percent`, `no_kyc_fee_percent`) — the guide does not
state the numeric values (see unknowns). Client-side cap defaults to 5%.

**fragment-api-py (S3) — caution, different thing:** this SDK charges *its own users* a
**1.5%** fee (`FEE_BASIS_POINTS = 150`) appended as an extra message to
`FEE_ADDRESS = UQAcsdD09x9dzj7Jc-MznN-SLUxPPMmwKQxsC2Ax_F03TBAH` on native-TON purchases
only (not USDT/EVM). That is the SDK author's monetisation, not a Fragment charge.
Also note S3's README security warning: release `fragment-api-py==14.4.2` on PyPI was an
unauthorised build that could transfer funds from a configured wallet — pin GitHub release
commits, never PyPI latest.

**Error handling patterns worth copying (S1 `docs/errors.md`):** envelope
`{success: false, error: {error_code, message}}`; queue status may add `data.error` /
`data.error_details`. Notable codes: `VALIDATION_ERROR`, `INVALID_FRAGMENT_COOKIES`,
`INVALID_SEED`, `WALLET_ADDRESS_MISMATCH`, `ACCOUNT_INDEX_NOT_FOUND`, `INSUFFICIENT_BALANCE`,
`USER_NOT_FOUND`, `FRAGMENT_ADDITIONAL_VERIFICATION_REQUIRED` (complete verification on
Fragment manually), `FRAGMENT_PRICE_CHANGED`, `API_BUSY` (a Premium *browser* purchase is
already active — wait `Retry-After`, submit manually, never loop),
`TEMPORARY_FRAGMENT_CONNECTION_ERROR`, `TEMPORARY_FRAGMENT_FORM_NOT_READY`,
`TON_TRANSACTION_CONFIRMATION_UNCERTAIN`. Standing rule in all three sources: **never
blind-retry a purchase; reconcile by request/order id first.**

---

## (f) Open unknowns — what public sources do NOT reveal

1. **Fragment payload internals.** The BoC payload in Fragment's transaction messages is
   opaque in every public client — how the invoice/req_id is encoded inside it, and whether
   a payload could be constructed without calling `getBuy*Link`, is not documented anywhere.
   Consequence: any service (ours included) must obtain payment messages from Fragment's
   link call per order; there is no offline invoice construction.
2. **Fragment invoice lifetime.** Clients default `validUntil` to now+300 s when absent and
   v3 clamps signing validity to 120 s, but Fragment's actual invoice expiry window is not
   stated by any source.
3. **Fragment rate limits / anti-automation behaviour** on `/api` per cookie, IP or wallet —
   not documented; S1's 300/hour figure is fragment-api.space's own limit, not Fragment's.
4. **fragment-api.net's live fee percents** — only exposed via `GET /v3/config` at runtime;
   the guide and PyPI page do not print them.
5. **fragment-api.space's backend implementation** — closed. Its errors hint that at least
   Premium purchases run through browser automation (`API_BUSY`: "A Premium browser purchase
   is already active"; `TEMPORARY_FRAGMENT_FORM_NOT_READY`), but the architecture is not
   public.
6. **KYC verification triggers** — when Fragment demands additional verification
   (`need_verify` / `FRAGMENT_ADDITIONAL_VERIFICATION_REQUIRED`) and what clears it is not
   specified beyond "complete verification on Fragment with the same account".
7. **`confirmReq` parameter variance** — S3 supports per-transaction `confirm_method` /
   `confirm_params` overrides, implying the confirm contract differs across flows/products;
   the variants are not enumerated publicly.
8. **Whether the v3 server's Fragment-side call sequence** mirrors S3's method chain exactly
   (the v3 guide abstracts it as "the API finds the recipient on Fragment, gets the
   invoice") — plausible but not stated.
9. **Fragment's official stance / ToS on automation** — none of the three sources addresses
   it; all are unofficial.
