// A minimal buyer that shares no code with src/peercompute: hashing, curve, typed data, ABI and transactions are
// written here, from interop/format.json and the public standards. TEST CHAIN ONLY: the arithmetic is not
// constant-time, and the key is a throwaway key. It was written by the authors of PeerCompute from the public format;
// it shows that the format is sufficient, and is no foreign implementation.
//
//   node interop/client.mjs selftest                 published examples of keccak-256, secp256k1, EIP-712, EIP-155
//   node interop/client.mjs vectors                  every expected value of interop/vectors.json, computed anew
//   node interop/client.mjs trade < options.json     one purchase, see `trade` below
//   node interop/client.mjs exposure < cases.json    what a dispute can cost, see `exposures` below. Talks to nobody
//
// An optional `lossLimit` ends an order that could cost the buyer more in a dispute, before anything is allowed or paid. It comes
// only from the options, stays on this computer, and says nothing about the quality of an answer.
//
// Paying by use with confirmations, and going on after a crash: buyer.mjs. Selling: seller.mjs. Both build on this file.
//
// Node 22, no packages.

import { createHmac, randomBytes } from "node:crypto";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

export const FORMAT = JSON.parse(readFileSync(fileURLToPath(new URL("format.json", import.meta.url)), "utf8"));

// -- whole numbers in JSON ---------------------------------------------------------------------------
/** Whether 2.50e1 or 25.0 is a whole number as it is written, before anything was rounded. */
const isWhole = (source) => {
  const [, left, right = "", power = "0"] = /^-?(\d+)(?:\.(\d+))?(?:e([+-]?\d+))?$/i.exec(source), digits = left + right;
  let last = digits.length;
  while (last && digits[last - 1] === "0") last--;
  return !last || last <= left.length + Number(power);
};
/** A number that JavaScript cannot hold exactly is read as a BigInt, never as its neighbour; all others as ever. One that would be
 *  rounded because it is written in another way becomes NaN, which nothing here takes for an amount. `strict`: digits only. */
export const parse = (text, strict = false) => JSON.parse(text, (_, value, { source }) => {
  if (typeof value !== "number") return value;
  if (/^-?\d+$/.test(source)) return Number.isSafeInteger(value) ? value : BigInt(source);
  const kept = Number.isInteger(value) ? Number.isSafeInteger(value) && isWhole(source) : Number.isFinite(value);
  return kept && !strict ? value : NaN;
});
export const write = (value, space) => JSON.stringify(value, (_, v) => (typeof v === "bigint" ? JSON.rawJSON(String(v)) : v), space);
const small = (n) => (n <= Number.MAX_SAFE_INTEGER ? Number(n) : n); // as `parse` would have read it

// -- bytes -------------------------------------------------------------------------------------------
export const hex = (b) => "0x" + Buffer.from(b).toString("hex");
export const bytes = (h) => {
  if (!/^0x([0-9a-f]{2})*$/i.test(h)) throw new Error("not hexadecimal");
  return Buffer.from(h.slice(2), "hex");
};
export const utf8 = (s) => {
  if (!s.isWellFormed()) throw new Error("text with half a surrogate pair");
  return Buffer.from(s, "utf8");
};
const cat = (...parts) => Buffer.concat(parts);
export const word = (n) => {
  n = BigInt(n);
  if (n < 0n) n += 1n << 256n;
  return Buffer.from(n.toString(16).padStart(64, "0"), "hex");
};
export const number = (b) => BigInt(hex(b) === "0x" ? 0 : hex(b));
export const same = (a, b) => a.toLowerCase() === b.toLowerCase();

// -- keccak-256 --------------------------------------------------------------------------------------
const MASK = (1n << 64n) - 1n;
const rotl = (x, n) => (n ? ((x << n) | (x >> (64n - n))) & MASK : x);
const ROUND = [], TURN = [];
{
  let r = 1;
  for (let i = 0; i < 24; i++) {
    let c = 0n;
    for (let j = 0; j < 7; j++) {
      if (r & 1) c |= 1n << BigInt((1 << j) - 1);
      r = r & 0x80 ? ((r << 1) ^ 0x171) & 0xff : r << 1;
    }
    ROUND.push(c);
  }
  let [x, y] = [1, 0];
  for (let t = 0; t < 24; t++) {
    TURN[x + 5 * y] = BigInt((((t + 1) * (t + 2)) / 2) % 64);
    [x, y] = [y, (2 * x + 3 * y) % 5];
  }
  TURN[0] = 0n;
}
export function keccak(data) {
  const rate = 136, a = new Array(25).fill(0n);
  const padded = Buffer.alloc((Math.floor(data.length / rate) + 1) * rate);
  Buffer.from(data).copy(padded);
  padded[data.length] ^= 1;
  padded[padded.length - 1] ^= 0x80;
  for (let at = 0; at < padded.length; at += rate) {
    for (let i = 0; i < rate / 8; i++) a[i] ^= padded.readBigUInt64LE(at + 8 * i);
    for (const constant of ROUND) {
      const c = [0, 1, 2, 3, 4].map((x) => a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20]);
      const d = c.map((_, x) => c[(x + 4) % 5] ^ rotl(c[(x + 1) % 5], 1n));
      const b = [];
      for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) b[y + 5 * ((2 * x + 3 * y) % 5)] = rotl(a[x + 5 * y] ^ d[x], TURN[x + 5 * y]);
      for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) a[x + 5 * y] = b[x + 5 * y] ^ (~b[((x + 1) % 5) + 5 * y] & MASK & b[((x + 2) % 5) + 5 * y]);
      a[0] ^= constant;
    }
  }
  const out = Buffer.alloc(32);
  for (let i = 0; i < 4; i++) out.writeBigUInt64LE(a[i], 8 * i);
  return out;
}

