// Run: node tests/test_orders_read_only.cjs src/peercompute/web
// Node's built-ins only. The page of the buyer's orders when the connection to the test chain is lost and comes back while a reading is under way.
// Every answer comes when a case says so. The answers are made up. One line of JSON goes out: {name of the case: null, or what was wrong}.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8");
const code = [/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(read("hall.js"))[0]).join("\n") + "\n"
  + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n")
  + "\nshowOrder = () => {}; Object.assign(this, {api, loadOrders, checkLink, known: linkKnown, state: () => link});";
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise(r => setImmediate(r)); };

// One order at a fixed price that a program asked for. What it is in the orders, and whether it is over in the sums.
const ONE = "0x" + "1".repeat(64), PRICE = "250001";
const orders = (state, more = {}) => ({total: 1, allowances: [], orders: [{order: ONE, state, amount: PRICE, seller: "0x" + "2".repeat(40), model: "made up", actions: [], counted: true,
  review_in: state === "Delivered" ? 50 : null, outcomes: {confirm: {back: "0"}, reject: {back: "125000"}, refund: {back: PRICE}}, ...more}]});
const money = over => ({offered: true, orders: [], total: 0, gas: null, allowances: [], used: {budget: null, spent: over ? PRICE : "0", held: over ? "0" : PRICE, left: null,
  by_use: {spent: "0", held: "0"}, undecided: "0", open: over ? [] : [ONE]}});
const view = state => ({state, since: 1_800_000_000, address: "0x" + "b".repeat(40), why: null, cache: null, checked: state === "online" ? {at: 1_800_000_100, passed: true, steps: [], orders: {all: 1, open: 0, unknown: 0, new: 0}} : null});

async function open() {
  const nodes = {}, timers = new Map(), waiting = [], asked = [];
  let made = 0, now = "online";
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setInterval: () => 1, addEventListener() {}, location: {hash: "#key=k", pathname: "/", reload() {}},
    setTimeout: (f, ms) => { if (ms) timers.set(++made, {f, ms}); else setImmediate(f); return ms ? made : 0; }, clearTimeout: n => { timers.delete(n); },
    history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}}, show: () => page.loadOrders(true),
    fetch: (where, options) => new Promise((give, fail) => {
      const about = where.slice(5), here = (said, state = now) => give({ok: true, headers: {get: () => state}, json: async () => JSON.parse(JSON.stringify(said))});
      asked.push((options.method || "GET") + " " + about);
      if (about.startsWith("link")) here(view(now)); else waiting.push({about, here, fail: () => fail(new TypeError("made up"))});
    })};
  const node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
  page.document = {createElement: tag => new Element(tag), getElementById: node, body: new Element("body"), activeElement: null, querySelector: () => ({id: "tab-orders"}), querySelectorAll: () => []};
  vm.runInNewContext(code, page, {timeout: 3000});
  await page.known; await settle();
  timers.clear(); asked.length = 0;  // what the other parts of the page wait for
  const root = node("orders"), all = () => root.find(n => n.className.includes("tile") && n.children.length >= 3).map(n => n.children.map(c => c.textContent)), of = name => all().find(([t]) => t === name) || [];
  return {page, root, asked, all,
    cut() { now = "lost"; }, mend() { now = "online"; },  // the program goes on calling it lost until it was checked, which is what `lost` below is for
    waits: () => waiting.map(a => a.about),
    take(about) { const at = waiting.findIndex(a => a.about === about); assert.ok(at >= 0, about + " was not asked for"); return waiting.splice(at, 1)[0]; },
    async say(about, said, state) { this.take(about).here(said, state); await settle(); },
    async start() { page.loadOrders(true); await settle(); },
    async check() { page.checkLink(); await settle(); },
    async tick() { const [[n, {f}]] = timers; timers.delete(n); f(); await settle(); },
    paces: () => [...timers.values()].map(t => t.ms), told: () => [of("已付出")[1], of("固定价锁定中")[1]], hint: () => { const [one, two] = [of("已付出")[2], of("固定价锁定中")[2]]; assert.equal(one, two); return one; },
    async torn() { for (let n = 0; n < 3; n++) { await this.say("orders", orders("Delivered")); await this.say("streams", money(true)); } },
    async lose() { now = "lost"; page.api("fees"); await settle(); await this.say("fees", {}); assert.equal(page.state(), "lost"); asked.length = 0; },  // another question finds it out
    press: name => root.find(n => n.id === name)[0].handlers.click(),
    alert: () => root.children.some(n => n.className.includes("failed")),
    // Read only, with nothing on its way and nothing that will ask by itself.
    async quiet(...so) { await settle(); assert.deepEqual([page.state(), waiting.map(a => a.about), [...timers.values()].map(t => t.ms), asked.filter(a => !a.endsWith(" link"))], ["lost", [], [], so]); }};
}
const OPEN = ["0", "0.250001"], OVER = ["0.250001", "0"], DARK = ["未知", "未知"], LATER = ["待更新", "待更新"], BOTH = ["GET orders", "GET streams"];
const AGAIN = "有订单刚结束，正在重新读取，不是 0", SHUT = "现在只读，金额待核对，不是 0。重新连接并核对后更新";

