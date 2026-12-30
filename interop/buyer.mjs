// A buyer that pays by use, confirms what has arrived while it reads, and goes on after a crash. It builds on client.mjs
// and, like it, shares no code with src/peercompute. TEST CHAIN ONLY.
//
//   node interop/buyer.mjs buy < options.json     one order. The same `record` again goes on with the same order
//   node interop/buyer.mjs act < options.json     {rpc, key, deployment, record, action, counted?}, see `act` below
//
// An optional `lossLimit` in the options of `buy` ends an order that could cost the buyer more in a dispute, before anything is
// allowed or paid. It is neither sent to anybody nor written into the record. It counts for what is not paid yet, and it says
// nothing about the quality of an answer.
//
// Node 22, no packages.

import { randomBytes } from "node:crypto";
import { closeSync, existsSync, openSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { Chain, FORMAT, LOOKS, agreed, announced, ask, buyerLimit, bytes, call, charge, checkOffer, checkReceipt, digestOf, fromBoard, giveBack, hex,
  keccak, need, now, number, parse, requireBuyer, run, same, saltedDigest, sign, units, unsure, utf8, wait, write } from "./client.mjs";

const QUOTES = { staged: "StagedQuote", metered: "MeteredQuote", fixed: "Quote" };
const AGAIN = ["running", "busy", "chain_unavailable", "rate_limited"]; // the seller may say yes a moment later
const SILENCE = 20; // seconds without a word after which a connection counts as lost
const CLOSED = hex(keccak(utf8("Closed(bytes32,uint8,uint256,uint256)")));
const OVER = ["Settled", "Rejected", "Refunded"];

const salt = () => hex(randomBytes(32));
const lost = (error) => error instanceof TypeError || ["AbortError", "TimeoutError"].includes(error.name); // as `fetch` reports it

/** The key of this buyer and the addresses it trusts. A key is made on first use. */
export async function connect(o) {
  if (!existsSync(o.key)) writeFileSync(o.key, salt(), { mode: 0o600, flag: "wx" });
  const chain = new Chain(o.rpc, bytes(readFileSync(o.key, "utf8").trim()));
  if (Number(await chain.rpc("eth_chainId")) !== FORMAT.domain.chainId) throw new Error("not the local test chain");
  return { chain, places: JSON.parse(readFileSync(o.deployment, "utf8")) };
}

// -- the record --------------------------------------------------------------------------------------
// It holds the question and the answer, and it is what makes a repeated request the same order. Written before any money moves.
export const save = (file, record) => {
  writeFileSync(file + ".new", write(record), { mode: 0o600 });
  for (let i = 0; ; i++) {
    try {
      return renameSync(file + ".new", file);
    } catch (error) { // Windows refuses while somebody else reads the old one
      if (i === 100 || !["EPERM", "EACCES", "EBUSY"].includes(error.code)) throw error;
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 10);
    }
  }
};
/** One program at a time: two could pay twice for one request. A program that was killed leaves a lock without a process. */
async function alone(file, work) {
  const lock = file + ".lock";
  if (existsSync(lock)) {
    const pid = Number(readFileSync(lock, "utf8"));
    let alive = true;
    try {
      process.kill(pid, 0);
    } catch (error) {
      alive = error.code === "EPERM";
    }
    if (pid && alive) throw new Error("another program works on this record");
    rmSync(lock, { force: true });
  }
  const made = openSync(lock, "wx", 0o600);
  try {
    writeFileSync(made, String(process.pid));
    return await work();
  } finally {
    closeSync(made);
    rmSync(lock, { force: true });
  }
}