// -- secp256k1 ---------------------------------------------------------------------------------------
const P = 2n ** 256n - 2n ** 32n - 977n;
const N = 0xfffffffffffffffffffffffffffffffebaaedce6af48a03bbfd25e8cd0364141n;
const G = [0x79be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798n, 0x483ada7726a3c4655da4fbfc0e1108a8fd17b448a68554199c47d08ffb10d4b8n];
const mod = (a, m = P) => ((a % m) + m) % m;
const inverse = (a, m) => {
  let [r, next, s, t] = [mod(a, m), m, 1n, 0n];
  while (next) [r, next, s, t] = [next, r % next, t, s - (r / next) * t];
  return mod(s, m);
};
const power = (b, e, m) => {
  let r = 1n;
  for (b = mod(b, m); e; e >>= 1n, b = (b * b) % m) if (e & 1n) r = (r * b) % m;
  return r;
};
const add = (p, q) => {
  if (!p) return q;
  if (!q) return p;
  if (p[0] === q[0] && mod(p[1] + q[1]) === 0n) return null;
  const l = p[0] === q[0] ? 3n * p[0] * p[0] * inverse(2n * p[1], P) : (q[1] - p[1]) * inverse(q[0] - p[0], P);
  const x = mod(l * l - p[0] - q[0]);
  return [x, mod(l * (p[0] - x) - p[1])];
};
const times = (k, p) => {
  let r = null;
  for (; k; k >>= 1n, p = add(p, p)) if (k & 1n) r = add(r, p);
  return r;
};
const addressOfPoint = (p) => hex(keccak(cat(word(p[0]), word(p[1]))).subarray(12));
export const addressOf = (key) => addressOfPoint(times(number(key), G));
export const checksummed = (address) => { // EIP-55, as the other program compares addresses as text
  const plain = address.slice(2).toLowerCase(), sum = hex(keccak(utf8(plain))).slice(2);
  return "0x" + [...plain].map((c, i) => (parseInt(sum[i], 16) > 7 ? c.toUpperCase() : c)).join("");
};
function* nonces(key, digest) { // RFC 6979
  const mac = (k, ...parts) => parts.reduce((h, p) => h.update(p), createHmac("sha256", k)).digest();
  const seed = cat(key, word(number(digest) % N));
  let [v, k] = [Buffer.alloc(32, 1), Buffer.alloc(32)];
  for (const tag of [0, 1]) {
    k = mac(k, v, Buffer.from([tag]), seed);
    v = mac(k, v);
  }
  for (;;) {
    v = mac(k, v);
    yield number(v);
    k = mac(k, v, Buffer.from([0]));
    v = mac(k, v);
  }
}
function signDigest(key, digest) {
  for (const k of nonces(key, digest)) {
    if (k === 0n || k >= N) continue;
    const point = times(k, G), r = point[0] % N;
    let s = mod(inverse(k, N) * (number(digest) + r * number(key)), N), odd = point[1] & 1n;
    if (!r || !s || point[0] >= N) continue;
    if (s > N / 2n) [s, odd] = [N - s, odd ^ 1n];
    return { r, s, odd };
  }
}
export const sign = (key, digest) => {
  const { r, s, odd } = signDigest(key, digest);
  return hex(cat(word(r), word(s), Buffer.from([27 + Number(odd)])));
};
export function signer(digest, signature) {
  const raw = bytes(signature);
  const [r, s, v] = [number(raw.subarray(0, 32)), number(raw.subarray(32, 64)), raw[64]];
  if (raw.length !== 65 || !r || !s || r >= N || s > N / 2n || (v !== 27 && v !== 28)) throw new Error("unreadable signature");
  const square = mod(r * r * r + 7n);
  let y = power(square, (P + 1n) / 4n, P);
  if (mod(y * y) !== square) throw new Error("unreadable signature");
  if (Number(y & 1n) !== v - 27) y = P - y;
  const i = inverse(r, N);
  return addressOfPoint(add(times(mod(-number(digest) * i, N), G), times(mod(s * i, N), [r, y])));
}

// -- typed data (EIP-712) ----------------------------------------------------------------------------
const encode = (type, value) => {
  if (type === "string") return keccak(utf8(value));
  if (type === "bytes32") {
    if (bytes(value).length !== 32) throw new Error("not 32 bytes");
    return bytes(value);
  }
  if (type === "address") {
    if (bytes(value).length !== 20) throw new Error("not an address");
    return word(number(bytes(value)));
  }
  if (typeof value === "number" && !Number.isSafeInteger(value)) throw new Error("not a whole number that can be read exactly");
  const [, signed, bits] = /^(u?)int(\d+)$/.exec(type), n = BigInt(value), most = 1n << BigInt(signed ? bits : bits - 1);
  if (n >= most || n < (signed ? 0n : -most)) throw new Error("number out of range");
  return word(n);
};
const DOMAIN = [["name", "string"], ["version", "string"], ["chainId", "uint256"], ["verifyingContract", "address"]];
const struct = (name, fields, value) => keccak(cat(
  keccak(utf8(`${name}(${fields.map(([n, t]) => `${t} ${n}`).join(",")})`)), ...fields.map(([n, t]) => encode(t, value[n]))));
