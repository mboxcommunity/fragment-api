/**
 * Fragment API — JavaScript/TypeScript SDK with local signing.
 *
 * Mirrors the Python SDK (sdk/fragment_api_sdk.py): the seed is used
 * ONLY on this machine — to derive the TON account object (public
 * parts are sent to the API) and to sign prepared payments after the
 * verification checklist in ./verify.ts passes. It is never
 * transmitted. Signing uses @ton/ton wallet contracts directly (the
 * same approach as the Python SDK's ton_helper.mjs).
 *
 * Spend limits are MANDATORY: nothing is signed until the caller sets
 * per-order limits.
 *
 * Usage:
 *   const api = await FragmentAPI.create({
 *     cookies: {...}, seed: "24 words…", maxTonPerOrder: 5_000_000_000n});
 *   const order = await api.buyStars("@durov", 100);
 *
 * No API key is needed — sessions are keyless (your Fragment
 * cookies are the credential). API keys are retired: the server
 * rejects any request that presents one. Each session is issued a
 * webhookSecret at creation (api.webhookSecret) for verifying
 * webhook deliveries.
 */
import { createHmac, timingSafeEqual } from "node:crypto";
import { Address, Cell, WalletContractV4, WalletContractV5R1, beginCell, external, internal, storeMessage } from "@ton/ton";
import { mnemonicToPrivateKey } from "@ton/crypto";
import {
  MAX_SIGNED_TTL_S,
  PINNED_COLLECTIONS,
  PreparedPayment,
  verifyMarketplacePayment,
  verifyPayment,
  verifyTransfer,
} from "./verify";

export * from "./verify";

export const DEFAULT_BASE = "https://fragment-api.mboxcommunity.org";

/**
 * Verify a webhook delivery's X-Fragment-Signature header.
 *
 * body: the RAW request body exactly as received (string or Buffer).
 * signature: the X-Fragment-Signature header value ("sha256=<hex>").
 * secret: the session's webhookSecret (returned once at session
 * creation; the SDK stores it as api.webhookSecret). Returns true
 * only on an exact HMAC-SHA256 match.
 */
export function verifyWebhookSignature(
  body: string | Buffer,
  signature: string | null | undefined,
  secret: string,
): boolean {
  if (!signature || !secret) return false;
  const raw = typeof body === "string" ? Buffer.from(body, "utf8") : body;
  const expected =
    "sha256=" + createHmac("sha256", secret).update(raw).digest("hex");
  const a = Buffer.from(expected);
  const b = Buffer.from(String(signature).trim());
  return a.length === b.length && timingSafeEqual(a, b);
}

/**
 * Verify webhook deliveries AND reject replays.
 *
 * verifyWebhookSignature() alone proves a delivery is genuine — but
 * a captured genuine delivery could be re-POSTed later and would
 * verify again. This guard adds the two checks that stop that:
 *
 * - freshness: the payload's signed `ts` must be within maxAgeS of
 *   now (default 300s — the service's delivery retries finish within
 *   ~30 seconds, so 5 minutes covers every retry while keeping the
 *   replay window small);
 * - dedupe: the payload's signed `event_id` must not have been
 *   accepted before. Ids are kept for retentionS (default 24h).
 *
 * Usage:
 *   const guard = new WebhookReplayGuard();
 *   const event = guard.verify(rawBody,
 *     req.headers["x-fragment-signature"], WEBHOOK_SECRET);
 *   if (!event) reject(guard.lastReject);   // e.g. "DUPLICATE"
 *
 * `store` is any Map of event_id -> expiry (unix s). The default is
 * an in-memory Map — fine for a single process. In production pass
 * a persistent Map-like backed by a database or Redis so dedupe
 * survives restarts, and keep entries for at least 24 hours.
 *
 * Deliveries from before event ids existed (no event_id/ts in the
 * payload) are accepted once their signature verifies — dedupe is
 * impossible for them; confirm important ones with
 * GET /api/v1/orders/{id} instead.
 */
export class WebhookReplayGuard {
  maxAgeS: number;
  retentionS: number;
  lastReject: string | null = null;
  private seen: Map<string, number>;