class Order {
  constructor(chain, places, file, record) {
    Object.assign(this, { chain, places, file, record, quote: record.offer.quote });
  }
  /** Also reads the evidence that `trade` of client.mjs saves, so that such an order can still be finished here. */
  static read(chain, places, file) {
    const record = parse(readFileSync(file, "utf8"));
    record.rule ??= Object.keys(QUOTES).find((rule) => record.offer.protocol === (rule === "fixed" ? FORMAT.protocol : FORMAT[rule + "_protocol"]));
    const known = Object.entries(FORMAT.contracts[record.rule].address).find(([, name]) => places[name] && same(places[name], record.contract));
    if (!known) throw new Error("this record belongs to another market or test chain");
    record.way = known[0];
    if (record.id !== hex(digestOf(QUOTES[record.rule], record.offer.quote, record.contract))) throw new Error("the record is damaged; it was left unchanged");
    return new Order(chain, places, file, record);
  }
  keep(changes = {}) {
    save(this.file, Object.assign(this.record, changes));
  }
  signed(name, value) {
    return sign(this.chain.key, digestOf(name, value, this.record.contract));
  }
  standing() {
    return this.chain.order(this.record.contract, this.record.id, this.record.rule);
  }

  // -- paying ----------------------------------------------------------------------------------------
  /** False only if it is certain that nothing was and nothing can be paid for this quote any more. The contract takes no
   *  order twice, so paying the same quote once more is safe even if the answer to the first payment was lost. With a loss limit
   *  in the options `o` it is not paid once more, only looked for: a buyer who limits an order need not ask what a repetition does. */
  async pay(unchanged, o) {
    const { chain, places, record } = this, limited = Object.hasOwn(o, "lossLimit");
    for (let i = 0; (await this.standing()).state === "None"; i++) {
      if (limited && record.paying) return this.look();
      const count = (when) => chain.rpc("eth_getTransactionCount", chain.me, when);
      if (await count("pending") !== await count("latest")) {
        if (i > 20) throw new Error("a payment of this account is still under way; ask again later with the same record");
        await wait(500);
        continue;
      }
      if (Number((await chain.rpc("eth_getBlockByNumber", "latest", false)).timestamp) > this.quote.expiresAt) {
        if ((await this.standing()).state === "None") return false; // looked up after the last moment to pay, or one just paid would be missed
        continue;
      }
      await this.within(o);
      const cap = BigInt(record.cap), [left] = await chain.read(places.token, "allowance(address,address)", ["address", "address"], [chain.me, record.contract]);
      if (number(left) < cap) await chain.send(places.token, call("approve(address,uint256)", ["address", "uint256"], [record.contract, cap]));
      await unchanged();
      await this.within(o); // and last, directly before the payment
      this.keep({ paying: true });
      const fields = FORMAT.messages[QUOTES[record.rule]];
      try {
        await chain.send(record.contract, call(FORMAT.contracts[record.rule].fund, fields.map(([, t]) => t), fields.map(([n]) => this.quote[n]), record.offer.signature));
      } catch (error) {
        if (!limited) throw error;
        if (error.unpaid) {
          this.keep({ paying: false });
          throw error;
        }
      }
    }
    return true;
  }
  /** The outcome of a payment is unknown: true if it is there, false once it is certain that it never will be. */
  async look() {
    for (let i = 0; i < LOOKS; i++) {
      if (i) await wait(500);
      try {
        if ((await this.standing()).state !== "None") return true;
        const { timestamp } = await this.chain.rpc("eth_getBlockByNumber", "latest", false);
        if (Number(timestamp) > this.quote.expiresAt) return (await this.standing()).state !== "None"; // again, as in `pay`
      } catch {} // a chain that does not answer leaves it unknown
    }
    throw unsure(this.record.id);
  }
  /** Looks at the buyer's own limit. If it refuses, no record is left, and the slot goes back: nothing was sent for a payment. */
  async within(o) {
    const { url, rule, offer, contract } = this.record;
    try {
      requireBuyer(buyerLimit(o), rule, this.quote);
    } catch (error) {
      rmSync(this.file, { force: true }); // first, or a later run could pay for a slot that is gone
      await giveBack(url, rule, offer, contract, (name, value) => this.signed(name, value));
      throw error;
    }
  }

