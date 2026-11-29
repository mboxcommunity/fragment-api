# Fragment Marketplace (Auctions / Numbers / Gifts / Ads) — Protocol Research

Researched 2026-11-29 for Phases 2–3 of our local-signing Fragment API.
Method: same as `research-purchase-flow.md` — public open-source clients
plus live reads of fragment.com's public pages and tonapi (no account,
no cookies of any customer; anonymous session cookies set by Fragment
itself on page load).

Sources:
- **S3** fragment-api-py (S1qwy) — current release. `FragmentAPI/client.py`,
  `FragmentAPI/types/constants.py`, `FragmentAPI/utils/html.py`,
  `examples/marketplace_bids_and_auctions.py`, `examples/anonymous_numbers.py`,
  `examples/nft_transfers_and_withdrawals.py`.
- **L1** Live fragment.com pages fetched 2026-11-29: `/username/durov`
  (taken), `/username/siluman` (sold), `/number/88804541036` (on auction,
  minimum bid 3,699 TON, countdown datetime present), `/gift/plushpepe-1821`
  (sold), `/gifts` listing, homepage `searchAuctions` responses.
- **L2** tonapi.io live reads: NFT collection metadata + account NFT lists.

---

## (a) Item model

Fragment trades three NFT item types (S3 constants):

| type | kind    | item page                | search page        |
|------|---------|--------------------------|--------------------|
| 1    | username| `/username/<slug>`       | `/` (base)         |
| 3    | number  | `/number/<digits>`       | `/numbers`         |
| 5    | gift    | `/gift/<slug>`           | `/gifts`           |

Number slugs are digits only (`+`, spaces, dashes stripped). Username
slugs have no leading `@`. Gift slugs look like `plushpepe-1821`
(collection name + serial).

## (b) Read surfaces (confirmed live)

### Search — `searchAuctions`
`POST /api?hash=<page hash>` on the kind's search page, params:
`{type: "usernames"|"numbers"|"gifts", query, sort?, filter?, offset_id?}`
- sort ∈ {price, price_desc, price_asc, listed, ending}
- filter ∈ {"", auction, sale, sold}
- gifts additionally: `collection`, `view`, `offset` (numeric), and trait
  filters `attr[Model]` / `attr[Backdrop]` / `attr[Symbol]` as JSON arrays.
- Response: `{ok: true, html: "…", next_offset_id?}` — results are HTML,
  not JSON. Username/number rows are `<tr class="tm-row-selectable">`
  with an `/username/…` or `/number/…` link, a `.tm-value` name, a status
  label (e.g. "Resale") and an `.icon-ton` price. Gift results are
  `<a class="tm-grid-item">` cards with `.item-name`, `.item-num`,
  `.tm-grid-item-status` and `.tm-grid-item-value.icon-ton`.
- Verified anonymously from this VM (L1): 467 username rows and 169
  number rows returned with only the anonymous cookies Fragment sets
  itself. A customer session behaves the same.

### Item detail — the item page itself
`GET /username/<slug>` (etc.) returns full HTML embedding
`ajInit({... "state": {...}})` with `state.type`, `state.username`,
`state.itemTitle`, `state.tonRate`, plus:
- status: `.tm-section-header-status` text — e.g. "Taken", "Sold",
  "On auction", "For sale" (class `tm-status-*` alongside).
- pricing: `.tm-section-bid-info` table whose `<th>` labels pair with
  `.icon-ton` values — labels seen in S3's parser and live pages:
  "Highest Bid", "Current Bid", "Bid Step", "Minimum Bid", "Min Bid",
  "Sell Price", "Sale Price", "Buy Now", "Buy Now Price", and for sold
  items "Sale Price" + "Owner" (owner = gram.org/address link) with a
  "Purchased on <time datetime>" note.
- auction end: `<time class="tm-countdown-timer" datetime="…">`
  (also inside `.tm-section-countdown`).
- histories: "Bid History" / "Ownership History" / "Latest Offers"
  sections (price, date, wallet) with `data-next-offset` cursors;
  more pages via `getOrdersHistory` / `getOwnersHistory` /
  `getOffersHistory` `{type, username, offset_id}` on the item page.

## (c) Write surfaces (from S3 source; all return TON Connect txs)

All of these are called on the item page with the standard extra params
`{account: <JSON>, device: <JSON>, transaction: 1}` and return the same
transaction object shape as purchase links (`{from, validUntil, network,
messages[], confirm_method?, confirm_params?}`).