  constructor(opts: {
    maxAgeS?: number;
    retentionS?: number;
    store?: Map<string, number>;
  } = {}) {
    this.maxAgeS = opts.maxAgeS ?? 300;
    this.retentionS = opts.retentionS ?? 24 * 3600;
    this.seen = opts.store ?? new Map();
  }

  verify(
    body: string | Buffer,
    signature: string | null | undefined,
    secret: string,
  ): any | null {
    this.lastReject = null;
    if (!verifyWebhookSignature(body, signature, secret)) {
      this.lastReject = "BAD_SIGNATURE";
      return null;
    }
    let event: any;
    try {
      event = JSON.parse(
        typeof body === "string" ? body : body.toString("utf8"),
      );
    } catch {
      this.lastReject = "MALFORMED";
      return null;
    }
    if (!event || typeof event !== "object") {
      this.lastReject = "MALFORMED";
      return null;
    }
    const eventId = event.event_id;
    const ts = event.ts;
    if (!eventId || typeof ts !== "number") {
      return event; // legacy delivery: signature-verified only
    }
    const now = Math.floor(Date.now() / 1000);
    if (ts > now + this.maxAgeS || now - ts > this.maxAgeS) {
      this.lastReject = "STALE";
      return null;
    }
    for (const [k, exp] of this.seen) {
      if (exp <= now) this.seen.delete(k);
    }
    if (this.seen.has(eventId)) {
      this.lastReject = "DUPLICATE";
      return null;
    }
    this.seen.set(eventId, now + this.retentionS);
    return event;
  }
}

// Explicit browser-like User-Agent: Cloudflare at our zone edge
// returns 1010/403 to default HTTP-client UAs.
export const SDK_UA =
  "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36";

// Our service fee wallet, pinned in the SDK (a server can never
// rename it): the operator's Fragment wallet.
export const PINNED_SERVICE_WALLETS = new Set([
  "UQC3YLJkrL4hWykTbLNfR0oGjDm95f2wBhmllW5GdItX7fTA",
]);

export class SDKError extends Error {
  constructor(public code: string, message = "") {
    super(`${code}: ${message}`);
  }
}

export interface FragmentAPIOptions {
  apiKey?: string;
  cookies: Record<string, string>;
  /** 24-word TON mnemonic. Never leaves this machine. */
  seed: string;
  walletType?: "v4r2" | "w5";
  base?: string;
  maxTonPerOrder?: bigint;
  maxUsdtPerOrder?: bigint;
  maxFeePercent?: number;
}

export interface AccountObject {
  address: string; // raw 0:…
  chain: string;
  walletStateInit: string;
  publicKey: string;
}

interface WalletCtx {
  wallet: WalletContractV4 | WalletContractV5R1;
  secretKey: Buffer;
  account: AccountObject;
  addressFriendly: string;
}

async function deriveWallet(seed: string, walletType: string): Promise<WalletCtx> {
  const words = seed.trim().split(/\s+/);
  const keyPair = await mnemonicToPrivateKey(words);
  if (walletType !== "w5" && walletType !== "v4r2") {
    throw new Error(`unsupported wallet_type "${walletType}" (expected "v4r2" or "w5")`);
  }
  const wallet = walletType === "w5"
    ? WalletContractV5R1.create({ workchain: 0, publicKey: keyPair.publicKey })
    : WalletContractV4.create({ workchain: 0, publicKey: keyPair.publicKey });
  const init = wallet.init;
  const stateInit = beginCell()
    .storeUint(0b00110, 5)
    .storeRef(init.code)
    .storeRef(init.data)
    .endCell();
  return {
    wallet,
    secretKey: keyPair.secretKey,
    addressFriendly: wallet.address.toString(),
    account: {
      address: wallet.address.toRawString(),
      chain: "-239",
      walletStateInit: stateInit.toBoc().toString("base64"),
      publicKey: keyPair.publicKey.toString("hex"),
    },
  };
}