  // -- the answer ------------------------------------------------------------------------------------
  /** Starts the order unless it was, and reads to the signed end, over as many connections as it takes. */
  async fetch({ stopAfter = null, seconds = 300 } = {}) {
    const { record } = this, until = Date.now() + 1000 * seconds;
    if (!record.request) throw new Error("this record has no question to send");
    while (!record.receipt) {
      let trouble = null;
      try {
        if (record.rule === "fixed") await this.whole();
        else {
          if (!record.started) {
            await ask(`${record.url}/v0/${record.rule}/start`, { request: record.request, prompt: record.prompt, prompt_salt: record.promptSalt, signature: record.signed });
            this.keep({ started: true });
          }
          await this.listen(stopAfter);
          if (!record.receipt) record.reconnects += 1;
        }
      } catch (error) {
        if (!lost(error) && !AGAIN.includes(error.code)) throw error;
        trouble = error;
        if (record.started) record.reconnects += 1;
      }
      if (!record.receipt) {
        if (Date.now() > until) throw trouble ?? new Error("the seller did not finish in time");
        await wait(trouble ? 500 : 100);
      }
    }
    return this.check();
  }
  async whole() {
    const { url, request, prompt, promptSalt, signed } = this.record;
    const { output, output_salt, receipt, signature } = await ask(url + "/v0/inference", { request, prompt, prompt_salt: promptSalt, signature: signed }, 300);
    this.keep({ output, salt: output_salt, receipt, signature });
  }
  /** One connection. If it breaks off nothing is lost: the next one goes on at the same character. */
  async listen(stopAfter) {
    const { record } = this, { rule, url, id } = record, most = this.quote.maxOutput;
    const read = { orderId: id, offset: units(record.output), issuedAt: now() }, halt = new AbortController();
    let timer, rest = "", size = 0, stopped = false;
    const alive = () => (clearTimeout(timer), (timer = setTimeout(() => halt.abort(), 1000 * SILENCE)));
    try {
      alive();
      const said = await fetch(`${url}/v0/${rule}/read`, { method: "POST", headers: { "content-type": "application/json" }, signal: halt.signal,
        body: write({ request: read, signature: this.signed("StreamRead", read) }) });
      if (!said.ok) {
        const answer = parse(await said.text());
        throw Object.assign(new Error(`the seller refused: ${String(answer.error).slice(0, 60)}`), { code: answer.error });
      }
      for await (const piece of said.body.pipeThrough(new TextDecoderStream())) {
        alive();
        if ((size += piece.length) > 12 * Number(most) + 100_000) throw new Error("the seller sends more than was agreed");
        const lines = (rest + piece).split("\n");
        rest = lines.pop();
        for (const line of lines.map((l) => parse(l))) {
          if ("text" in line) {
            if (typeof line.text !== "string" || !line.text.isWellFormed() || line.at !== units(record.output)) throw new Error("the answer has a gap or an overlap");
            if (line.at + units(line.text) > most) throw new Error("the seller sends more than was agreed");
            this.keep({ output: record.output + line.text }); // before it is confirmed
            await this.confirm(false);
          } else if ("confirm" in line) await this.confirm(true);
          else if (line.end) return this.keep({ receipt: line.end.receipt, signature: line.end.signature, salt: line.end.output_salt });
          else if (line.failed) throw Object.assign(new Error("no complete answer; the seller refunds the order"), { code: "inference_failed" });
          if (stopAfter !== null && !stopped && units(record.output) >= stopAfter) {
            await this.stop();
            stopped = true;
          }
        }
      }
    } finally {
      clearTimeout(timer);
      halt.abort();
    }
  }
  /** Tells the seller how much has arrived, at half a step already. It names all of the text so far: one that gets lost is
   *  simply made again, and none counts twice. It says nothing about how good the answer is. */
  async confirm(asked) {
    const { record } = this, have = units(record.output);
    if (record.rule !== "staged" || have === record.confirmed || (!asked && 2 * (have - record.confirmed) < this.quote.step)) return;
    const progress = { orderId: record.id, inputUnits: units(record.prompt), outputUnits: have, textDigest: saltedDigest(record.promptSalt, record.output) };
    try {
      const said = await ask(record.url + "/v0/staged/confirm", { progress, signature: this.signed("Progress", progress) }, 10);
      if (said.confirmed === have) this.keep({ confirmed: have });
    } catch (error) {
      if (!lost(error) && !error.code) throw error; // otherwise the seller asks again
    }
  }
  stop() {
    const request = { orderId: this.record.id, issuedAt: now() };
    return ask(`${this.record.url}/v0/${this.record.rule}/stop`, { request, signature: this.signed("StreamStop", request) }, 30);
  }
  /** A receipt that does not fit makes the answer unusable. A larger count does not: that is what a dispute is for. */
  async check() {
    const { record } = this, by = record.rule === "fixed" ? "Receipt" : "UsageReceipt";
    record.problems = [];
    record.differs = false;
    try {
      checkReceipt(by, { ...record });
    } catch (error) {
      if (error.message.endsWith("fit: count")) record.differs = true;
      else record.problems.push(error.message);
    }
    const order = await this.standing();
    if (by === "UsageReceipt" && order.outputUnits > BigInt(units(record.output))) record.differs = true;
    if (order.outputDigest !== record.receipt.outputDigest) record.problems.push("the contract knows another answer");
    if (by === "UsageReceipt" && (order.inputUnits !== BigInt(record.receipt.inputUnits) || order.outputUnits !== BigInt(record.receipt.outputUnits)))
      record.problems.push("the contract knows another count");
    this.keep();
  }

