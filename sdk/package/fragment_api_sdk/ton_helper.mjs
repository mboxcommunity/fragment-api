// TON wallet helper for the Fragment API SDK (Node, @ton/ton).
//
// Commands (JSON in via argv[3] or stdin; JSON out on stdout):
//   derive  {seed: "24 words…", wallet_type: "v4r2"|"w5"}
//           -> {address (raw 0:…), address_friendly, public_key (hex),
//               state_init (base64 BoC)}   — the Fragment `account` object
//   sign    {seed, wallet_type, seqno, valid_until, messages:
//             [{address, amount (nanoton string), payload? (base64 BoC),
//               stateInit? (base64 BoC)}]}
//           -> {boc}  — signed external message, send mode 3 per message
//
// The seed is used in-process only and never printed. Module resolution:
// ./node_modules, $TON_MODULES, then the MBOX forwarder project (dev).
import { createRequire } from "node:module";
import path from "node:path";

const candidates = [
  path.resolve(process.cwd(), "node_modules"),
  process.env.TON_MODULES,
  "/home/hatch/workspace/mbox-hub-forwarder/node_modules",
].filter(Boolean);

let ton, crypto;
for (const base of candidates) {
  try {
    const req = createRequire(path.join(base, "noop.js"));
    ton = req("@ton/ton");
    crypto = req("@ton/crypto");
    break;
  } catch { /* try next */ }
}
if (!ton) {
  console.error(JSON.stringify({ error: "TON_MODULES_NOT_FOUND" }));
  process.exit(1);
}

const { WalletContractV4, WalletContractV5R1, internal, external, storeMessage, Address, Cell, beginCell } = ton;
const { mnemonicToPrivateKey } = crypto;

async function walletFromSeed(seed, walletType) {
  const words = String(seed).trim().split(/\s+/);
  const keyPair = await mnemonicToPrivateKey(words);
  const workchain = 0;
  if (walletType !== "w5" && walletType !== "v4r2") {
    throw new Error(`unsupported wallet_type "${walletType}" (expected "v4r2" or "w5")`);
  }
  const wallet = walletType === "w5"
    ? WalletContractV5R1.create({ workchain, publicKey: keyPair.publicKey })
    : WalletContractV4.create({ workchain, publicKey: keyPair.publicKey });
  return { wallet, keyPair };
}

function accountObject(wallet, keyPair) {
  const init = wallet.init;
  const stateInit = beginCell()
    .storeUint(0b00110, 5)
    .storeRef(init.code)
    .storeRef(init.data)
    .endCell();
  return {
    address: wallet.address.toRawString(),
    address_friendly: wallet.address.toString(),
    public_key: keyPair.publicKey.toString("hex"),
    state_init: stateInit.toBoc().toString("base64"),
    chain: "-239",
  };
}

async function main() {
  const cmd = process.argv[2];
  const input = JSON.parse(process.argv[3] || "{}");
  if (cmd === "derive") {
    const { wallet, keyPair } = await walletFromSeed(input.seed, input.wallet_type || "v4r2");
    console.log(JSON.stringify(accountObject(wallet, keyPair)));
    return;
  }
  if (cmd === "sign") {
    const { wallet, keyPair } = await walletFromSeed(input.seed, input.wallet_type || "v4r2");
    const messages = (input.messages || []).map((m) => internal({
      to: Address.parse(m.address),
      value: BigInt(m.amount),
      body: m.payload ? Cell.fromBase64(m.payload) : undefined,
      init: m.stateInit ? Cell.fromBase64(m.stateInit) : undefined,
    }));
    const body = wallet.createTransfer({
      seqno: input.seqno,
      secretKey: keyPair.secretKey,
      messages,
      sendMode: 3,
      timeout: input.valid_until,
    });
    // createTransfer returns the signed BODY cell only; it must be
    // wrapped in an external message before broadcast. (Found live
    // 2026-11-30: without the wrap, tonapi rejects the BoC with
    // 406 "cannot apply external message to current state".)
    const msg = external({ to: wallet.address, body });
    const cell = beginCell().store(storeMessage(msg)).endCell();
    console.log(JSON.stringify({ boc: cell.toBoc().toString("base64") }));
    return;
  }
  console.error(JSON.stringify({ error: "UNKNOWN_COMMAND" }));
  process.exit(1);
}

main().catch((e) => {
  console.error(JSON.stringify({ error: String(e && e.message || e) }));
  process.exit(1);
});
