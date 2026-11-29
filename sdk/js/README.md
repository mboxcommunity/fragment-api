# fragment-api-sdk (JavaScript / TypeScript)

JS/TS client for the [Fragment API](https://fragment.mboxcommunity.org)
— local-signing purchases of Telegram Stars/Premium, marketplace
items (usernames, +888 numbers, collectible gifts), Telegram Ads
credit, and NFT transfers. Mirrors the Python SDK's REST surface.

**Local signing:** your seed is used only on your machine — to derive
the public account object and to sign prepared payments *after* the
verification checklist (`src/verify.ts`, a port of the Python
checklist) passes. It is never transmitted.

## Install

```bash
npm install fragment-api-sdk   # not yet published to npm — for now,
                               # use from this repo: npm install ./sdk/js
```

Requires Node 18+. Build from source: `npm install && npm run build`.

## Usage

```ts
import { FragmentAPI } from "fragment-api-sdk";

const api = await FragmentAPI.create({
  cookies: { stel_ssid: "…", stel_dt: "…", stel_token: "…" },
  seed: "your 24 word mnemonic",
  maxTonPerOrder: 5_000_000_000n,   // mandatory spend limit (nanoton)
});

// Purchases
await api.buyStars("@durov", 100);
await api.buyPremium("@durov", 3);

// Marketplace
const found = await api.searchUsernames({ query: "shop", filter: "sale" });
const info = await api.usernameInfo("someusername");   // auction/sale state
await api.bidUsername("someusername", "120");          // bid 120 TON
await api.buyUsername("listedname");                   // fixed-price buy
await api.bidNumber("88801234567", "500");
await api.buyGift("plushpepe-1234");

// Telegram Ads credit (TON only)
await api.buyAdsCredit("@mychannel", "25");

// Owned assets + NFT transfers (signed by the owner wallet)
const owned = await api.ownedUsernames();
await api.transferUsername("myname", "UQ…recipient…");

// Wallet, orders, queue, prices
await api.walletBalance();
await api.walletTransactions(20);
await api.createQueue([{ product: "stars", username: "@durov", amount: 100 }]);
await api.pricesFeed();   // {available, snapshot_at, stale, ttl_s, stars_ton}
```

Every buy/bid/transfer method verifies the prepared payment locally
(structure, pinned addresses or principal coverage, fee ceiling,
spend limits, transfer payload decode + on-chain ownership) before
signing. A failed check throws `UntrustedPayment` and nothing is sent.

USDT note: like the Python SDK, USDT-denominated orders currently
stop at verification (`usdt_wallet` check) until the jetton payload
parser lands; TON orders are fully supported.
