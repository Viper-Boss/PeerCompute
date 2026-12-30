// A seller that is paid by use, confirmed in steps or by the earlier rule. It builds on client.mjs and shares no code with
// src/peercompute. TEST CHAIN ONLY, simulated answers only: it says prepared pieces and runs no model.
//
//   node interop/seller.mjs address < config.json     the address of its key, which is made on first use
//   node interop/seller.mjs serve config.json         sells on 127.0.0.1 until it is stopped
//
// config: rpc, key, deployment, home (folder of the orders), way "direct" | "market", port, rules (["staged"], or with "metered", or [] to
// finish open orders only), input_price, output_price (per 1000 characters), step, patience, max_input, max_output, delivery_window,
// review_window, quote_ttl, slots, pieces (what every answer says), piece_ms, fail_at (a piece that breaks down), listing (a name, to
// be found on the board of the market), requests_per_minute, max_loss (optional, for example "8000": the most base units that a dispute
// may cost this seller in one order. It is only for new quotes and is told to nobody; one that cannot be read stops new quotes)
//
// Node 22, no packages.

import { randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, readdirSync } from "node:fs";
import { createServer } from "node:http";
import { join } from "node:path";
import { connect, save } from "./buyer.mjs";
import { FORMAT, UNIT, bytes, call, canonical, charge, checksummed, digestOf, hex, keccak, need, now, number, parse, run, same, saltedDigest,
  sellerFits, sellerLimit, sign, termsHash, units, utf8, wait, write } from "./client.mjs";

const MAX_AGE = 120, MARGIN = 10, START_TIME = 30; // seconds: of a request, for the delivery, for the start after the last moment to pay
const LONGEST_BODY = 200_000, READERS = 4, BEAT = 5000;
const NOBODY = "0x" + "0".repeat(64);
const QUOTES = { metered: "MeteredQuote", staged: "StagedQuote" };

const refuse = (status, code, message, later) => Object.assign(new Error(message), { status, code, later });
const salt = () => hex(randomBytes(32));

class Seller {
  constructor(config, chain, places) {
    Object.assign(this, { config, chain, places, me: checksummed(chain.me), orders: new Map(), live: new Map(), readers: new Map(), busy: new Set(), sending: Promise.resolve(), quoting: Promise.resolve() });
    try {
      this.limit = sellerLimit(config);
    } catch (error) {
      this.closed = true;
      console.error(`${error.message}. No new quotes until it is corrected; open orders are finished`);
    }
    this.terms = { model: "simulated by the separate seller", revision: "none", weights_sha256: "none", quantization: "none", license: "none",
      backend: "simulated", max_prompt_chars: config.max_input, max_output_tokens: config.max_output };
    mkdirSync(config.home, { recursive: true, mode: 0o700 });
    for (const name of readdirSync(config.home).filter((n) => /^0x[0-9a-f]{64}\.json$/.test(n))) {
      const order = parse(readFileSync(join(config.home, name), "utf8"));
      if (!same(order.offer.escrow, this.contract(order.rule) ?? "")) throw new Error("this folder has orders of another market or test chain");
      if (order.state === "running") order.state = "failed"; // interrupted: refunded, and never run again
      this.orders.set(order.id, order);
    }
  }
  contract(rule) {
    return this.places[FORMAT.contracts[rule].address[this.config.way]];
  }
  /** On disk, in one step, before anybody hears of it. */
  keep(order, changes = {}) {
    Object.assign(order, changes);
    save(join(this.config.home, order.id + ".json"), order);
  }
  /** One transaction after the other, or two would get the same number. */
  send(to, data) {
    const sent = this.sending.then(() => this.chain.send(to, data));
    this.sending = sent.catch(() => {});
    return sent;
  }
  standing(order) {
    return this.chain.order(order.offer.escrow, order.id, order.rule);
  }
  async time() { // cautious: the later of this computer's and the chain's
    return Math.max(now(), Number((await this.chain.rpc("eth_getBlockByNumber", "latest", false)).timestamp));
  }
  free() {
    const kept = [...this.orders.values()].filter((o) => o.state === "running" || (o.state === "quoted" && o.pay_by + START_TIME > now()));
    return this.config.slots - kept.length;
  }