const typed = (domain, hash) => keccak(cat(Buffer.from([0x19, 1]), struct("EIP712Domain", DOMAIN, domain), hash));
export const digestOf = (name, value, escrow) => {
  const fields = FORMAT.messages[name];
  if (Object.keys(value).length !== fields.length) throw new Error(`${name}: other fields than agreed`);
  return typed({ ...FORMAT.domain, verifyingContract: escrow }, struct(name, fields, value));
};
export const need = (name, value, escrow, signature, who) => {
  if (!same(signer(digestOf(name, value, escrow), signature), who)) throw new Error(`${name} is not signed by the expected account`);
};

// -- the format's own hashes -------------------------------------------------------------------------
export const canonical = (value) => {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object") return `{${Object.keys(value).sort().map((k) => `${canonical(k)}:${canonical(value[k])}`).join(",")}}`;
  if (typeof value === "number" && !Number.isSafeInteger(value)) throw new Error("not a whole number that can be read exactly");
  if (typeof value === "bigint") return String(value);
  return JSON.stringify(value).replace(/[\x7f-\uffff]/g, (c) => "\\u" + c.charCodeAt(0).toString(16).padStart(4, "0"));
};
export const termsHash = (terms, binding) => {
  const plain = keccak(utf8(canonical(terms)));
  return hex(binding ? keccak(cat(keccak(utf8(FORMAT.hashes.bound_terms)), plain, bytes(binding.node), word(binding.version))) : plain);
};
export const saltedDigest = (salt, text) => hex(keccak(cat(bytes(salt), utf8(text))));
export const units = (text) => [...text].length;
export const UNIT = hex(keccak(utf8(FORMAT.hashes.unit)));
export const charge = (q, input, output) => (BigInt(q.inputPrice) * BigInt(input) + BigInt(q.outputPrice) * BigInt(output)) / BigInt(FORMAT.priced_units);
export const feeOn = (gross) => (gross * BigInt(FORMAT.market_fee_bps)) / 10000n;

// -- contracts and transactions ----------------------------------------------------------------------
const selector = (signature) => keccak(utf8(signature)).subarray(0, 4);
// Static values, and at most one `bytes` at the end; that is all the calls of the format need.
export const call = (signature, types, values, tail) => {
  const head = types.map((t, i) => encode(t, values[i]));
  if (tail === undefined) return hex(cat(selector(signature), ...head));
  const data = bytes(tail), filled = cat(data, Buffer.alloc((32 - (data.length % 32)) % 32));
  return hex(cat(selector(signature), ...head, word(32 * (head.length + 1)), word(data.length), filled));
};
const rlp = (value) => {
  const size = (n, base) => {
    if (n < 56) return Buffer.from([base + n]);
    const raw = trim(word(n));
    return cat(Buffer.from([base + 55 + raw.length]), raw);
  };
  if (Array.isArray(value)) {
    const inner = cat(...value.map(rlp));
    return cat(size(inner.length, 0xc0), inner);
  }
  return value.length === 1 && value[0] < 0x80 ? value : cat(size(value.length, 0x80), value);
};
const trim = (b) => b.subarray(b.findIndex((x) => x) < 0 ? b.length : b.findIndex((x) => x));
const whole = (n) => trim(word(n));
export const transaction = (key, { nonce, gasPrice, gas, to, value = 0, data }, chainId) => { // EIP-155
  const fields = [whole(nonce), whole(gasPrice), whole(gas), bytes(to), whole(value), bytes(data)];
  const { r, s, odd } = signDigest(key, keccak(rlp([...fields, whole(chainId), whole(0), whole(0)])));
  return hex(rlp([...fields, whole(BigInt(chainId) * 2n + 35n + odd), whole(r), whole(s)]));
};

export class Chain {
  constructor(url, key) {
    Object.assign(this, { url, key, me: addressOf(key) });
  }
  async rpc(method, ...params) {
    const said = await (await fetch(this.url, {
      signal: AbortSignal.timeout(30_000), method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) })).json();
    if (said.error) throw new Error("the chain refused: " + String(said.error.message).slice(0, 200));
    return said.result;
  }
  async read(to, signature, types = [], values = []) {
    const raw = bytes(await this.rpc("eth_call", { to, data: call(signature, types, values) }, "latest"));
    return Array.from({ length: raw.length / 32 }, (_, i) => raw.subarray(32 * i, 32 * i + 32));
  }
  /** An error with `unpaid` came before anything was sent, or after the chain undid it. After any other one it may have worked. */
  async send(to, data) {
    const [nonce, block, gas] = await Promise.all([this.rpc("eth_getTransactionCount", this.me, "pending"),
      this.rpc("eth_getBlockByNumber", "latest", false), this.rpc("eth_estimateGas", { from: this.me, to, data })])
      .catch((error) => Promise.reject(Object.assign(error, { unpaid: true })));
    // Not from `eth_gasPrice`: it follows what was paid lately, so that raising it raises the next answer as well.
    const gasPrice = BigInt(block.baseFeePerGas) * 2n + 10n ** 9n;
    // More than estimated: a balance that others empty before this is mined costs 17,100 more to write, three of them at an end.
    const raw = transaction(this.key, { nonce, gasPrice, gas: (BigInt(gas) * 13n) / 10n + 30_000n, to, data }, FORMAT.domain.chainId);
    const id = await this.rpc("eth_sendRawTransaction", raw);
    for (let i = 0; i < 300; i++) {
      const mined = await this.rpc("eth_getTransactionReceipt", id);
      if (mined) {
        if (mined.status !== "0x1") throw Object.assign(new Error("transaction reverted"), { unpaid: true });
        return id;
      }
      await wait(100);
    }
    throw new Error("transaction not mined; it may still be");
  }
  async order(contract, id, kind) {
    const raw = await this.read(contract, "getOrder(bytes32)", ["bytes32"], [id]);
    return Object.fromEntries(FORMAT.contracts[kind].order.map(([name, type], i) => [name,
      type === "address" ? hex(raw[i].subarray(12)) : type === "bytes32" ? hex(raw[i]) : name === "state" ? FORMAT.states[Number(number(raw[i]))] : number(raw[i])]));
  }
}
export const wait = (ms) => new Promise((done) => setTimeout(done, ms));