  // -- what the buyer decides ------------------------------------------------------------------------
  async decide(action, counted) {
    const { chain, record } = this, { contract, id, rule } = record, order = await this.standing();
    const wanted = { confirm: "Settled", dispute: "Rejected", reject: "Rejected", refund: "Refunded" }[action];
    if (!wanted) throw new Error("decisions: confirm, dispute, reject, refund");
    if (order.state === wanted) return true; // done before; nothing is sent again
    if (order.state !== (action === "refund" ? "Funded" : "Delivered")) throw new Error(`the order is ${order.state}; this cannot be done now`);
    const split = (input, output) => call("dispute(bytes32,uint64,uint64)", ["bytes32", "uint64", "uint64"], [id, input, output]);
    let data = call(`${action}(bytes32)`, ["bytes32"], [id]);
    if (action === "dispute") {
      if (rule === "fixed") throw new Error("nothing is counted in an order with a fixed price");
      const least = (a, b) => (a < b ? a : b), most = (a, b) => (a > b ? a : b), own = (counted ?? [units(record.prompt), units(record.output)]).map(BigInt);
      // What was confirmed cannot be taken back, and nobody can count more than the seller reported.
      const pair = [least(order.inputUnits, most(own[0], order.confirmedInput ?? 0n)), least(order.outputUnits, most(own[1], order.confirmedOutput ?? 0n))];
      if (pair[0] === order.inputUnits && pair[1] === order.outputUnits) throw new Error("both sides counted the same; there is nothing to dispute");
      data = split(...pair);
    } else if (action === "reject" && rule === "metered") data = split(0, 0); // to reject by the earlier rule is to dispute all of it
    else if (action === "refund" && Number((await chain.rpc("eth_getBlockByNumber", "latest", false)).timestamp) <= Number(order.deliverBy))
      throw new Error("the seller still has time to deliver");
    try {
      await chain.send(contract, data);
    } catch (error) {
      if ((await this.standing()).state !== wanted) throw error; // only the answer of the chain was lost
    }
    return false;
  }