  // -- what it says about itself ---------------------------------------------------------------------
  info() {
    const c = this.config, free = this.free() > 0, open = c.rules.length > 0 && !this.closed, terms = {};
    for (const rule of c.rules) {
      terms[rule] = { escrow: this.contract(rule), unit: UNIT, input_price: String(c.input_price), output_price: String(c.output_price), max_input: c.max_input,
        max_output: c.max_output, delivery_window: c.delivery_window, review_window: c.review_window, ...(rule === "staged" && { step: c.step, patience: c.patience }) };
    }
    return { protocol: FORMAT.protocol, capabilities: Object.fromEntries(c.rules.map((rule) => [rule, [1]])), chain_id: FORMAT.domain.chainId,
      escrow: this.places[FORMAT.contracts.fixed.address[c.way]], token: this.places.token, seller: this.me, accepting: open,
      price: String(this.most()), terms: this.terms, delivery_window: c.delivery_window, review_window: c.review_window, has_free_place: free, can_start: free && !this.closed, ...terms };
  }
  /** What the longest question and answer cost. A listing must name one amount; nothing is sold here for a fixed price. */
  most() {
    return charge({ inputPrice: this.config.input_price, outputPrice: this.config.output_price }, this.config.max_input, this.config.max_output);
  }
  async publish() {
    const c = this.config, board = this.places.listings, service = hex(keccak(utf8(c.listing)));
    const [last] = await this.chain.read(board, "revisionOf(address,bytes32)", ["address", "bytes32"], [this.chain.me, service]);
    const data = canonical({ version: 1, name: c.listing, url: `http://127.0.0.1:${c.port}`, market: this.places.market, price: this.most(), capacity: c.slots,
      delivery_window: c.delivery_window, review_window: c.review_window, terms: this.terms });
    await this.send(board, call("publish(bytes32,uint64,uint64,bytes)", ["bytes32", "uint64", "uint64"],
      [service, number(last) + 1n, (await this.time()) + 86400], hex(utf8(data))));
  }