// -- what a dispute can cost -------------------------------------------------------------------------
const AMOUNT = /^(0|[1-9][0-9]{0,30})$/; // base units, as text
const unknown = (why) => new Error("loss cannot be computed: " + why);
/** The most that one order can cost either side because of what the other one says about it, in base units and never too low.
 *  A fixed price and the earlier rule put the whole order at stake. With confirmations it is one step, and before the first one
 *  the question, too. A side that objects in time shares the difference; the odd unit is the seller's loss. */
export function exposure(rule, quote) {
  const counted = ["maxInput", "maxOutput", "inputPrice", "outputPrice"], names = { fixed: ["amount"], metered: counted, staged: [...counted, "step"] };
  if (!Object.hasOwn(names, rule) || !quote || typeof quote !== "object") throw unknown("no rule of settlement is known for this quote");
  const q = Object.fromEntries(names[rule].map((name) => {
    const n = quote[name], exact = typeof n === "bigint" || Number.isSafeInteger(n) ? BigInt(n) : -1n; // text is no number, either
    if (exact < 0n || exact >= 1n << (rule === "fixed" ? 256n : 64n)) throw unknown(`${name} is no number that the contracts take`);
    return [name, exact];
  }));
  if (rule !== "fixed" && quote.unit !== UNIT) throw unknown("this quote counts something else than characters");
  const locked = rule === "fixed" ? q.amount : charge(q, q.maxInput, q.maxOutput);
  if (locked === 0n || q.step === 0n) throw unknown("no contract takes an order without a price or without a step");
  const least = (a, b) => (a < b ? a : b), part = (worth) => ({ objects: worth / 2n, silent: worth, seller: worth - worth / 2n });
  if (rule !== "staged") return { rule, locked, first: part(locked), confirmed: null };
  const step = least(q.step, q.maxOutput), priced = BigInt(FORMAT.priced_units); // no answer is longer than agreed
  // Rounding down once for both parts can make the last step one unit dearer than it is by itself: so it is rounded up.
  const last = (q.outputPrice * step + priced - 1n) / priced;
  return { rule, locked, first: part(least(charge(q, q.maxInput, step), locked)), confirmed: part(least(last, locked)) };
}
const worst = ({ first, confirmed }, side) => (confirmed && confirmed[side] > first[side] ? confirmed[side] : first[side]);

/** The buyer's own limit from its options: {"most": "8000", "silent": true}. `silent`: also count what is lost without an objection in
 *  time; true if nothing is said. null only if there is no such option: what cannot be read is never "no limit". */
export function buyerLimit(o) {
  if (!Object.hasOwn(o, "lossLimit")) return null;
  const said = o.lossLimit, { most, silent = true } = said ?? {};
  if (!said || Object.keys(said).some((name) => !["most", "silent"].includes(name)) || typeof most !== "string" || !AMOUNT.test(most) || typeof silent !== "boolean")
    throw new Error('invalid loss limit: expected {"most": "8000", "silent": true}, with whole base units as text; nothing was ordered');
  return { most: BigInt(most), silent };
}
/** The seller's, from its config: text in base units. */
export function sellerLimit(config) {
  if (!Object.hasOwn(config, "max_loss")) return null;
  if (typeof config.max_loss !== "string" || !AMOUNT.test(config.max_loss)) throw new Error("invalid loss limit: max_loss must be whole base units as text");
  return BigInt(config.max_loss);
}
export const sellerFits = (limit, rule, quote) => limit === null || worst(exposure(rule, quote), "seller") <= limit;
/** Before every step towards a payment. As much as the limit is allowed. */
export function requireBuyer(limit, rule, quote) {
  if (limit === null) return;
  const loss = worst(exposure(rule, quote), limit.silent ? "silent" : "objects");
  if (loss > limit.most) throw new Error(`over your loss limit: a dispute could cost you ${loss} base units in this order, and you accept ${limit.most}; nothing was paid`);
}
/** What a seller announces, in the form of a quote: known before it keeps a slot. The signed quote is looked at again. */
export function announced(info, rule, maxInput, maxOutput) {
  const { unit, input_price, output_price, step } = info[rule], price = (text) => (/^\d{1,20}$/.test(text) ? BigInt(text) : null);
  return { unit, inputPrice: price(input_price), outputPrice: price(output_price), maxInput, maxOutput, step };
}
/** cases: [{kind: "fixed" | "metered" | "staged", quote, lossLimit?, max_loss?}]. The answers in the same order, amounts as text. */
function exposures(cases) {
  return cases.map((c) => {
    try {
      const all = exposure(c.kind, c.quote), limit = buyerLimit(c), most = sellerLimit(c);
      const said = (p) => p && { buyer_objects: String(p.objects), buyer_silent: String(p.silent), seller: String(p.seller), seller_if_buyer_silent: "0" };
      return { exposure: { rule: all.rule, locked: String(all.locked), first: said(all.first), confirmed: said(all.confirmed),
        worst: { buyer_objects: String(worst(all, "objects")), buyer_silent: String(worst(all, "silent")), seller: String(worst(all, "seller")) },
        says_nothing_about_quality: true },
      buyer_fits: limit && worst(all, limit.silent ? "silent" : "objects") <= limit.most, seller_fits: most === null ? null : sellerFits(most, c.kind, c.quote) };
    } catch (error) {
      return { error: error.message };
    }
  });
}

