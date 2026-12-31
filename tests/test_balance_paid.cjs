// Run: node tests/test_balance_paid.cjs src/peercompute/web
// Node's built-ins only. An order at a fixed price is paid while "my orders" is open, and the balance at the top has to follow. The answers are made
// up and come in any order that is wanted here. One line of JSON goes out: {name of the case: null, or what was wrong}.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), hall = read("hall.js");
const code = [/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(hall)[0]).join("\n") + "\n"
  + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n")
  + "\n" + /^const stateTurns = .*$/m.exec(hall)[0] + "\n" + /^async function loadState\(\) \{[\s\S]*?^\}/m.exec(hall)[0]
  + "\nconst bringBack = async () => {}, quoteUnread = () => {}; showOrder = () => {};"
  + "\nObject.assign(this, {api, loadState, loadOrders, checkLink, begun: o => paying.add(o), known: linkKnown, state: () => link});";
const settle = async () => { for (let i = 0; i < 40; i++) await new Promise(r => setImmediate(r)); };
const id = n => "0x" + String(n).repeat(64), order = (n, state, more) => ({order: id(n), state, amount: "180000", seller: "0x" + "2".repeat(40), model: "made up", actions: [], counted: false, review_in: null, deliver_in: null,
  outcomes: {confirm: {back: "0"}, reject: {back: "90000"}, refund: {back: "180000"}}, phase: null, payment: null, ...more});
const PAYING = order(1, "unknown", {phase: "paying"}), PAID = order(1, "Funded", {phase: "working"}), GIVEN = order(1, "Delivered"), REFUSED = order(1, "unpaid", {phase: "failed"});
const UNSURE = order(1, "None", {payment: {state: "unknown", about: "payment", next: "look"}});
const linked = state => ({state, since: 1_800_000_000, address: "0x" + "b".repeat(40), why: null, cache: null, checked: state === "online" ? {at: 1_800_000_100, passed: true, steps: [], orders: {all: 1, open: 0, unknown: 0, new: 0}} : null});

async function open() {
  const nodes = {}, waiting = [], asked = [], told = [], above = [], node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
  let now = "online", tick = null, made = 0;
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setInterval: () => 1, addEventListener() {}, location: {hash: "#key=k", pathname: "/", reload() {}},
    setTimeout: (f, ms) => { if (ms === 1500 || ms === 6000) tick = f; return ++made; }, clearTimeout() {}, history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
    show: async () => { page.loadState().catch(e => told.push(e.message)); page.loadOrders(true); },
    fetch: (where, options) => new Promise((give, fail) => {
      const about = where.slice(5), here = (said, state = now) => { give({ok: true, headers: {get: () => state}, json: async () => JSON.parse(JSON.stringify(said))}); return settle(); };
      asked.push((options.method || "GET") + " " + about);
      if (about.startsWith("link")) here(linked(now)); else waiting.push({about, here, fail: () => { fail(new TypeError("made up")); return settle(); }});
    })};
  page.document = {createElement: tag => new Element(tag), getElementById: node, body: new Element("body"), activeElement: null, querySelector: () => ({id: "tab-orders"}), querySelectorAll: () => []};
  const root = new Element("main"); root.append(node("orders")); node("orders").before = box => { above.push(box); root.prepend(box); };
  vm.runInNewContext(code, page, {timeout: 3000});
  await page.known; await settle();
  const take = about => { const at = waiting.findIndex(w => w.about === about); assert.ok(at >= 0, "asks for " + about); return waiting.splice(at, 1)[0]; };
  const w = {page, told, take, asks: about => asked.filter(a => a === about).length, posts: () => asked.filter(a => !a.startsWith("GET ")), idle: () => assert.deepEqual(waiting.map(x => x.about), []),
    top: () => node("who").textContent.split(" · ")[0].trim(), toast: () => node("toast").textContent, notice: () => root.children.filter(c => c.id === "balance-late").map(c => c.textContent)[0] || null,
    say: (a, balance) => a.here({address: "0x" + "b".repeat(40), balance: String(balance), drafts: [], now: 1}),
    async answer(...orders) { await take("orders").here({orders, total: orders.length, allowances: []}); await take("streams").here({offered: false, orders: [], total: 0, gas: null, allowances: [], used: null}); },
    async start() { page.show(); await settle(); return take("state"); },  // "my orders" is opened, and what it asks for the balance waits
    async tick(...orders) { const f = tick; tick = null; f(); await settle(); await w.answer(...orders); },  // the timer that is there anyway
    async press() { root.children.find(c => c.id === "balance-late").querySelector("button").handlers.click(); await settle(); return take("state"); },
    async cut(last = order(1, "unknown", {payment: UNSURE.payment})) { now = "lost"; const f = tick; f(); await settle(); await take("orders").here({orders: [last], total: 1, allowances: []}, "lost"); while (waiting.length) await waiting.pop().here({offered: false}, "lost"); assert.equal(page.state(), "lost"); },
    async check() { now = "online"; page.checkLink(); await settle(); assert.equal(page.state(), "online"); }};
  return w;
}
const FULL = 5000000, LESS = 4820000, say = n => "余额 " + n + " 模拟 USDC", LATE = "余额待更新", NOTICE = /已付款，不用再付。只是顶部余额还没更新。\|只更新余额/;