  /** How it stands. Money from the contract's own events, not from what this program expected. */
  async view() {
    const { chain, record } = this, { contract, id, rule, receipt } = record, order = await this.standing();
    const said = { order: id, rule, way: record.way, state: order.state, output: record.output, locked: record.cap ?? String(order.amount), cost: "0", fee: "0", back: "0",
      problems: record.problems ?? null, reconnects: record.reconnects ?? 0 };
    if (rule !== "fixed") {
      said.counted = [units(record.prompt), units(record.output)];
      said.reported = receipt ? [receipt.inputUnits, receipt.outputUnits] : null;
      said.count_differs = record.differs ?? null;
      said.finish = receipt ? FORMAT.finish[receipt.finish] : null;
      if (order.state === "Delivered") said.cost = String(charge(this.quote, order.inputUnits, order.outputUnits));
    }
    if (rule === "staged") Object.assign(said, { step: this.quote.step, confirmed: [Number(order.confirmedInput), Number(order.confirmedOutput)] });
    if (OVER.includes(order.state)) {
      const [log] = await chain.rpc("eth_getLogs", { address: contract, topics: [CLOSED, id], fromBlock: "0x0", toBlock: "latest" });
      const raw = bytes(log.data), [back, net] = [number(raw.subarray(32, 64)), number(raw.subarray(64, 96))], gross = order.amount - back;
      Object.assign(said, { cost: String(gross), fee: String(gross - net), back: String(back) });
    }
    return said;
  }
}

// -- commands ----------------------------------------------------------------------------------------
/** Which rule this order gets. Never another one than the buyer named: an earlier rule or a fixed price puts more at stake. */
export function choose(info, rules) {
  for (const rule of rules) {
    if (!Object.hasOwn(QUOTES, rule)) throw new Error("rules: staged, metered, fixed");
    if (agreed(info, rule === "fixed" ? "quote" : rule)) return rule; // throws if there is one, but in no common version
  }
  const sold = Object.keys(QUOTES).filter((rule) => info[rule === "fixed" ? "price" : rule]);
  throw new Error(`the seller does not sell by the rules you agreed to (${rules.join(", ")}); it sells: ${sold.join(", ") || "nothing"}. Nothing was asked for or paid`);
}

/**
 * options: rpc, key, deployment, record (file), way "direct" | "market", url and seller or listing (a name on the board), prompt,
 * rules (those the buyer agrees to, in this order; ["staged"] if nothing is said), maxOutput, maxSpend, maxTokens (fixed price only),
 * lossLimit ({"most": "8000", "silent": true}: the most that a dispute may cost, in base units; silent false: this buyer always objects in time),
 * stopAfter (characters), seconds (to wait for the answer), end "confirm" | "dispute" | "reject" | "none"
 */
async function buy(o) {
  const { chain, places } = await connect(o);
  if (o.address) return { address: chain.me };
  return alone(o.record, async () => {
    const wish = { way: o.way, prompt: o.prompt, rules: o.rules ?? ["staged"], maxOutput: o.maxOutput ?? null, maxSpend: String(o.maxSpend) };
    let order, again = existsSync(o.record);
    if (again) {
      order = Order.read(chain, places, o.record);
      if (write(order.record.wish) !== write(wish)) throw new Error("this record belongs to another request; it was left unchanged");
    }
    const place = async () => {
      if (!o.listing) return { url: o.url, seller: o.seller };
      return fromBoard(chain, { listings: places.listings, contract: places.market, name: o.listing });
    };
    const unchanged = async () => {
      const { listing, listed } = order.record;
      if (listing && write(await place()) !== listed) throw new Error("the listing changed before the payment; nothing was paid");
    };
    if (again && !(await order.pay(unchanged, o))) again = false; // never paid, and the quote is over: the request gets a new one
    if (!again) {
      const limit = buyerLimit(o); // one that cannot be read ends it before the seller is asked
      order = await quote(chain, places, o, wish, await place(), limit);
      if (!(await order.pay(unchanged, o))) throw new Error("the quote is over; nothing was paid");
    }
    try {
      await order.fetch({ stopAfter: o.stopAfter ?? null, seconds: o.seconds });
    } catch (error) {
      if (!["inference_failed", "refunded", "too_late", "cancelled"].includes(error.code)) throw error;
      for (let i = 0; i < 40 && (await order.standing()).state === "Funded"; i++) await wait(250);
      return { ...(await order.view()), again, trouble: error.code };
    }
    const { problems, differs } = order.record, end = o.end ?? "none";
    // An answer that does not fit, or a larger count, is never confirmed by itself.
    if (end !== "none" && !problems.length && !(end === "confirm" && differs)) await order.decide(end);
    return { ...(await order.view()), again };
  });
}