async function tonapiGet(path: string): Promise<any> {
  const resp = await fetch("https://tonapi.io/v2" + path, {
    headers: { Accept: "application/json", "User-Agent": SDK_UA },
  });
  if (!resp.ok) throw new SDKError("TONAPI_ERROR", `status ${resp.status}`);
  return resp.json();
}

export class FragmentAPI {
  readonly account: AccountObject;
  private readonly opts: Required<Omit<FragmentAPIOptions, "apiKey" | "maxTonPerOrder" | "maxUsdtPerOrder">> & {
    apiKey?: string; maxTonPerOrder?: bigint; maxUsdtPerOrder?: bigint;
  };
  private readonly ctx: WalletCtx;
  private sessionToken: string | null = null;
  /** Session-scoped webhook secret, set at session creation. */
  webhookSecret: string | null = null;

  private constructor(opts: FragmentAPIOptions, ctx: WalletCtx) {
    this.ctx = ctx;
    this.account = ctx.account;
    this.opts = {
      cookies: opts.cookies,
      seed: opts.seed,
      walletType: opts.walletType ?? "v4r2",
      base: (opts.base ?? DEFAULT_BASE).replace(/\/$/, ""),
      maxFeePercent: opts.maxFeePercent ?? 1.0,
      apiKey: opts.apiKey,
      maxTonPerOrder: opts.maxTonPerOrder,
      maxUsdtPerOrder: opts.maxUsdtPerOrder,
    };
  }

  static async create(opts: FragmentAPIOptions): Promise<FragmentAPI> {
    if (opts.maxTonPerOrder === undefined
        && opts.maxUsdtPerOrder === undefined) {
      throw new SDKError(
        "LIMITS_REQUIRED", "set maxTonPerOrder / maxUsdtPerOrder");
    }
    if (!opts.cookies || !opts.seed) {
      throw new SDKError("VALIDATION_ERROR", "cookies and seed are required");
    }
    const ctx = await deriveWallet(opts.seed, opts.walletType ?? "v4r2");
    return new FragmentAPI(opts, ctx);
  }