const cases = {
  async "it follows, with one reading"() {
    const w = await open(), a = await w.start();
    await w.say(a, FULL); await w.answer(PAYING); assert.equal(w.top(), say("5")); w.idle();
    await w.tick(PAYING); w.idle(); await w.tick(PAID); await w.say(w.take("state"), LESS); assert.equal(w.top(), say("4.82"));
    for (const o of [PAID, PAID, GIVEN, GIVEN]) await w.tick(o);
    w.idle(); assert.deepEqual([w.asks("GET state"), w.posts(), w.told, w.notice()], [2, [], [], null]);
  },
  async "paid before the first look"() {
    const w = await open(); w.page.begun(id(1)); const a = await w.start(); await w.say(a, FULL);
    await w.answer(PAID); await w.say(w.take("state"), LESS); assert.equal(w.top(), say("4.82")); await w.tick(PAID); w.idle();
  },
  async "nothing was paid here"() {
    const w = await open(); await w.say(await w.start(), FULL); await w.answer(GIVEN); await w.tick(GIVEN); w.idle();
    await w.tick(GIVEN, {...PAYING, order: id(3)}); await w.tick(GIVEN, {...REFUSED, order: id(3)}); w.idle(); assert.deepEqual([w.top(), w.asks("GET state")], [say("5"), 1]);
  },
  async "a payment that was not certain"() {
    const w = await open(); await w.say(await w.start(), FULL); await w.answer(UNSURE); await w.tick(UNSURE); w.idle(); assert.equal(w.notice(), null, "nobody can say that it was paid");
    await w.tick(PAID); await w.say(w.take("state"), LESS); assert.equal(w.top(), say("4.82"));
  },
  async "an old balance comes after the new one"() {
    const w = await open(), old = await w.start(); await w.answer(PAYING); await w.tick(PAID);
    await w.say(w.take("state"), LESS); await w.say(old, FULL); assert.deepEqual([w.top(), w.notice()], [say("4.82"), null]);
  },
  async "an old balance comes before the new one"() {
    const w = await open(), old = await w.start(); await w.answer(PAYING); await w.tick(PAID); const a = w.take("state");
    await w.say(old, FULL); assert.equal(w.top(), LATE); await w.say(a, LESS); assert.equal(w.top(), say("4.82"));
  },
  async "it cannot be read: paid all the same"() {
    const w = await open(); await w.say(await w.start(), FULL); await w.answer(PAYING); await w.tick(PAID); assert.equal(w.top(), LATE);
    await w.take("state").fail(); assert.equal(w.top(), LATE); assert.match(w.notice(), NOTICE); assert.deepEqual([w.told, w.toast()], [[], ""]);
    await w.tick(PAID); await w.tick(GIVEN); w.idle();
    await (await w.press()).fail(); assert.match(w.toast(), /余额还是没读到。已付款，不用再付/); assert.match(w.notice(), NOTICE); assert.equal(w.top(), LATE);
    await w.say(await w.press(), LESS); assert.deepEqual([w.top(), w.notice(), w.posts()], [say("4.82"), null, []]);
  },
  async "the next page reads it, too"() {
    const w = await open(); await w.say(await w.start(), FULL); await w.answer(PAYING); await w.tick(PAID); await w.take("state").fail(); assert.match(w.notice(), NOTICE);
    await w.say(await w.start(), LESS); await w.answer(PAID); assert.deepEqual([w.top(), w.notice()], [say("4.82"), null]); w.idle();
  },
  async "a second payment"() {
    const w = await open(), two = {...PAYING, order: id(3)}, paid = {...PAID, order: id(3)}; await w.say(await w.start(), FULL); await w.answer(PAYING, two); await w.tick(PAID, two); const a = w.take("state");
    await w.tick(PAID, paid); const b = w.take("state"); await w.say(a, LESS); assert.equal(w.top(), LATE, "without the second"); await w.say(b, 4640000); assert.equal(w.top(), say("4.64"));
  },
  async "read only: asked for after the check"() {
    const w = await open(); await w.say(await w.start(), FULL); await w.answer(PAYING); const n = w.asks("GET state"); await w.cut(); assert.equal(w.asks("GET state"), n); assert.equal(w.notice(), null);
    await w.check(); await w.say(w.take("state"), FULL); await w.answer(PAID); await w.say(w.take("state"), LESS); assert.deepEqual([w.top(), w.posts()], [say("4.82"), ["POST link/check"]]);
    const y = await open(); await y.say(await y.start(), FULL); await y.answer(PAYING); await y.cut(PAID); y.idle(); assert.deepEqual([y.top(), y.asks("GET state"), y.notice()], ["断开前 Before that: 余额待更新", 1, null]);
    await y.check(); await y.say(y.take("state"), LESS); await y.answer(PAID); y.idle(); assert.equal(y.top(), say("4.82"));
    const x = await open(); await x.say(await x.start(), FULL); await x.answer(GIVEN); await x.tick(order(1, "unknown", {payment: UNSURE.payment})); await x.tick(GIVEN); x.idle(); await x.cut(); await x.check(); await x.say(x.take("state"), FULL); await x.answer(GIVEN); x.idle(); assert.equal(x.top(), say("5"), "nothing was paid meanwhile");
  }};
(async () => {
  const said = {};
  for (const [name, one] of Object.entries(cases)) said[name] = await one().then(() => null, error => String(error.stack));
  console.log(JSON.stringify(said));
})();