// -- talking to a seller -----------------------------------------------------------------------------
export async function ask(url, body, seconds = 60) {
  const said = await fetch(url, { signal: AbortSignal.timeout(1000 * seconds), ...(body === undefined ? { method: "GET" } : {
    method: "POST", headers: { "content-type": "application/json" }, body: body === null ? undefined : write(body) }) });
  const answer = parse(await said.text());
  if (!said.ok && answer.error === "seller_loss_limit") throw Object.assign(new Error("over the seller's loss limit: it signed and reserved nothing for this order"), { code: answer.error });
  if (!said.ok) throw Object.assign(new Error(`the seller refused: ${String(answer.error).slice(0, 60)}`), { code: answer.error });
  return answer;
}
export const agreed = (info, name) => { // the newest version that both sides know
  if (info.protocol !== FORMAT.protocol) throw new Error("the seller speaks another protocol");
  const said = info.capabilities ?? { quote: [1], ...(info.reservations && { reservation: [1] }), ...(info.metered && { metered: [1] }) };
  // A list that does not fit the terms must not lead to another kind of order than the seller has.
  for (const kind of ["metered", "staged"]) if (Boolean(said[kind]) !== Boolean(info[kind])) throw new Error("the seller's capabilities contradict its terms");
  if (!said[name]) return null;
  const both = said[name].filter((v) => FORMAT.capabilities[name].includes(v));
  if (!both.length) throw new Error(`no common version of ${name}`);
  return Math.max(...both);
};
export const now = () => Math.floor(Date.now() / 1000);
/** For an order that is certainly not paid: the seller need not keep the slot until the quote is over. `signed` as in `trade`.
 *  Only for an offer that passed every check: anybody could answer with the quote of another order, which this would then stop. */
export async function giveBack(url, rule, offer, contract, signed) {
  for (let i = 0; i < 3; i++) {
    try {
      const fixed = rule === "fixed", request = { orderId: hex(digestOf(QUOTES[rule][0], offer.quote, contract)), ...(fixed && { release: 1 }), issuedAt: now() };
      const sent = { request, signature: signed(fixed ? "SlotRequest" : "StreamStop", request) };
      return await ask(url + (fixed ? "/v0/reservations" : `/v0/${rule}/stop`), sent, 10);
    } catch (error) {
      if (error.code) return; // it has none, or wants no more requests. Later it lets go of the slot by itself
    }
  }
}

const QUOTES = { fixed: ["Quote", FORMAT.protocol], metered: ["MeteredQuote", FORMAT.metered_protocol], staged: ["StagedQuote", FORMAT.staged_protocol] };
export function checkOffer(offer, { contract, token, buyer, seller, maxSpend, kind }) {
  const [name, protocol] = QUOTES[kind], q = offer.quote, metered = kind !== "fixed";
  const cap = metered ? charge(q, q.maxInput, q.maxOutput) : BigInt(q.amount);
  for (const [problem, bad] of [
    ["protocol", offer.protocol !== protocol],
    ["chain", offer.chain_id !== FORMAT.domain.chainId], ["market contract", !same(offer.escrow, contract)], ["token", !same(q.token, token)],
    ["buyer", !same(q.buyer, buyer)], ["seller", !same(q.seller, seller)], ["terms", termsHash(offer.terms, offer.binding) !== q.termsHash],
    ["time", q.expiresAt <= now() || q.expiresAt > now() + 400], ["price", cap <= 0n || cap > BigInt(maxSpend)], ["unit", metered && q.unit !== UNIT],
    ["confirmations", kind === "staged" && !(q.step > 0 && q.patience > 0 && q.patience < q.deliveryWindow)],
    ["node", kind === "staged" && q.node !== (offer.binding?.node ?? "0x" + "0".repeat(64))],
  ]) if (bad) throw new Error(`the offer does not fit: ${problem}`);
  need(name, q, contract, offer.signature, seller);
  return { id: hex(digestOf(name, q, contract)), cap };
}

/** The answer and its receipt, for this order and this question in this market. */
export function checkReceipt(kind, { offer, contract, id, request, prompt, output, salt, receipt, signature }) {
  need(kind, receipt, contract, signature, offer.quote.seller);
  const asked = kind === "Receipt" ? "InferenceRequest" : "StreamRequest";
  for (const [problem, bad] of [
    ["order", receipt.orderId !== id], ["question", receipt.requestDigest !== hex(digestOf(asked, request, contract))],
    ["terms", receipt.termsHash !== offer.quote.termsHash], ["answer", receipt.outputDigest !== saltedDigest(salt, output)],
    ["count", kind === "UsageReceipt" && (receipt.inputUnits !== units(prompt) || receipt.outputUnits !== units(output))],
  ]) if (bad) throw new Error(`the receipt does not fit: ${problem}`);
}

/** The one listing of that name in this market. Its text is whatever its publisher wrote; whose it is, how long it counts and whether
 *  it is still the newest word of that publisher says the chain alone. */
