/**
 * Prepared-payment verification — the local-signing safety checklist.
 *
 * TypeScript port of engine/verify.py (shared with the Python SDK).
 * The SDK runs these checks BEFORE signing, on the customer's own
 * machine. Any failure throws UntrustedPayment and nothing is signed.
 */
import { Address, Cell } from "@ton/core";

// Fragment's own receiving addresses, pinned in code (never trusted
// from a server response).
export const PINNED_FRAGMENT_ADDRESSES = new Set([
  "UQBAjaOyi2wGWlk-EDkSabqqnF-MrrwMadnwqrurKpkla4QB",
  "UQCFJEP4WZ_mpdo0_kMEmsTgvrMHG7K_tWY16pQhKHwoOtFz",
  "UQBeab7D38RIwypegbN7YZgQzwDbb8QfMMwY8ouJc3qPl4CJ",
]);

// Telegram collectible collections on TON (verified via tonapi
// 2026-11-29). Gift collections are per-design, so no pinned gift
// collection exists — gift transfers pin ownership + payload instead.
export const PINNED_COLLECTIONS: Record<string, string> = {
  username: "EQCA14o1-VWhS2efqoh_9M1b_A9DtKTuoqfmkn83AbJzwnPi",
  number: "EQAOQdwdw8kGftJCSFgOErM1mBjYPe4DBPq8-AhF6vr9si5N",
};

export const DEFAULT_MAX_FEE_PERCENT = 0.01; // our service fee
export const HARD_MAX_FEE_PERCENT = 5.0;     // absolute cap
export const MAX_SIGNED_TTL_S = 120;         // signed message lifetime

export const NFT_TRANSFER_OP = 0x5fcc3d14;

export class UntrustedPayment extends Error {
  code = "UNTRUSTED_PAYMENT";
  constructor(public check: string, detail = "") {
    super(`UNTRUSTED_PAYMENT [${check}] ${detail}`);
  }
}

export interface PreparedMessage {
  address: string;
  amount: string;
  payload?: string;
  stateInit?: string;
  role?: string;
}

export interface PreparedPayment {
  valid_until: number;
  network?: string;
  from?: string;
  messages: PreparedMessage[];
}

export interface VerifySummary {
  fragment_amount: bigint;
  fee_amount: bigint;
  total_amount: bigint;
  currency: string;
  principal_amount?: bigint;
}

function raw(addr: string): string {
  try {
    return Address.parse(addr).toRawString().toLowerCase();
  } catch {
    throw new UntrustedPayment("address", `unparseable: ${addr}`);
  }
}

function checkNetworkPayer(payment: PreparedPayment, ownWallet: string) {
  if (payment.network !== undefined && payment.network !== "-239") {
    throw new UntrustedPayment("network", String(payment.network));
  }
  if (payment.from && payment.from !== ownWallet) {
    throw new UntrustedPayment("payer", "payment.from is not the own wallet");
  }
}

function feeCheck(
  fee: PreparedMessage | undefined,
  base: bigint,
  pinnedServiceWallets: Set<string>,
  maxFeePercent: number,
): bigint {
  if (!fee) return 0n;
  if (!pinnedServiceWallets.has(fee.address)) {
    throw new UntrustedPayment("fee_address", fee.address);
  }
  const feeAmount = BigInt(fee.amount || "0");
  if (base > 0n && Number(feeAmount) * 100 / Number(base) > maxFeePercent) {
    throw new UntrustedPayment(
      "fee_ceiling", `fee ${feeAmount} > ${maxFeePercent}% of ${base}`);
  }
  return feeAmount;
}