/** A signed quote that says what this buyer agreed to, written down before anything is paid. */
async function quote(chain, places, o, wish, placed, limit) {
  const { url, seller, terms } = placed;
  if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(url)) throw new Error("only sellers on this computer");
  const info = await ask(url + "/v0/info"), rule = choose(info, wish.rules), contract = places[FORMAT.contracts[rule].address[o.way]];
  if (!contract) throw new Error(`this test chain has no contract for the rule ${rule}`);
  if (info.fleet) throw new Error("this client does not buy from several machines that share their seats");
  const signed = (name, value) => sign(chain.key, digestOf(name, value, contract));
  let offer, wanted;
  if (rule === "fixed") offer = await ask(`${url}/v0/quotes/${chain.me}`, null);
  else {
    if (limit) requireBuyer(limit, rule, announced(info, rule, units(o.prompt), o.maxOutput)); // no slot is taken for nothing
    const request = { buyer: chain.me, maxInput: units(o.prompt), maxOutput: o.maxOutput, issuedAt: now(), nonce: salt() };
    offer = await ask(`${url}/v0/${rule}/quotes`, { request, signature: signed("QuoteRequest", request) });
    wanted = request;
  }
  let id, cap;
  try {
    if (wanted && (offer.quote.maxInput !== wanted.maxInput || offer.quote.maxOutput !== wanted.maxOutput)) throw new Error("the offer does not fit: limits");
    if (rule === "staged" && offer.quote.step > info.staged.step) throw new Error("the offer does not fit: a larger step than announced");
    ({ id, cap } = checkOffer(offer, { contract, token: places.token, buyer: chain.me, seller, maxSpend: o.maxSpend, kind: rule }));
    if (terms && write(Object.entries(terms).sort()) !== write(Object.entries(offer.terms).sort())) throw new Error("the offer does not fit: listing");
    requireBuyer(limit, rule, offer.quote);
  } catch (error) {
    if (limit && wanted) await giveBack(url, rule, offer, contract, signed); // its slot came with the quote
    throw error;
  }
  if (rule === "fixed" && agreed(info, "reservation")) {
    const request = { orderId: id, release: 0, issuedAt: now() };
    const kept = await ask(url + "/v0/reservations", { request, signature: signed("SlotRequest", request) });
    need("Reservation", kept.reservation, contract, kept.signature, seller);
    if (kept.reservation.orderId !== id) throw new Error("a slot for another order");
  }
  const promptSalt = salt(), asked = { orderId: id, promptDigest: saltedDigest(promptSalt, o.prompt),
    ...(rule === "fixed" && { maxTokens: o.maxTokens }), temperatureMilli: 0, seed: 0 };
  const record = { wish, id, rule, contract, url, offer, cap: String(cap), listing: o.listing ?? null, listed: o.listing ? write(placed) : null,
    prompt: o.prompt, promptSalt, request: asked, signed: signed(rule === "fixed" ? "InferenceRequest" : "StreamRequest", asked),
    paying: false, started: false, output: "", confirmed: 0, reconnects: 0 };
  save(o.record, record);
  return Order.read(chain, places, o.record);
}

/** action: view, fetch (read on; nothing is paid or run again), stop, confirm, dispute, reject, refund.
 *  counted: [input, output] for a dispute, if not what arrived here. */
async function act(o) {
  const { chain, places } = await connect(o), order = Order.read(chain, places, o.record);
  // These two leave the record alone, so they are possible while another program reads.
  if (o.action === "view") return order.view();
  if (o.action === "stop") return order.stop();
  return alone(o.record, async () => {
    const order = Order.read(chain, places, o.record);
    let already = false;
    if (o.action === "fetch") {
      if ((await order.standing()).state === "None") throw new Error("nothing was paid for this order");
      await order.fetch({ seconds: o.seconds });
    } else already = await order.decide(o.action, o.counted);
    return { ...(await order.view()), already };
  });
}

await run(import.meta.url, { buy: (options) => buy(options()), act: (options) => act(options()) });