  // -- requests --------------------------------------------------------------------------------------
  signedBy(name, value, contract, signature, who, issuedAt) {
    try {
      need(name, value, contract, signature, who);
    } catch {
      throw refuse(401, "bad_signature", "not signed by the buyer of this order");
    }
    if (issuedAt !== undefined && Math.abs(now() - Number(issuedAt)) > MAX_AGE) throw refuse(401, "stale", "signed request is too old; are both clocks right?");
  }
  order(rule, id) {
    const order = this.orders.get(id);
    if (!order || order.rule !== rule) throw refuse(404, "unknown_order", "unknown order");
    return order;
  }
  /** A signed quote together with a slot. The same signed request again gets the same quote. */
  quotes(rule, sent) { // one after the other, or one buyer who asks twice at once would get two slots
    const made = this.quoting.then(() => this.quote(rule, sent));
    this.quoting = made.catch(() => {});
    return made;
  }
  async quote(rule, { request, signature }) {
    const c = this.config, contract = this.contract(rule);
    this.signedBy("QuoteRequest", request, contract, signature, request.buyer, request.issuedAt);
    if (!c.rules.includes(rule)) throw refuse(404, "not_metered", "this seller does not sell by this rule");
    if (same(request.buyer, this.me)) throw refuse(400, "bad_buyer", "buyer and seller must differ");
    if (!(request.maxInput > 0 && request.maxInput <= c.max_input && request.maxOutput > 0 && request.maxOutput <= c.max_output))
      throw refuse(400, "bad_request", "more than this seller accepts");
    const asked = hex(digestOf("QuoteRequest", request, contract)), at = await this.time();
    const [held] = await this.chain.read(this.places.token, "balanceOf(address)", ["address"], [request.buyer]);
    for (const known of [...this.orders.values()].filter((o) => same(o.buyer, request.buyer))) {
      if (known.asked === asked) {
        if (known.state === "quoted" && known.pay_by > now()) return known.offer;
        throw refuse(409, "expired", "this quote is used or over; ask for a new one");
      }
      if (known.state === "quoted" && known.pay_by > now() && (await this.standing(known)).state === "None")
        throw refuse(429, "too_many_reservations", "you already have a quote that is not paid", known.pay_by - now());
    }
    if (this.closed) throw refuse(503, "paused", "this seller is not accepting orders");
    if (this.free() < 1) throw refuse(503, "busy", "no free slot; nothing was reserved");
    const quote = { buyer: checksummed(request.buyer), seller: this.me, token: this.places.token, unit: UNIT, inputPrice: c.input_price, outputPrice: c.output_price,
      maxInput: request.maxInput, maxOutput: request.maxOutput, ...(rule === "staged" && { step: c.step, patience: c.patience, node: NOBODY }),
      termsHash: termsHash(this.terms), expiresAt: at + c.quote_ttl, deliveryWindow: c.delivery_window, reviewWindow: c.review_window, nonce: salt() };
    let fits = false; // also if it cannot be computed
    try {
      fits = sellerFits(this.limit, rule, quote);
    } catch {}
    if (!fits) throw refuse(409, "seller_loss_limit", "this order could cost the seller more in a dispute than it accepts for one; nothing was signed or reserved");
    const cap = charge(quote, quote.maxInput, quote.maxOutput);
    if (cap <= 0n) throw refuse(400, "bad_request", "the limit costs nothing");
    if (number(held) < cap) throw refuse(402, "insufficient_balance", "a slot is kept only for buyers who could pay");
    const digest = digestOf(QUOTES[rule], quote, contract), offer = { protocol: FORMAT[rule + "_protocol"], chain_id: FORMAT.domain.chainId, escrow: contract,
      quote, terms: this.terms, signature: sign(this.chain.key, digest) };
    const order = { id: hex(digest), rule, asked, buyer: quote.buyer, offer, pay_by: quote.expiresAt, state: "quoted", runs: 0, output: null, end: null, progress: null };
    this.keep(order);
    this.orders.set(order.id, order);
    return offer;
  }
  /** Begins the only run this order will ever get. Asking again only tells how it stands. */
  async start(rule, { request, prompt, prompt_salt, signature }) {
    const order = this.order(rule, request.orderId), { quote, escrow } = order.offer, c = this.config;
    this.signedBy("StreamRequest", request, escrow, signature, order.buyer);
    if (request.promptDigest !== saltedDigest(prompt_salt, prompt)) throw refuse(400, "bad_prompt", "prompt does not match the signed digest");
    if (!units(prompt) || units(prompt) > quote.maxInput) throw refuse(400, "bad_prompt", "prompt is empty or longer than agreed");
    const digest = hex(digestOf("StreamRequest", request, escrow)), { state, amount, deliverBy } = order.state === "quoted" ? await this.standing(order) : {};
    const left = order.state === "quoted" ? Number(deliverBy) - (await this.time()) : 0;
    // Again nothing is waited for between looking and changing.
    if (order.state === "failed" || order.state === "refunded") throw refuse(502, "inference_failed", "no complete answer was produced; the order is being refunded");
    if (order.state === "cancelled" || order.state === "expired") throw refuse(409, "cancelled", "this order was cancelled; a payment is given back");
    if (order.state !== "quoted") {
      if (order.request !== digest) throw refuse(409, "order_used", "this order already has a different request");
      return { state: order.state };
    }
    if (state !== "Funded" || amount !== charge(quote, quote.maxInput, quote.maxOutput)) throw refuse(402, "not_funded", `order is ${state} on chain, not Funded`);
    if (left < MARGIN + (rule === "staged" ? quote.patience : 0)) {
      this.keep(order, { state: "failed" });
      throw refuse(409, "too_late", "not enough time left; the order is being refunded");
    }
    this.keep(order, { state: "running", runs: order.runs + 1, request: digest, input_units: units(prompt) });
    const live = { text: "", confirmed: 0, wanted: 0, salt: prompt_salt, stop: false, until: Date.now() + 1000 * (left - MARGIN - (quote.patience ?? 0)) };
    this.live.set(order.id, live);
    this.write(order, live).catch(() => {}); // the round of `sweep` takes care of what is left
    return { state: "running" };
  }
  /** Ends the same way whether anybody listens or not. */
  async write(order, live) {
    const { quote, escrow } = order.offer, staged = order.rule === "staged", c = this.config;
    let finish = 0;
    try {
      for (const [number_, whole] of c.pieces.entries()) {
        await wait(c.piece_ms ?? 0);
        if (live.stop) finish = 2;
        if (number_ === c.fail_at) throw new Error("broken");
        let piece = [...whole]; // by code points, or half of a character could be left over
        while (piece.length && !finish) {
          const have = units(live.text), room = Math.min(quote.maxOutput, staged ? live.confirmed + quote.step : Infinity) - have;
          if (room > 0) live.text += piece.splice(0, room).join("");
          else if (have >= quote.maxOutput) finish = 1;
          else finish = await this.waitFor(live, have, quote);
        }
        if (finish) break;
      }
      if (!live.text && !finish) throw new Error("no text");
      const output_salt = salt(), receipt = { orderId: order.id, requestDigest: order.request, termsHash: quote.termsHash, outputDigest: saltedDigest(output_salt, live.text),
        inputUnits: order.input_units, outputUnits: units(live.text), finish, completedAt: await this.time().catch(now) };
      const signature = sign(this.chain.key, digestOf("UsageReceipt", receipt, escrow));
      this.keep(order, { state: "done", output: live.text, end: { receipt, output_salt, signature, deliver_tx: null } });
    } catch {
      this.live.delete(order.id);
      this.keep(order, { state: "failed" });
      return this.settle(order);
    }
    // A buyer who reads on confirms the end within moments. One who did not answer just now is not waited for once more.
    live.wanted = units(live.text);
    const until = Date.now() + (staged && finish !== 3 ? 1000 * quote.patience : 0);
    while (live.confirmed < live.wanted && Date.now() < until) await wait(20);
    this.live.delete(order.id); // until here nobody delivers, or the last confirmation would be missing
    await this.settle(order);
  }
  /** Until the buyer has confirmed what is out: 0, or how the answer ends (an index of `finish`). */
  async waitFor(live, have, quote) {
    live.wanted = have;
    const until = Math.min(live.until, Date.now() + 1000 * quote.patience);
    while (!live.stop && live.confirmed + quote.step <= have) {
      if (Date.now() >= until) return 3;
      await wait(20);
    }
    return live.stop ? 2 : 0;
  }
  /** Kept on disk before anything more is handed out. Once more, or an older one, changes nothing. */
  confirm(rule, { progress, signature }) {
    const order = this.order("staged", progress.orderId), live = this.live.get(order.id);
    this.signedBy("Progress", progress, order.offer.escrow, signature, order.buyer);
    if (!live) return { confirmed: order.progress?.progress.outputUnits ?? 0, over: true };
    if (progress.outputUnits > live.confirmed) {
      const text = [...live.text].slice(0, Number(progress.outputUnits)).join("");
      if (progress.inputUnits !== order.input_units || progress.outputUnits !== units(text) || progress.textDigest !== saltedDigest(live.salt, text))
        throw refuse(409, "other_text", "this confirms something else than was written");
      this.keep(order, { progress: { progress, signature } });
      live.confirmed = progress.outputUnits;
    }
    return { confirmed: live.confirmed, over: false };
  }
  /** Before the start everything goes back; afterwards the rest is not written. */
  async stop(rule, { request, signature }) {
    const order = this.order(rule, request.orderId);
    this.signedBy("StreamStop", request, order.offer.escrow, signature, order.buyer, request.issuedAt);
    if (order.state === "quoted") this.keep(order, { state: "cancelled" });
    else if (this.live.has(order.id)) this.live.get(order.id).stop = true;
    if (order.state === "cancelled") await this.settle(order);
    return { state: order.state };
  }
  /** Lines of JSON from the given character on, until the signed end. */
  async read(rule, { request, signature }, response) {
    const order = this.order(rule, request.orderId);
    this.signedBy("StreamRead", request, order.offer.escrow, signature, order.buyer, request.issuedAt);
    if (["quoted", "cancelled", "expired"].includes(order.state)) throw refuse(409, "not_started", "no request received yet");
    const reading = this.readers.get(order.id) ?? 0;
    if (reading >= READERS) throw refuse(429, "rate_limited", "too many connections read this answer");
    this.readers.set(order.id, reading + 1);
    const say = (line) => response.write(JSON.stringify(line) + "\n");
    let at = request.offset, heard = Date.now(), asked = null, askedAt = 0;
    try {
      response.writeHead(200, { "content-type": "application/x-ndjson" });
      while (!response.destroyed) {
        const live = this.live.get(order.id), text = [...(live?.text ?? order.output ?? "")];
        if (text.length > at) {
          say({ at, text: text.slice(at).join("") });
          [at, heard] = [text.length, Date.now()];
        }
        if (live && rule === "staged" && live.confirmed < live.wanted && live.wanted <= at && (asked !== live.wanted || Date.now() - askedAt > 1000)) {
          say({ confirm: live.wanted });
          [asked, askedAt, heard] = [live.wanted, Date.now(), Date.now()];
        }
        if (order.state === "failed" || order.state === "refunded") return say({ failed: true });
        if (order.end && (order.end.deliver_tx || order.state === "closed" || order.delivered)) return say({ end: order.end });
        if (Date.now() - heard > BEAT) {
          say({ waiting: true });
          heard = Date.now();
        }
        await wait(live ? 20 : 100);
      }
    } finally {
      this.readers.set(order.id, this.readers.get(order.id) - 1);
      response.end();
    }
  }