- **Place bid** — `getBidLink {type, username: slug, bid: <whole TON int>}`.
  One call, no separate init. The bid amount travels as the payment
  principal (S3 validates the prepared tx against `bid × 1e9` nanoton).
  **Fixed-price buy is the same call**: bidding exactly the listed
  sale/buy-now price buys instantly (S3 README: "instant buy if bid =
  buy-now price"). There is no separate buy method.
- **Make an offer** (for taken/sold items) — `initOfferRequest
  {type, username}` → `{req_id}`, then `getOfferLink {id, amount}`.
  (Noted for completeness; not in our Phase 2 scope.)
- **Seller side** — `canSellItem`, `getStartAuctionLink`, `getCancelAuctionLink`.
  (Out of scope: we are a buying API.)
- **Confirmation**: same pattern as purchases — the tx may carry
  `confirm_method`/`confirm_params` (default `confirmReq {id}`); S3
  confirms account transactions with `state_method = None` (no polling
  state method for marketplace actions — confirmation is the confirmReq
  response + on-chain state).

### Ads credit — confirmed flow (S3 purchases `_FLOWS["ads_recharge"]`)
Page `https://fragment.com/ads/pay`:
1. `updateAdsState {mode: "new", lv: "false", dh}`.
2. `initAdsRechargeRequest {account: <ads account id>, amount: <whole TON int>}`
   → `{req_id, amount}`. No recipient search, **TON only** (no
   payment_method param; S3 raises for non-TON).
3. `getAdsRechargeLink {account, device, transaction: 1, id: req_id,
   show_sender}` → TON Connect tx.
Confirmation: `confirmReq` + poll `updateAdsState` (same as purchases).
The `account` value is the Telegram Ads account identifier exactly as
Fragment's ads UI uses it; Fragment resolves it server-side.

### Gifts purchase
There is **no separate gift-purchase flow**: collectible gifts are
marketplace items (type 5). Buying a gift = `getBidLink` with type 5 at
the sale price (or a bid in its auction). The gift NFT lands in the
buyer's wallet; giving it on is a transfer (below).

### Transfers — two different things, do not confuse them
1. **Send to a Telegram user (Fragment-mediated, gifts)** —
   `searchNftTransferRecipient {query}` (base page) resolves a Telegram
   recipient; `initNftTransferRequest {slug, recipient}` on
   `/gift/<slug>/transfer` → `{req_id}`; `getNftTransferLink
   {id, show_sender}` (base page) → gas-only tx. The recipient is a
   Telegram account, **not** a wallet address, and Fragment mediates
   delivery. Implemented by S3 for gifts only.
2. **Transfer to a wallet address (on-chain)** — Fragment exposes **no
   /api method** for this. Username/number/gift NFTs are Telemint items
   implementing the standard TON NFT interface (Telegram's telemint
   contracts: NftItem with the standard transfer op `0x5fcc3d14`), so a
   wallet-to-wallet transfer is a plain NFT transfer message: to the
   item address, value ≈ gas + forward amount, body = transfer cell
   (op, query_id, new_owner, response_destination, custom_payload flag,
   forward_amount, forward_payload flag). Anyone's wallet can build it;
   our service prepares it and the owner's SDK verifies + signs it —
   the same local-signing split as purchases, with its own checklist
   (see `engine/verify.py: verify_transfer`).

## (d) Owned assets

Fragment account pages exist (`/my/usernames`, `/my/numbers`,
`/my/gifts`, `/my/assets`, `/my/bids` — HTML, account session; S3 parses
them). We do **not** scrape them: the same data is on-chain and
address-bound, which fits our session model (a session's wallet is
known; its Fragment account's HTML is not needed).

tonapi (L2, verified live):
- `GET /v2/accounts/{addr}/nfts?collection={collection}&limit=&offset=`
  → `{nft_items: [{address (raw), index, owner, collection, metadata:
  {name: "@hzq88", …}, dns: "hzq88.t.me", …}]}`.
- Collections (verified by name/description on tonapi 2026-11-29):
  - Telegram Usernames: `EQCA14o1-VWhS2efqoh_9M1b_A9DtKTuoqfmkn83AbJzwnPi`
    (raw `0:80d78a35f955a14b679faa887ff4cd5bfc0f43b4a4eea2a7e6927f3701b273c2`)
  - Anonymous Numbers: `EQAOQdwdw8kGftJCSFgOErM1mBjYPe4DBPq8-AhF6vr9si5N`
    (raw `0:0e41dc1dc3c9067ed24248580e12b3359818d83dee0304fabcf80845eafafdb2`)
- Username item metadata name is `"@<username>"`; number items are
  named by their digits. Responses label `source` as on-chain via
  tonapi, like the wallet endpoints.

Gift collections are per-collection (dozens), so owned gifts are not
listed via a pinned collection; that stays a Fragment-website view.

## (e) What Fragment does NOT expose (honest gaps)

- No JSON catalogue API — search results and item state are HTML; any
  client (ours included) parses markup that Fragment can change.
- No wallet-address NFT transfer method (see (c) Transfers #2).
- No official/public API at all — everything here is the webclient's
  internal API, same standing as the purchase flow.
- Ads: no USDT path, no account discovery method we could confirm —
  the caller must supply the ads account id Fragment shows them.
- Auction mechanics (bid step %, anti-sniping extensions, the exact
  principal validation Fragment applies to a bid tx) are server-side;
  the prepared transaction is authoritative, as with purchases.