export async function fromBoard(chain, { listings, contract, name }) {
  const board = FORMAT.contracts.listings, topic = hex(keccak(utf8(board.listed)));
  const latest = new Map();
  for (const log of await chain.rpc("eth_getLogs", { address: listings, topics: [topic], fromBlock: "0x0", toBlock: "latest" })) {
    const raw = bytes(log.data), at = Number(number(raw.subarray(64, 96))), long = Number(number(raw.subarray(at, at + 32)));
    let said;
    try {
      said = parse(raw.subarray(at + 32, at + 32 + long).toString("utf8"));
      if (typeof said.name !== "string" || hex(keccak(utf8(said.name))) !== log.topics[2]) continue;
    } catch {
      continue; // unreadable for everybody
    }
    const known = { seller: "0x" + log.topics[1].slice(26), revision: small(number(raw.subarray(0, 32))), until: small(number(raw.subarray(32, 64))) };
    latest.set(known.seller + said.name, { ...known, ...said, ...known }); // twice: the order of the names stays as records have it
  }
  const found = [];
  for (const l of latest.values()) {
    if (l.name !== name || typeof l.market !== "string" || !same(l.market, contract) || l.until <= now()) continue;
    // A later word that cannot be read, or that takes the service back, does not bring the earlier one back.
    const [newest] = await chain.read(listings, "revisionOf(address,bytes32)", ["address", "bytes32"], [l.seller, hex(keccak(utf8(name)))]);
    if (number(newest) === BigInt(l.revision)) found.push(l);
  }
  if (found.length !== 1) throw new Error("no such listing in this market");
  return found[0];
}

/** Looks for a payment of unknown outcome: true if it is there, false once it is certain that it never will be. */
export async function arrived(chain, contract, id, kind, expiresAt) {
  const there = async () => (await chain.order(contract, id, kind)).state !== "None", until = Date.now() + 20_000;
  for (let i = 0; i < 10 && Date.now() < until; i++) {
    if (i) await wait(500);
    try {
      if (await there()) return true;
      const { timestamp } = await chain.rpc("eth_getBlockByNumber", "latest", false);
      if (Number(timestamp) > expiresAt) return await there(); // looked up after the last moment to pay, or one just paid would be missed
    } catch {} // a chain that does not answer leaves it unknown
  }
  throw new Error(`payment unknown: whether order ${id} was paid is not known yet. It was not paid again, and nothing was given back. Look at this order before you buy anew`);
}

/**
 * options: rpc, key (file, made on first use), deployment (file), way "direct" | "market", metered, url and seller or listing (a name on
 * the board), prompt, maxTokens, maxOutput, maxSpend, lossLimit (see `buyerLimit`), end "confirm" | "reject" | "none" (if nothing is
 * said), save (file for the evidence)
 */
async function trade(o) {
  if (!existsSync(o.key)) writeFileSync(o.key, hex(randomBytes(32)), { mode: 0o600, flag: "wx" });
  const chain = new Chain(o.rpc, bytes(readFileSync(o.key, "utf8").trim())), places = JSON.parse(readFileSync(o.deployment, "utf8"));
  if (o.address) return { address: chain.me };
  const limit = buyerLimit(o), { end = "none" } = o;
  if (!["confirm", "reject", "none"].includes(end)) throw new Error("end: confirm, reject, none");
  if (Number(await chain.rpc("eth_chainId")) !== FORMAT.domain.chainId) throw new Error("not the local test chain");
  const kind = o.metered ? "metered" : "fixed", contract = places[FORMAT.contracts[kind].address[o.way]];
  let { url, seller } = o;
  if (o.listing) ({ url, seller } = await fromBoard(chain, { listings: places.listings, contract: places.market, name: o.listing }));
  if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(url)) throw new Error("only sellers on this computer");
  const info = await ask(url + "/v0/info");
  if (!agreed(info, o.metered ? "metered" : "quote")) throw new Error("the seller does not sell in this way; nothing else was asked for");
  const signed = (name, value) => sign(chain.key, digestOf(name, value, contract));
  const salt = () => hex(randomBytes(32));

  let offer;
  if (o.metered) {
    if (limit) requireBuyer(limit, kind, announced(info, kind, units(o.prompt), o.maxOutput));
    const request = { buyer: chain.me, maxInput: units(o.prompt), maxOutput: o.maxOutput, issuedAt: now(), nonce: salt() };
    offer = await ask(url + "/v0/metered/quotes", { request, signature: signed("QuoteRequest", request) });
    if (offer.quote.maxInput !== request.maxInput || offer.quote.maxOutput !== request.maxOutput) throw new Error("the offer does not fit: limits");
  } else offer = await ask(`${url}/v0/quotes/${chain.me}`, null);
  const { id, cap } = checkOffer(offer, { contract, token: places.token, buyer: chain.me, seller, maxSpend: o.maxSpend, kind });
  let reserved = o.metered; // there the quote brings a slot with it
  const within = async () => {
    try {
      requireBuyer(limit, kind, offer.quote);
    } catch (error) {
      if (reserved) await giveBack(url, kind, offer, contract, signed);
      throw error;
    }
  };
  await within();
  if (o.quoteOnly) return { order: id, paid: false };
  if (!o.metered && agreed(info, "reservation")) {
    const request = { orderId: id, release: 0, issuedAt: now() };
    const kept = await ask(url + "/v0/reservations", { request, signature: signed("SlotRequest", request) });
    need("Reservation", kept.reservation, contract, kept.signature, seller);
    if (kept.reservation.orderId !== id) throw new Error("a slot for another order");
    reserved = true;
  }
  await within();
  await chain.send(places.token, call("approve(address,uint256)", ["address", "uint256"], [contract, cap]));
  const fields = FORMAT.messages[o.metered ? "MeteredQuote" : "Quote"];
  await within();
  try {
    await chain.send(contract, call(FORMAT.contracts[kind].fund, fields.map(([, t]) => t), fields.map(([n]) => offer.quote[n]), offer.signature));
  } catch (error) {
    if (!limit || error.unpaid) throw error;
    if (!(await arrived(chain, contract, id, kind, offer.quote.expiresAt))) throw new Error("the quote is over; nothing was paid");
  }

  const promptSalt = salt(), promptDigest = saltedDigest(promptSalt, o.prompt);
  let request, output = "", outputSalt, receipt, signature;
  if (o.metered) {
    request = { orderId: id, promptDigest, temperatureMilli: 0, seed: 0 };
    await ask(url + "/v0/metered/start", { request, prompt: o.prompt, prompt_salt: promptSalt, signature: signed("StreamRequest", request) });
    const read = { orderId: id, offset: 0, issuedAt: now() };
    const said = await fetch(url + "/v0/metered/read", { method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ request: read, signature: signed("StreamRead", read) }) });
    if (!said.ok) throw new Error("the seller refused to be read");
    let rest = "";
    for await (const piece of said.body.pipeThrough(new TextDecoderStream())) {
      const lines = (rest + piece).split("\n");
      rest = lines.pop();
      for (const line of lines.map((l) => parse(l))) {
        if ("text" in line) {
          if (line.at !== units(output)) throw new Error("the answer has a gap");
          output += line.text;
        } else if (line.end) ({ receipt, signature, output_salt: outputSalt } = line.end);
        else if (line.failed) throw new Error("no answer; the seller refunds the order");
      }
    }
    if (!receipt) throw new Error("the stream ended without a receipt");
  } else {
    request = { orderId: id, promptDigest, maxTokens: o.maxTokens, temperatureMilli: 0, seed: 0 };
    ({ output, output_salt: outputSalt, receipt, signature } = await ask(url + "/v0/inference", {
      request, prompt: o.prompt, prompt_salt: promptSalt, signature: signed("InferenceRequest", request) }));
  }
  const evidence = { offer, contract, id, request, prompt: o.prompt, output, salt: outputSalt, receipt, signature };
  checkReceipt(o.metered ? "UsageReceipt" : "Receipt", evidence);
  const delivered = await chain.order(contract, id, kind);
  if (delivered.outputDigest !== receipt.outputDigest) throw new Error("the contract knows another answer");
  if (o.save) writeFileSync(o.save, write(evidence), { mode: 0o600 });
  if (end !== "none") {
    // To reject an answer that is paid by use is to dispute all of it.
    await chain.send(contract, o.metered && end === "reject" ? call("dispute(bytes32,uint64,uint64)", ["bytes32", "uint64", "uint64"], [id, 0, 0])
      : call(`${end}(bytes32)`, ["bytes32"], [id]));
  }
  const order = await chain.order(contract, id, kind), used = o.metered ? charge(offer.quote, receipt.inputUnits, receipt.outputUnits) : cap;
  const gross = { Settled: used, Rejected: used / 2n }[order.state] ?? 0n;
  return { order: id, state: order.state, capabilities: info.capabilities ?? null, output, locked: String(cap), cost: String(gross),
    fee: String(o.way === "market" ? feeOn(gross) : 0n), ...(o.metered && { counted: [units(o.prompt), units(output)] }) };
}