  // -- bringing every order to its end ----------------------------------------------------------------
  /** Safe to repeat at any time, also after a crash: the state on the chain decides what is still to do. */
  async settle(order) {
    if (this.busy.has(order.id) || this.live.has(order.id) || ["running", "closed", "refunded", "expired"].includes(order.state)) return;
    this.busy.add(order.id);
    try {
      // The time first: a payment that is not there after the last moment to pay will never come.
      const { escrow } = order.offer, at = Number((await this.chain.rpc("eth_getBlockByNumber", "latest", false)).timestamp), there = await this.standing(order);
      if (this.live.has(order.id)) return; // started in the meantime
      const decide = (action) => this.send(escrow, call(`${action}(bytes32)`, ["bytes32"], [order.id]));
      if (there.state === "None") {
        if (at > order.pay_by && ["quoted", "cancelled"].includes(order.state)) this.keep(order, { state: "expired" });
      } else if (there.state === "Refunded") this.keep(order, { state: "refunded" });
      else if (there.state === "Funded") {
        const late = at > Number(there.deliverBy);
        if (order.state === "done" && !late) await this.deliver(order);
        else if (order.state !== "quoted" || late || Number(there.deliverBy) - at < MARGIN) {
          if (order.state === "quoted") this.keep(order, { state: "failed" });
          await decide("refund");
          this.keep(order, { state: "refunded" });
        }
      } else if (there.state === "Delivered") {
        if (!order.delivered) this.keep(order, { delivered: true }); // by this program, but its answer from the chain was lost
        if (at > Number(there.reviewBy)) {
          await decide("claim"); // a buyer who stays silent accepts the count
          this.keep(order, { state: "closed" });
        }
      } else this.keep(order, { state: "closed" });
    } finally {
      this.busy.delete(order.id);
    }
  }
  async deliver(order) {
    const { receipt } = order.end, said = order.progress, use = [order.id, receipt.outputDigest, receipt.inputUnits, receipt.outputUnits];
    const types = ["bytes32", "bytes32", "uint64", "uint64"], { inputUnits, outputUnits, textDigest } = said?.progress ?? { inputUnits: 0, outputUnits: 0, textDigest: NOBODY };
    const deliver_tx = await this.send(order.offer.escrow, order.rule === "metered" ? call("deliver(bytes32,bytes32,uint64,uint64)", types, use)
      : call("deliver(bytes32,bytes32,uint64,uint64,(uint64,uint64,bytes32),bytes)", [...types, "uint64", "uint64", "bytes32"],
        [...use, inputUnits, outputUnits, textDigest], said?.signature ?? "0x"));
    this.keep(order, { delivered: true, end: { ...order.end, deliver_tx } });
  }
  async sweep() {
    for (const order of this.orders.values()) await this.settle(order).catch(() => {}); // the next round tries again
  }
}

