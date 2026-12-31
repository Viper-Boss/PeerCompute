// Run: node tests/test_orders_overlap.cjs src/peercompute/web
// Node's built-ins only. Two readings of the page of the buyer's orders are under way at once, and their answers come in any order that is wanted
// here. The answers are made up. One line of JSON goes out: {name of the case: null, or what was wrong}.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8");
const code = [/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(read("hall.js"))[0]).join("\n") + "\n"
  + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n")
  + "\nlet drawn = 0; showOrder = () => { drawn++; }; Object.assign(this, {loadOrders, drawings: () => drawn});";
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };

// One order at a fixed price that a program asked for: it waits, or it is over. old: answers of an earlier program, which name less.
const ONE = "0x" + "1".repeat(64), PRICE = "250001";
const orders = (state, more = {}) => ({total: 1, allowances: [], orders: [{order: ONE, state, amount: PRICE, seller: "0x" + "2".repeat(40), model: "made up", actions: [], counted: true,
  review_in: state === "Delivered" ? 50 : null, outcomes: {confirm: {back: "0"}, reject: {back: "125000"}, refund: {back: PRICE}}, ...more}]});
const money = (over, old) => ({offered: true, orders: [], total: 0, gas: null, allowances: [], used: {budget: null, spent: over ? PRICE : "0", held: over ? "0" : PRICE, left: null,
  ...(old ? {} : {by_use: {spent: "0", held: "0"}, undecided: "0", open: over ? [] : [ONE]})}});

function open() {
  const nodes = {}, timers = new Map(), waiting = [];
  let made = 0;
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setInterval: () => 1, addEventListener() {}, location: {hash: "#key=k", pathname: "/", reload() {}},
    setTimeout: (f, ms) => { timers.set(++made, {f, ms}); return made; }, clearTimeout: n => { timers.delete(n); },
    history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
    fetch: where => new Promise((give, fail) => {
      const about = where.slice(5), here = said => give({ok: true, headers: {get: () => "online"}, json: async () => JSON.parse(JSON.stringify(said))});
      if (about === "link") here({state: "online", since: 0}); else waiting.push({about, here, fail});
    })};
  const node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
  page.document = {createElement: tag => new Element(tag), getElementById: node, body: new Element("body"), activeElement: null, querySelector: () => null, querySelectorAll: () => []};
  vm.runInNewContext(code, page, {timeout: 3000});
  timers.clear();  // what the other parts of the page wait for
  const root = node("orders");
  const w = {page, root, timers,
    // A reading: what it asks for is answered when the case says so, and not before.
    async start(force) {
      const mine = {over: page.loadOrders(force)};
      await settle();
      mine.asks = waiting.splice(0);
      assert.deepEqual(mine.asks.map(a => a.about), ["orders"], "asks for the orders first");
      return mine;
    },
    async answer(one, first, then, pairs = 1) {
      for (let n = 0; n < pairs; n++) {
        one.asks.shift().here(first); await settle();
        const [next] = waiting.splice(0); assert.equal(next.about, "streams"); next.here(then); await settle();
        if (n < pairs - 1) one.asks = waiting.splice(0);
      }
      assert.equal(waiting.length, 0, "asks for nothing more"); await one.over;
    },
    async fail(one) { one.asks.shift().fail(new TypeError("made up")); await one.over; await settle(); },
    paid() { const all = root.find(n => n.className.includes("tile") && n.children.length >= 3).map(n => n.children.map(c => c.textContent)), of = name => (all.find(([t]) => t === name) || [])[1]; return [of("已付出"), of("固定价锁定中")]; },
    alert: () => root.children.some(n => n.className.includes("failed")),
    paces: () => [...timers.values()].map(t => t.ms),
    async tick() { const [[n, {f}]] = timers; timers.delete(n); f(); await settle(); const mine = {asks: waiting.splice(0), over: settle()}; assert.equal(mine.asks.length, 1); return mine; }};
  return w;
}
const OPEN = ["0", "0.250001"], OVER = ["0.250001", "0"], LATER = ["待更新", "待更新"];
const is = (w, figures, alert, paces) => assert.deepEqual([w.paid(), w.alert(), w.paces()], [figures, alert, paces]);