// -- published examples ------------------------------------------------------------------------------
function selftest() {
  const equal = (what, a, b) => {
    if (a !== b) throw new Error(`published example: ${what}`);
  };
  equal("keccak of nothing", hex(keccak(Buffer.alloc(0))), "0xc5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470");
  equal("keccak of abc", hex(keccak(utf8("abc"))), "0x4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45");
  equal("keccak over several blocks", hex(keccak(Buffer.alloc(200, 0xa3))), "0x3a57666b048777f2c953dc4456f45a2588e1cb6f2da760122d530ac2ce607d4a");
  // The mail example of EIP-712, with the key that it derives from the word "cow".
  const cow = keccak(utf8("cow")), person = [["name", "string"], ["wallet", "address"]];
  equal("address", addressOf(cow), "0xcd2a3d9f938e13cd947ec05abc7fe734df8dd826");
  const kinds = "Person(string name,address wallet)", inner = (name, wallet) => struct("Person", person, { name, wallet });
  const mail = keccak(cat(keccak(utf8("Mail(Person from,Person to,string contents)" + kinds)), inner("Cow", "0xCD2a3d9F938E13CD947Ec05AbC7FE734Df8DD826"),
    inner("Bob", "0xbBbBBBBbbBBBbbbBbbBbbbbBBbBbbbbBbBbbBBbB"), keccak(utf8("Hello, Bob!"))));
  const digest = typed({ name: "Ether Mail", version: "1", chainId: 1, verifyingContract: "0xCcCCccccCCCCcCCCCCCcCcCccCcCCCcCcccccccC" }, mail);
  equal("typed data", hex(digest), "0xbe609aee343fb3c4b28e1df9e632fca64fcfaede20f02e86244efddf30957bd2");
  equal("signature", sign(cow, digest), "0x4355c47d63924e8a72e509b65029052eb6c299d53a04e167c5775fd466751c9d07299936d304c153f6443dfa05f40ff007d72911b6f72307f996231605b915621c");
  equal("recovery", signer(digest, sign(cow, digest)), addressOf(cow));
  // The example of EIP-155.
  equal("transaction", transaction(Buffer.alloc(32, 0x46), { nonce: 9, gasPrice: 20n * 10n ** 9n, gas: 21000, to: "0x" + "35".repeat(20), value: 10n ** 18n, data: "0x" }, 1),
    "0xf86c098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a76400008025a028ef61340bd939bc2195fe537567866003e1a15d3c71ff63e1590620aa636276a067cbe9d8997f761aecb703304b3800ccf555c9f3dc64214b297fb1966a3b6d83");
  return { selftest: "passed" };
}