// -- HTTP --------------------------------------------------------------------------------------------
function serve(seller) {
  const limit = seller.config.requests_per_minute ?? 600, used = { all: 0, confirm: 0 };
  setInterval(() => Object.assign(used, { all: 0, confirm: 0 }), 60_000).unref();
  const routes = { quotes: "quotes", start: "start", stop: "stop", confirm: "confirm", read: "read" };
  const answer = async (request, response) => {
    const [, version, rule, action] = request.url.split("/");
    if (request.method === "GET" && request.url === "/v0/info") return seller.info();
    if (request.method !== "POST" || version !== "v0" || !Object.hasOwn(QUOTES, rule) || !Object.hasOwn(routes, action) || (action === "confirm" && rule !== "staged"))
      throw refuse(404, "not_found", "nothing of the kind is sold here");
    const kind = action === "confirm" ? "confirm" : "all"; // one confirmation for every step, so many more of them
    if (++used[kind] > (kind === "confirm" ? 10 : 1) * limit) throw refuse(429, "rate_limited", "too many requests", 60);
    const parts = [];
    let size = 0;
    for await (const part of request) {
      if ((size += part.length) > LONGEST_BODY) throw refuse(413, "too_large", "request is too large");
      parts.push(part);
    }
    try {
      return await seller[action](rule, parse(Buffer.concat(parts).toString("utf8")), response);
    } catch (error) {
      if (error.status || /chain|fetch|transaction/.test(error.message)) throw error;
      throw refuse(422, "malformed", "the request does not have the agreed form");
    }
  };
  return createServer((request, response) => {
    answer(request, response).then((said) => {
      if (!response.headersSent) response.writeHead(200, { "content-type": "application/json" }).end(write(said));
    }).catch((error) => {
      if (response.headersSent) return response.destroy();
      // Never what was asked: a request holds the question.
      const { status = 503, code = "chain_unavailable", later } = error;
      response.writeHead(status, { "content-type": "application/json", ...(later && { "retry-after": later }) })
        .end(JSON.stringify({ error: code, message: error.status ? error.message : "the test chain does not answer", ...(later && { retry_after_s: later }) }));
    });
  });
}