  // ---------- HTTP ----------
  private async call(method: string, path: string, body?: unknown,
                     auth = false): Promise<any> {
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      "User-Agent": SDK_UA,
    };
    if (auth) {
      if (!this.sessionToken) await this.openSession();
      headers.Authorization = `Bearer ${this.sessionToken}`;
    }
    let resp: Response;
    try {
      resp = await fetch(this.opts.base + path, {
        method, headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch (e) {
      throw new SDKError("NETWORK_ERROR", String(e).slice(0, 200));
    }
    const payload: any = await resp.json().catch(() => null);
    if (!resp.ok || !payload) {
      const err = (payload && payload.error) || {};
      throw new SDKError(err.error_code || "HTTP_ERROR",
                         err.message || `status ${resp.status}`);
    }
    return payload;
  }

  private async openSession(): Promise<void> {
    // Keyless only — API keys are retired; the server rejects a
    // request that presents one (API_KEYS_RETIRED), so the SDK never
    // sends the legacy apiKey option any more.
    const body: Record<string, unknown> = {
      cookies: this.opts.cookies, account: this.account,
    };
    const out = await this.call("POST", "/api/v1/session", body);
    if (!out.success) {
      const err = out.error || {};
      throw new SDKError(err.error_code || "AUTH_FAILED", err.message || "");
    }
    this.sessionToken = out.session_token;
    // Session-scoped webhook secret (issued once, at creation):
    // webhooks for this session's orders are signed with it. Verify
    // deliveries with verifyWebhookSignature(body, signature,
    // api.webhookSecret).
    this.webhookSecret = out.webhook_secret ?? null;
  }

  private static unwrap(out: any, key: string): any {
    if (!out.success) {
      const err = out.error || {};
      throw new SDKError(err.error_code || "REQUEST_FAILED",
                         err.message || "");
    }
    return out[key];
  }

  // ---------- purchases ----------
  async buyStars(username: string, amount: number,
                 opts: BuyOptions = {}): Promise<any> {
    return this.buy("stars", username, { ...opts, amount });
  }

  async buyPremium(username: string, months: number,
                   opts: BuyOptions = {}): Promise<any> {
    return this.buy("premium", username, { ...opts, months });
  }

  private async buy(product: "stars" | "premium", username: string,
                    opts: BuyOptions & { amount?: number; months?: number }) {
    const path = product === "premium"
      ? "/api/v1/premium/buy" : "/api/v1/stars/buy";
    const currency = opts.currency ?? "TON";
    const out = await this.call("POST", path, {
      username, currency, amount: opts.amount ?? null,
      months: opts.months ?? null,
      idempotency_key: opts.idempotencyKey ?? null,
      max_cost: opts.maxCost ?? null,
      callback_url: opts.callbackUrl ?? null,
    }, true);
    const order = FragmentAPI.unwrap(out, "order");
    const payment = out.payment as PreparedPayment;
    // THE trust boundary: verify before signing.
    verifyPayment({ product, currency }, payment, {
      ownWalletAddress: this.account.address,
      pinnedServiceWallets: PINNED_SERVICE_WALLETS,
      maxFeePercent: this.opts.maxFeePercent,
      maxTonPerOrder: this.opts.maxTonPerOrder,
      maxUsdtPerOrder: this.opts.maxUsdtPerOrder,
    });
    return this.signPrepared(order, payment);
  }

  // ---------- prices ----------
  async prices(): Promise<any> {
    return this.call("GET", "/api/v1/prices");
  }

  /** Polling snapshot; throws PRICES_UNAVAILABLE when the house
   *  session is absent/expired — prices are never invented. */
  async pricesFeed(): Promise<any> {
    return this.call("GET", "/api/v1/prices/feed");
  }

  // ---------- orders / wallet / queue ----------
  async getOrder(orderId: string): Promise<any> {
    const out = await this.call("GET", `/api/v1/orders/${orderId}`, undefined, true);
    return out.order;
  }

  async walletBalance(): Promise<any> {
    const out = await this.call("GET", "/api/v1/wallet/balance", undefined, true);
    return out.wallet;
  }

  async walletTransactions(limit = 20): Promise<any> {
    const out = await this.call(
      "GET", `/api/v1/wallet/transactions?limit=${limit}`, undefined, true);
    return out.wallet;
  }

  /** Queue buy intents; the server prepares up to 5 items of a job
   *  in parallel. Signing stays per-order (see signPrepared). */
  async createQueue(items: Array<Record<string, unknown>>,
                    callbackUrl?: string): Promise<any> {
    const out = await this.call("POST", "/api/v1/queue",
      { items, callback_url: callbackUrl ?? null }, true);
    return FragmentAPI.unwrap(out, "queue");
  }

  async getQueue(jobId: string): Promise<any> {
    const out = await this.call("GET", `/api/v1/queue/${jobId}`, undefined, true);
    return out.queue;
  }

  // ---------- marketplace ----------
  async searchUsernames(q: SearchOptions = {}): Promise<any> {
    return this.search("usernames", q);
  }
  async searchNumbers(q: SearchOptions = {}): Promise<any> {
    return this.search("numbers", q);
  }
  async searchGifts(q: SearchOptions & { collection?: string; view?: string } = {}): Promise<any> {
    return this.search("gifts", q);
  }

  private async search(plural: string,
                       q: SearchOptions & { collection?: string; view?: string }) {
    const params = new URLSearchParams();
    params.set("query", q.query ?? "");
    const fields: Record<string, string | undefined> = {
      sort: q.sort, filter: q.filter, offset_id: q.offset_id,
      collection: q.collection, view: q.view,
    };
    for (const [k, v] of Object.entries(fields)) {
      if (v) params.set(k, v);
    }
    const out = await this.call(
      "GET", `/api/v1/${plural}/search?${params}`, undefined, true);
    return { items: out.items, next_offset_id: out.next_offset_id };
  }

  async usernameInfo(slug: string): Promise<any> {
    return this.itemInfo("usernames", slug);
  }
  async numberInfo(number: string): Promise<any> {
    return this.itemInfo("numbers", number);
  }
  async giftInfo(slug: string): Promise<any> {
    return this.itemInfo("gifts", slug);
  }

  private async itemInfo(plural: string, slug: string): Promise<any> {
    const out = await this.call(
      "GET", `/api/v1/${plural}/${slug}`, undefined, true);
    return out.item;
  }

  /** Bid `bid` TON on a username auction (verified + signed). */
  async bidUsername(slug: string, bid: string | number, opts: BuyOptions = {}) {
    return this.marketplace("usernames", slug, "bid", { ...opts, bid });
  }
  async bidNumber(number: string, bid: string | number, opts: BuyOptions = {}) {
    return this.marketplace("numbers", number, "bid", { ...opts, bid });
  }
  async bidGift(slug: string, bid: string | number, opts: BuyOptions = {}) {
    return this.marketplace("gifts", slug, "bid", { ...opts, bid });
  }
  /** Buy a listed username at its sale price (instant buy). */
  async buyUsername(slug: string, opts: BuyOptions = {}) {
    return this.marketplace("usernames", slug, "buy", opts);
  }
  async buyNumber(number: string, opts: BuyOptions = {}) {
    return this.marketplace("numbers", number, "buy", opts);
  }
  async buyGift(slug: string, opts: BuyOptions = {}) {
    return this.marketplace("gifts", slug, "buy", opts);
  }

  private async marketplace(plural: string, slug: string,
                            action: "bid" | "buy",
                            opts: BuyOptions & { bid?: string | number }) {
    const body: Record<string, unknown> = {
      idempotency_key: opts.idempotencyKey ?? null,
      max_cost: opts.maxCost ?? null,
      callback_url: opts.callbackUrl ?? null,
    };
    if (action === "bid") body.bid = String(opts.bid);
    const out = await this.call(
      "POST", `/api/v1/${plural}/${slug}/${action}`, body, true);
    const order = FragmentAPI.unwrap(out, "order");
    const payment = out.payment as PreparedPayment;
    const detail = order.detail || {};
    verifyMarketplacePayment(detail, payment, {
      ownWalletAddress: this.account.address,
      expectedPrincipalNano: BigInt(detail.principal_nano),
      pinnedServiceWallets: PINNED_SERVICE_WALLETS,
      maxFeePercent: this.opts.maxFeePercent,
      maxTonPerOrder: this.opts.maxTonPerOrder,
    });
    return this.signPrepared(order, payment);
  }

  // ---------- ads credit ----------
  /** Recharge a Telegram Ads account with `amount` TON of credit via
   *  Fragment (TON only). `account` is the Ads account identifier
   *  exactly as Fragment's ads UI shows it. */
  async buyAdsCredit(account: string, amount: string | number,
                     opts: BuyOptions = {}): Promise<any> {
    const out = await this.call("POST", "/api/v1/ads/recharge", {
      account, amount: String(amount),
      idempotency_key: opts.idempotencyKey ?? null,
      max_cost: opts.maxCost ?? null,
      callback_url: opts.callbackUrl ?? null,
    }, true);
    const order = FragmentAPI.unwrap(out, "order");
    const payment = out.payment as PreparedPayment;
    const detail = order.detail || {};
    verifyMarketplacePayment(detail, payment, {
      ownWalletAddress: this.account.address,
      expectedPrincipalNano: BigInt(detail.principal_nano),
      pinnedServiceWallets: PINNED_SERVICE_WALLETS,
      maxFeePercent: this.opts.maxFeePercent,
      maxTonPerOrder: this.opts.maxTonPerOrder,
    });
    return this.signPrepared(order, payment);
  }

  // ---------- owned assets + NFT transfers ----------
  async ownedUsernames(): Promise<any> {
    const out = await this.call("GET", "/api/v1/usernames/owned", undefined, true);
    return out.owned;
  }
  async ownedNumbers(): Promise<any> {
    const out = await this.call("GET", "/api/v1/numbers/owned", undefined, true);
    return out.owned;
  }

  async transferUsername(slug: string, toAddress: string): Promise<any> {
    return this.transfer("usernames", slug, toAddress);
  }
  async transferNumber(number: string, toAddress: string): Promise<any> {
    return this.transfer("numbers", number, toAddress);
  }
  async transferGift(slug: string, toAddress: string,
                     nftAddress?: string): Promise<any> {
    return this.transfer("gifts", slug, toAddress, nftAddress);
  }

  private async transfer(plural: string, slug: string, toAddress: string,
                         nftAddress?: string): Promise<any> {
    const body: Record<string, unknown> = { to_address: toAddress };
    if (nftAddress) body.nft_address = nftAddress;
    const out = await this.call(
      "POST", `/api/v1/${plural}/${slug}/transfer`, body, true);
    const order = FragmentAPI.unwrap(out, "order");
    const payment = out.payment as PreparedPayment;
    const detail = order.detail || {};
    // Independent on-chain read (tonapi, SDK-side): the item must be
    // in OUR wallet, in the pinned collection for its kind.
    const { owner, collection } = await this.tonapiNftOwner(
      detail.nft_address, detail.kind);
    verifyTransfer(detail, payment, {
      ownWalletAddress: this.account.address,
      nftOwnerAddress: owner,
      nftCollectionAddress: collection,
      maxTonPerOrder: this.opts.maxTonPerOrder,
    });
    return this.signPrepared(order, payment);
  }

  private async tonapiNftOwner(nftAddressRaw: string, kind?: string) {
    const own = this.account.address;
    let path = `/accounts/${own}/nfts?limit=100`;
    const pinned = PINNED_COLLECTIONS[kind || ""];
    if (pinned) path += `&collection=${pinned}`;
    const data = await tonapiGet(path);
    for (const it of data.nft_items || []) {
      if ((it.address || "").toLowerCase()
          === (nftAddressRaw || "").toLowerCase()) {
        return { owner: own, collection: it.collection?.address as string };
      }
    }
    throw new SDKError(
      "NFT_NOT_FOUND_ONCHAIN", `${nftAddressRaw} not in the wallet's NFTs`);
  }

  // ---------- signing ----------
  /** Sign an ALREADY VERIFIED prepared payment and submit it. The
   *  buy methods run the matching checklist first; this stays public
   *  so queue-prepared orders can be signed + submitted one by one. */
  async signPrepared(order: { id: string },
                     payment: PreparedPayment): Promise<any> {
    const seqnoData = await tonapiGet(
      `/blockchain/accounts/${this.ctx.addressFriendly}`);
    const seqno = Number(seqnoData.seqno || 0);
    const validUntil = Math.min(
      Number(payment.valid_until),
      Math.floor(Date.now() / 1000) + MAX_SIGNED_TTL_S);
    const messages = payment.messages.map((m) => internal({
      to: Address.parse(m.address),
      value: BigInt(m.amount),
      body: m.payload ? Cell.fromBase64(m.payload) : undefined,
      // @ton/core accepts a stateInit Cell at runtime (the Python
      // helper passes it the same way); its .d.ts types it narrower.
      init: m.stateInit ? (Cell.fromBase64(m.stateInit) as any) : undefined,
    }));
    // V4/V5R1 createTransfer signatures differ in the .d.ts union;
    // the runtime call is identical for both (as in ton_helper.mjs).
    const body = (this.ctx.wallet as any).createTransfer({
      seqno,
      secretKey: this.ctx.secretKey,
      messages,
      sendMode: 3,
      timeout: validUntil,
    });
    // createTransfer returns the signed BODY cell only; wrap it in an
    // external message before broadcast (without the wrap, tonapi
    // rejects the BoC: 406 "cannot apply external message").
    const msg = external({ to: this.ctx.wallet.address, body });
    const boc = beginCell().store(storeMessage(msg)).endCell()
      .toBoc().toString("base64");
    const out = await this.call(
      "POST", `/api/v1/orders/${order.id}/submit`, { boc }, true);
    return FragmentAPI.unwrap(out, "order");
  }
}

export interface BuyOptions {
  currency?: string;
  idempotencyKey?: string;
  maxCost?: string;
  callbackUrl?: string;
}

export interface SearchOptions {
  query?: string;
  sort?: string;
  filter?: string;
  offset_id?: string;
}