/** Checklist for Stars/Premium purchases (same as the Python SDK). */
export function verifyPayment(
  order: { product?: string; currency?: string },
  payment: PreparedPayment,
  opts: {
    ownWalletAddress: string;
    ownUsdtWallet?: string;
    pinnedServiceWallets: Set<string>;
    maxFeePercent?: number;
    maxTonPerOrder?: bigint;
    maxUsdtPerOrder?: bigint;
  },
): VerifySummary {
  const maxFeePercent = opts.maxFeePercent ?? DEFAULT_MAX_FEE_PERCENT;
  const msgs = payment.messages || [];
  checkNetworkPayer(payment, opts.ownWalletAddress);

  const roles = msgs.map((m) => m.role);
  if (roles.includes("middle")) {
    throw new UntrustedPayment("structure", "middle leg in a KYC order");
  }
  if (roles.filter((r) => r === "fragment").length !== 1) {
    throw new UntrustedPayment("structure", `roles=${roles}`);
  }
  if (roles.some((r) => r !== "fragment" && r !== "fee")) {
    throw new UntrustedPayment("structure", `unknown role in ${roles}`);
  }
  const frag = msgs[roles.indexOf("fragment")];
  const fee = roles.includes("fee") ? msgs[roles.indexOf("fee")] : undefined;

  const currency = (order.currency || "TON").toUpperCase();
  if (currency === "TON") {
    if (!PINNED_FRAGMENT_ADDRESSES.has(frag.address)) {
      throw new UntrustedPayment("fragment_address", frag.address);
    }
  } else {
    if (!opts.ownUsdtWallet) {
      throw new UntrustedPayment("usdt_wallet", "own USDT wallet unknown");
    }
    if (frag.address !== opts.ownUsdtWallet) {
      throw new UntrustedPayment("usdt_wallet", frag.address);
    }
  }
  const fragAmount = BigInt(frag.amount || "0");
  const feeAmount = feeCheck(fee, fragAmount, opts.pinnedServiceWallets,
                             maxFeePercent);
  const total = fragAmount + feeAmount;
  if (currency === "TON") {
    if (opts.maxTonPerOrder === undefined) {
      throw new UntrustedPayment("limits", "maxTonPerOrder not set");
    }
    if (total > opts.maxTonPerOrder) {
      throw new UntrustedPayment("limits", `total ${total} over TON limit`);
    }
  } else {
    if (opts.maxUsdtPerOrder === undefined) {
      throw new UntrustedPayment("limits", "maxUsdtPerOrder not set");
    }
    if (total > opts.maxUsdtPerOrder) {
      throw new UntrustedPayment("limits", `total ${total} over USDT limit`);
    }
  }
  return { fragment_amount: fragAmount, fee_amount: feeAmount,
           total_amount: total, currency };
}

/**
 * Checklist for marketplace payments (bids, fixed-price buys, ads
 * credit). Fragment sends these to the item's auction/NFT contract —
 * not a pinned purchase address — so the checklist pins the ECONOMICS:
 * fragment legs must cover the principal the client itself asked for,
 * the fee leg obeys the pinned wallet + ceiling, and the grand total
 * obeys the mandatory spend limit.
 */
export function verifyMarketplacePayment(
  order: Record<string, unknown>,
  payment: PreparedPayment,
  opts: {
    ownWalletAddress: string;
    expectedPrincipalNano: bigint;
    pinnedServiceWallets: Set<string>;
    maxFeePercent?: number;
    maxTonPerOrder?: bigint;
  },
): VerifySummary {
  const maxFeePercent = opts.maxFeePercent ?? DEFAULT_MAX_FEE_PERCENT;
  const msgs = payment.messages || [];
  checkNetworkPayer(payment, opts.ownWalletAddress);

  const roles = msgs.map((m) => m.role);
  if (roles.includes("middle")) {
    throw new UntrustedPayment("structure", "middle leg in a KYC order");
  }
  if (roles.some((r) => r !== "fragment" && r !== "fee")) {
    throw new UntrustedPayment("structure", `unknown role in ${roles}`);
  }
  if (roles.filter((r) => r === "fragment").length < 1) {
    throw new UntrustedPayment("structure", "no fragment leg");
  }
  if (roles.filter((r) => r === "fee").length > 1) {
    throw new UntrustedPayment("structure", "multiple fee legs");
  }
  const principal = opts.expectedPrincipalNano;
  const fragTotal = msgs.filter((m) => m.role === "fragment")
    .reduce((s, m) => s + BigInt(m.amount || "0"), 0n);
  const fee = msgs.find((m) => m.role === "fee");
  if (fragTotal < principal) {
    throw new UntrustedPayment(
      "principal", `attached ${fragTotal} < principal ${principal}`);
  }
  const feeAmount = feeCheck(fee, principal, opts.pinnedServiceWallets,
                             maxFeePercent);
  const total = fragTotal + feeAmount;
  if (opts.maxTonPerOrder === undefined) {
    throw new UntrustedPayment("limits", "maxTonPerOrder not set");
  }
  if (total > opts.maxTonPerOrder) {
    throw new UntrustedPayment("limits", `total ${total} over TON limit`);
  }
  return { fragment_amount: fragTotal, fee_amount: feeAmount,
           total_amount: total, currency: "TON",
           principal_amount: principal };
}