const cases = {
  async "lost while the orders are read"() {  // the money would have been asked for after the chain is back
    const w = await open();
    await w.start(); w.cut(); await w.say("orders", orders("unknown", {counted: null}));
    assert.deepEqual(w.told(), DARK); await w.quiet("GET orders");
  },
  async "lost while the orders are read, which are all there"() {  // the orders can be told and the money cannot
    const w = await open();
    await w.start(); w.cut(); await w.say("orders", orders("Settled"));
    assert.deepEqual(w.told(), ["未知", "0"]); await w.quiet("GET orders");
  },
  async "asked for while read only, answered when the chain is back"() {
    const w = await open();
    await w.start(); w.cut(); await w.say("orders", orders("unknown")); w.asked.length = 0;
    await w.start(); assert.deepEqual(w.waits(), ["orders", "streams"], "both at once");
    await w.say("orders", orders("Settled"), "lost"); await w.say("streams", money(true), "lost");
    assert.deepEqual(w.told(), OVER); await w.quiet(...BOTH);
  },
  async "an order ends between the two while read only"() {
    for (const [state, over] of [["Delivered", true], ["Settled", false], ["Rejected", false], ["Refunded", false]]) {
      const w = await open();
      await w.start(); w.cut(); await w.say("orders", orders("unknown")); w.asked.length = 0;
      await w.start(); await w.say("streams", money(over), "lost"); await w.say("orders", orders(state), "lost");
      assert.deepEqual([w.told(), w.hint()], [LATER, SHUT]); await w.quiet(...BOTH);
    }
  },
  async "lost while both are read again"() {
    const w = await open();
    await w.start(); await w.say("orders", orders("Delivered")); await w.say("streams", money(true)); assert.deepEqual(w.waits(), ["orders"]);
    w.cut(); await w.say("orders", orders("unknown"));
    assert.deepEqual(w.told(), DARK); await w.quiet("GET orders", "GET streams", "GET orders");
  },
  async "lost with the answer that is not of one moment"() {
    const w = await open();
    await w.start(); await w.say("orders", orders("Delivered")); w.cut(); await w.say("streams", money(true));
    assert.deepEqual(w.told(), LATER); await w.quiet(...BOTH);
  },
  async "a retry that waits ends with the connection"() {
    const w = await open();
    await w.start(); for (let n = 0; n < 3; n++) { await w.say("orders", orders("Delivered")); await w.say("streams", money(true)); }
    assert.deepEqual([w.told(), w.paces()], [LATER, [1500]]);
    w.asked.length = 0; w.cut(); await w.tick(); await w.say("orders", orders("unknown")); await w.quiet("GET orders");
  },
  async "a retry that is cancelled is not promised any more"() {  // the figures stay, the words change at once, and nothing is asked for
    const w = await open();
    await w.start(); await w.torn(); assert.deepEqual([w.told(), w.hint(), w.paces()], [LATER, AGAIN, [1500]]);
    await w.lose(); assert.deepEqual([w.told(), w.hint()], [LATER, SHUT]); await w.quiet();
    w.press("o-ended"); assert.deepEqual([w.told(), w.hint()], [LATER, SHUT], "drawn anew by a click"); await w.quiet();
    w.mend(); await w.quiet(); assert.equal(w.hint(), SHUT, "until it is checked");
    await w.check(); assert.deepEqual([w.told(), w.hint(), w.waits()], [LATER, AGAIN, ["orders"]], "now it is read again");
    await w.say("orders", orders("Settled")); await w.say("streams", money(true));
    assert.deepEqual([w.told(), w.paces()], [OVER, [6000]]); assert.ok(!/待更新|待核对|正在重新读取/.test(w.root.textContent));
    assert.deepEqual(w.asked, ["POST link/check", ...BOTH]);
  },
  async "a check that does not pass leaves the words"() {
    const w = await open();
    await w.start(); await w.torn(); await w.lose(); await w.check();
    assert.deepEqual([w.told(), w.hint(), w.waits(), w.paces(), w.asked], [LATER, SHUT, [], [], ["POST link/check"]]);
  },
  async "with the connection the retry is still announced"() {
    const w = await open();
    await w.start(); await w.torn(); await w.tick(); await w.torn(); assert.deepEqual([w.told(), w.hint(), w.paces()], [LATER, AGAIN, [1500]]);
    await w.tick(); await w.say("orders", orders("Settled")); await w.say("streams", money(true)); assert.deepEqual([w.told(), w.paces()], [OVER, [6000]]);
    const said = w.root.textContent; await w.lose(); assert.equal(w.root.textContent, said, "figures that are told stay as they are");
  },
  async "an order under way is looked at once more"() {
    const w = await open(), so = orders("Funded", {phase: "working"});
    await w.start(); await w.say("orders", so); await w.say("streams", money(false)); assert.deepEqual(w.paces(), [1500]);
    w.asked.length = 0; w.cut(); await w.tick(); await w.say("orders", so);
    assert.deepEqual(w.waits(), ["orders", "streams"]);
    await w.say("streams", money(false)); await w.say("orders", so); await w.quiet("GET orders", ...BOTH);
  },
  async "a failure while read only"() {
    const w = await open();
    await w.start(); w.cut(); await w.say("orders", orders("unknown")); w.asked.length = 0;
    await w.start(); w.take("orders").fail(); await settle(); w.take("streams").fail();
    await w.quiet(...BOTH); assert.equal(w.alert(), true);
  },
  async "connected again, it goes on by itself"() {
    const w = await open();
    await w.start(); w.cut(); await w.say("orders", orders("unknown")); await w.quiet("GET orders"); w.asked.length = 0;
    w.mend(); await w.check(); assert.equal(w.page.state(), "online"); assert.deepEqual(w.waits(), ["orders"], "one after the other as before");
    await w.say("orders", orders("Delivered")); await w.say("streams", money(false)); assert.deepEqual([w.told(), w.paces()], [OPEN, [6000]]);
    await w.tick(); await w.say("orders", orders("Settled")); await w.say("streams", money(true)); assert.deepEqual([w.told(), w.paces()], [OVER, [6000]]);
    assert.deepEqual(w.asked, ["POST link/check", ...BOTH, ...BOTH]);
  },
  async "one from before the check comes first"() {  // it knows less than what is on its way
    for (const fails of [false, true]) {
      const w = await open();
      await w.start(); await w.say("orders", orders("Delivered")); await w.say("streams", money(false)); const told = w.told();
      await w.start(); const late = w.take("orders"); w.page.api("fees"); await settle(); w.cut(); await w.say("fees", {});  // another answer said that it is lost
      assert.equal(w.page.state(), "lost"); w.mend(); await w.check(); assert.deepEqual(w.waits(), ["orders"]); w.asked.length = 0;
      if (fails) late.fail(); else late.here(orders("unknown"), "lost");
      await settle(); assert.deepEqual([w.told(), w.alert(), w.asked, w.paces(), told], [OPEN, false, [], [], OPEN]);
      await w.say("orders", orders("Settled")); await w.say("streams", money(true)); assert.deepEqual([w.told(), w.paces()], [OVER, [6000]]);
    }
  },
  async "one from before the check comes last"() {
    const w = await open();
    await w.start(); w.cut(); await w.say("orders", orders("unknown")); await w.start();
    const [first, second] = [w.take("orders"), w.take("streams")];
    w.mend(); await w.check(); await w.say("orders", orders("Settled")); await w.say("streams", money(true)); w.asked.length = 0;
    first.here(orders("unknown"), "lost"); second.here(money(false), "lost"); await settle();
    assert.deepEqual([w.told(), w.alert(), w.asked, w.paces(), w.page.state()], [OVER, false, [], [6000], "online"]);
  }};
(async () => {
  const said = {};
  for (const [name, one] of Object.entries(cases)) said[name] = await one().then(() => null, error => String(error.message));
  console.log(JSON.stringify(said));
})();