const cases = {
  async "in the right order"() {
    const w = open(), a = await w.start(), b = await w.start(true);
    await w.answer(a, orders("Delivered"), money(false)); is(w, OPEN, false, [6000]);
    await w.answer(b, orders("Settled"), money(true)); is(w, OVER, false, [6000]);
  },
  async "one after the other"() {
    const w = open();
    await w.answer(await w.start(), orders("Delivered"), money(false)); is(w, OPEN, false, [6000]);
    await w.answer(await w.tick(), orders("Settled"), money(true)); is(w, OVER, false, [6000]);
    await w.fail(await w.tick()); is(w, OVER, true, [6000]);
    await w.answer(await w.tick(), orders("Settled"), money(true)); is(w, OVER, false, [6000]);
  },
  async "an old answer comes late"() {
    const w = open(), a = await w.start(), b = await w.start(true);
    await w.answer(b, orders("Settled"), money(true)); is(w, OVER, false, [6000]);
    await w.answer(a, orders("Delivered"), money(false)); is(w, OVER, false, [6000]);
  },
  async "an old answer comes late, earlier program"() {
    const w = open(), a = await w.start(), b = await w.start(true), old = {counted: undefined};
    await w.answer(b, orders("Rejected", old), money(false, true)); assert.equal(w.paid()[0], "0.125001");
    await w.answer(a, orders("Delivered", old), money(false, true)); is(w, ["0.125001", "0"], false, [6000]);
  },
  async "an old failure comes late"() {
    const w = open(), a = await w.start(), b = await w.start(true);
    await w.answer(b, orders("Settled"), money(true));
    await w.fail(a); is(w, OVER, false, [6000]);
  },
  async "an old answer comes after a new failure"() {
    const w = open();
    await w.answer(await w.start(), orders("Delivered"), money(false));
    const a = await w.start(), b = await w.start(true);
    await w.fail(b); is(w, OPEN, true, [6000]);
    await w.answer(a, orders("Delivered"), money(false)); is(w, OPEN, true, [6000]);  // the connection is gone since, and the page goes on saying so
    await w.answer(await w.tick(), orders("Settled"), money(true)); is(w, OVER, false, [6000]);
  },
  async "the new one is being updated, an old answer comes late"() {
    const w = open(), a = await w.start(), b = await w.start(true);
    await w.answer(b, orders("Delivered"), money(true), 3); is(w, LATER, false, [1500]);
    await w.answer(a, orders("Delivered"), money(false)); is(w, LATER, false, [1500]);
    await w.answer(await w.tick(), orders("Settled"), money(true)); is(w, OVER, false, [6000]);
  },
  async "the new one is being updated, an old failure comes late"() {
    const w = open(), a = await w.start(), b = await w.start(true);
    await w.answer(b, orders("Delivered"), money(true), 3);
    await w.fail(a); is(w, LATER, false, [1500]);
    await w.answer(await w.tick(), orders("Settled"), money(true)); is(w, OVER, false, [6000]);
  },
  async "the old one was being updated, the new one is right"() {  // one timer, and that of the newest answer
    const w = open(), a = await w.start(), b = await w.start(true);
    await w.answer(a, orders("Delivered"), money(true), 3); is(w, LATER, false, [1500]);
    await w.answer(b, orders("Settled"), money(true)); is(w, OVER, false, [6000]);
  },
  async "asked again before every answer"() {  // each answer that is newer than what is shown is shown, or there would never be one
    const w = open();
    let before = await w.start(true);
    for (let n = 1; n <= 6; n++) {
      const next = await w.start(n % 2 === 0);
      await w.answer(before, orders(n < 4 ? "Delivered" : "Settled"), money(n >= 4)); is(w, n < 4 ? OPEN : OVER, false, [6000]);
      before = next;
    }
  },
  async "a click is not lost with its answer"() {  // it opened a card: the answers are the same, but the page has to be drawn anew
    const w = open(), same = [orders("Settled"), money(true)];
    await w.answer(await w.start(), ...same);
    const drawn = w.page.drawings(), click = await w.start(true), timer = await w.start();
    await w.answer(timer, ...same); assert.equal(w.page.drawings(), drawn + 1);
    await w.answer(click, ...same); await w.answer(await w.tick(), ...same); assert.equal(w.page.drawings(), drawn + 1);
    is(w, OVER, false, [6000]);
  },
  async "nothing is asked for on another page"() {
    const w = open(), a = await w.start(), b = await w.start(true);
    w.root.hidden = true;
    await w.answer(b, orders("Settled"), money(true)); await w.answer(a, orders("Delivered"), money(false)); is(w, OVER, false, []);
  }};
(async () => {
  const said = {};
  for (const [name, one] of Object.entries(cases)) said[name] = await one().then(() => null, error => String(error.message));
  console.log(JSON.stringify(said));
})();