async function open() {
  const config = parse(readFileSync(process.argv[3], "utf8")), { chain, places } = await connect(config);
  for (const [name, value] of Object.entries(config)) if (typeof value === "bigint" && !name.endsWith("_price") && name !== "max_loss") throw new Error(name + " is too large");
  for (const rule of config.rules) if (!Object.hasOwn(QUOTES, rule) || !places[FORMAT.contracts[rule].address[config.way]]) throw new Error("rules: staged, metered, where the test chain has a contract for them");
  const seller = new Seller(config, chain, places), server = serve(seller);
  await new Promise((done, failed) => server.once("error", failed).listen(config.port, "127.0.0.1", done));
  if (config.listing && config.way === "market" && !seller.closed) await seller.publish();
  let round = seller.sweep(), ending = false;
  const timer = setInterval(() => (round = round.then(() => (ending ? null : seller.sweep()))), 500);
  const end = async () => {
    ending = true;
    clearInterval(timer);
    server.close();
    server.closeAllConnections();
    await round;
    await seller.sending; // running answers are refunded at the next start
    process.exit(0);
  };
  for (const signal of ["SIGINT", "SIGTERM", "SIGBREAK"]) process.once(signal, end);
  return { selling: seller.me, port: config.port, rules: config.rules };
}

await run(import.meta.url, { address: async (options) => ({ address: checksummed((await connect(options())).chain.me) }), serve: open });