/**
 * Checklist for a prepared NFT transfer. nftOwnerAddress /
 * nftCollectionAddress come from the SDK's OWN tonapi read of the
 * item (never from the API server).
 */
export function verifyTransfer(
  order: {
    kind?: string;
    nft_address?: string;
    to_address?: string;
    amount_nano?: number;
  },
  payment: PreparedPayment,
  opts: {
    ownWalletAddress: string;
    nftOwnerAddress?: string;
    nftCollectionAddress?: string;
    maxTonPerOrder?: bigint;
  },
): { total_amount: bigint; currency: string } {
  const msgs = payment.messages || [];
  checkNetworkPayer(payment, opts.ownWalletAddress);
  if (msgs.length !== 1 || msgs[0].role !== "transfer") {
    throw new UntrustedPayment(
      "structure", `roles=${msgs.map((m) => m.role)}`);
  }
  const msg = msgs[0];
  if (raw(msg.address) !== raw(order.nft_address || "")) {
    throw new UntrustedPayment("nft_address", msg.address);
  }
  const amount = BigInt(msg.amount || "0");
  if (amount !== BigInt(order.amount_nano || 0)) {
    throw new UntrustedPayment(
      "amount", `${amount} != ${order.amount_nano}`);
  }
  if (opts.maxTonPerOrder === undefined) {
    throw new UntrustedPayment("limits", "maxTonPerOrder not set");
  }
  if (amount > opts.maxTonPerOrder) {
    throw new UntrustedPayment("limits", `total ${amount} over TON limit`);
  }
  if (!msg.payload) {
    throw new UntrustedPayment("payload", "transfer payload missing");
  }
  let op: number, newOwner: Address | null, forwardAmount: bigint;
  try {
    const s = Cell.fromBase64(msg.payload).beginParse();
    op = s.loadUint(32);
    s.loadUint(64); // query_id
    newOwner = s.loadAddress();
    s.loadAddress(); // response_destination
    if (s.loadBit()) s.loadRef(); // custom_payload — skip
    forwardAmount = s.loadCoins();
  } catch (e) {
    throw new UntrustedPayment("payload", `undecodable: ${e}`);
  }
  if (op !== NFT_TRANSFER_OP) {
    throw new UntrustedPayment("payload", `op ${op.toString(16)}`);
  }
  if (!newOwner
      || newOwner.toRawString().toLowerCase()
         !== raw(order.to_address || "")) {
    throw new UntrustedPayment("payload", "new_owner mismatch");
  }
  if (forwardAmount >= amount) {
    throw new UntrustedPayment("payload", "forward_amount >= value");
  }
  if (!opts.nftOwnerAddress) {
    throw new UntrustedPayment("ownership", "no independent owner read");
  }
  if (raw(opts.nftOwnerAddress) !== raw(opts.ownWalletAddress)) {
    throw new UntrustedPayment(
      "ownership", "NFT is not owned by the own wallet");
  }
  const kind = order.kind || "";
  if (kind in PINNED_COLLECTIONS) {
    if (!opts.nftCollectionAddress) {
      throw new UntrustedPayment("collection", "no collection read");
    }
    if (raw(opts.nftCollectionAddress)
        !== raw(PINNED_COLLECTIONS[kind])) {
      throw new UntrustedPayment("collection", opts.nftCollectionAddress);
    }
  }
  return { total_amount: amount, currency: "TON" };
}