// -- vectors -----------------------------------------------------------------------------------------
function vectors() {
  const seller = keccak(utf8("PeerCompute example seller")), buyer = keccak(utf8("PeerCompute example buyer"));
  const place = (n) => "0x" + n.toString(16).padStart(2, "0").repeat(20), fill = (n) => "0x" + n.toString(16).padStart(2, "0").repeat(32);
  const markets = { first: place(0xa1), second: place(0xb2) }, token = place(0x70);
  const terms = { model: "示例模型 é", revision: "none", weights_sha256: "none", quantization: "none", license: "none", backend: "simulated",
    max_prompt_chars: 100, max_output_tokens: 64 };
  const binding = { node: fill(0x21), version: 3 }, who = { buyer: addressOf(buyer), seller: addressOf(seller), token };
  const times_ = { expiresAt: 1800000300, deliveryWindow: 600, reviewWindow: 600 };
  const made = { keys_are_derived_from: ["PeerCompute example seller", "PeerCompute example buyer"], accounts: { buyer: who.buyer, seller: who.seller }, markets,
    canonical_terms: canonical(terms), terms, terms_hash: termsHash(terms), binding, bound_terms_hash: termsHash(terms, binding), unit: UNIT,
    texts: ["hello", "你好，世界 🙂!", "e\u0301", ""].map((text) => ({ text, salt: fill(0x33), units: units(text), digest: saltedDigest(fill(0x33), text) })), messages: [] };
  const put = (name, key, value) => {
    const digests = {}, signatures = {};
    for (const [market, escrow] of Object.entries(markets)) {
      const digest = digestOf(name, value, escrow);
      [digests[market], signatures[market]] = [hex(digest), sign(key, digest)];
    }
    made.messages.push({ name, signed_by: key === buyer ? "buyer" : "seller", value, digests, signatures });
    return digests.first;
  };
  const quote = put("Quote", seller, { ...who, amount: 250001, termsHash: made.terms_hash, ...times_, nonce: fill(0x44) });
  put("SlotRequest", buyer, { orderId: quote, release: 0, issuedAt: 1800000000 });
  put("Reservation", seller, { orderId: quote, buyer: who.buyer, node: fill(0), version: 0, pool: fill(0), expiresAt: 1800000060 });
  const asked = put("InferenceRequest", buyer, { orderId: quote, promptDigest: made.texts[0].digest, maxTokens: 32, temperatureMilli: 700, seed: 7 });
  put("Receipt", seller, { orderId: quote, requestDigest: asked, termsHash: made.terms_hash, outputDigest: made.texts[1].digest, promptTokens: 2, completionTokens: 4, completedAt: 1800000100 });
  put("ResultFetch", buyer, { orderId: quote, issuedAt: 1800000101 });
  put("QuoteRequest", buyer, { buyer: who.buyer, maxInput: 5, maxOutput: 50, issuedAt: 1800000000, nonce: fill(0x55) });
  const byUse = { ...who, unit: UNIT, inputPrice: 100000, outputPrice: 400000, maxInput: 5, maxOutput: 50, termsHash: made.bound_terms_hash, ...times_, nonce: fill(0x66) };
  const metered = put("MeteredQuote", seller, byUse);
  const stream = put("StreamRequest", buyer, { orderId: metered, promptDigest: made.texts[0].digest, temperatureMilli: 0, seed: 0 });
  put("StreamRead", buyer, { orderId: metered, offset: 3, issuedAt: 1800000050 });
  put("StreamStop", buyer, { orderId: metered, issuedAt: 1800000051 });
  put("UsageReceipt", seller, { orderId: metered, requestDigest: stream, termsHash: made.bound_terms_hash, outputDigest: made.texts[1].digest, inputUnits: 5,
    outputUnits: made.texts[1].units, finish: 0, completedAt: 1800000100 });
  const staged = put("StagedQuote", seller, { ...byUse, step: 20, patience: 30, node: binding.node });
  put("Progress", buyer, { orderId: staged, inputUnits: 5, outputUnits: made.texts[1].units, textDigest: made.texts[1].digest });
  made.charges = [[5, 8], [5, 50], [0, 1], [3, 7]].map(([input, output]) => {
    const q = { inputPrice: 333, outputPrice: 100001 }, whole_ = charge(q, input, output);
    return { ...q, input, output, charge: String(whole_), fee: String(feeOn(whole_)), rejected: String(whole_ / 2n), fee_if_rejected: String(feeOn(whole_ / 2n)) };
  });
  made.fixed = { amount: 250001, settled: { fee: String(feeOn(250001n)), seller: String(250001n - feeOn(250001n)) },
    rejected: { buyer: String(250001n - 125000n), fee: String(feeOn(125000n)), seller: String(125000n - feeOn(125000n)) } };
  return made;
}

/** For each of the programs here: one command, options as JSON on standard input, the answer as JSON on standard output. */
export async function run(url, commands) {
  const [, file, command] = process.argv;
  if (!file || fileURLToPath(url) !== file) return;
  try {
    if (!Object.hasOwn(commands, command)) throw new Error("commands: " + Object.keys(commands).join(", "));
    const done = await commands[command]((strict) => parse(readFileSync(0, "utf8"), strict));
    if (done) console.log(write(done, 1));
  } catch (error) {
    console.error("error: " + error.message + (error.cause?.code ? ` (${error.cause.code})` : "")); // else a broken connection says only "fetch failed"
    process.exitCode = 1;
  }
}
await run(import.meta.url, { selftest, vectors, trade: (options) => trade(options()), exposure: (options) => exposures(options(true)),
  check: (options) => ((o) => (checkReceipt(o.kind, o), { receipt: "fits" }))(options()) });
