// Run: node tests/test_streams_overlap.cjs src/peercompute/web
// Node's built-ins only. Two readings of the page of the orders by use are under way at once, of the list or of the answer that is being written,
// and their answers come in any order that is wanted here. The answers are made up. One line of JSON goes out: {name of the case: null, or what was wrong}.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
class Part extends Element { style = {}; get lastElementChild() { return this.children.at(-1); } }
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8");
const code = [/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(read("hall.js"))[0]).join("\n") + "\n"
  + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n")
  + "\nObject.assign(this, {api, loadStreams, loadStreamList, checkLink, known: linkKnown, state: () => link, reads: key => { watching = key; return watch(key); }, follows: () => watching});";
const settle = async () => { for (let i = 0; i < 40; i++) await new Promise(r => setImmediate(r)); };

// One order by use: as long as it is written, delivered, and settled.
const ONE = "0x" + "1".repeat(64), CAP = "802400", ENDS = ["验收并付款", "拒收"], HALT = "停止，只付已写出的部分";
const count = (output, cost) => ({input: 9, output, cost});
const view = (state, more = {}) => {
  const writing = state === "Funded", cost = writing ? "47600" : "223200", seen = count(writing ? 113 : 552, cost);
  return {order: ONE, model: "made up", state, writing, payment: null, counted: seen, reported: seen, confirmed: seen, count_differs: false, cost, cap: CAP, back: "579200", fee: "2232", gas: "1", finish: writing ? null : "complete",
    if_ended_now: writing ? {next: "80000", most: "122800", back_at_least: "679600"} : null, if: {}, budget: null, fee_percent: "1", deliver_in: 50, review_in: state === "Delivered" ? 50 : null, reconnects: 0, answer: "ready", preview: null, trouble: null,
    first_ms: 54, chars_per_s: 127, simulated: true, max_output: 2000, actions: writing ? ["stop"] : state === "Delivered" ? ["confirm", "reject"] : [], ...more};
};
const list = (state, more) => { const v = view(state, more), over = state === "Settled"; return {offered: true, total: 1, gas: null, allowances: [], orders: [v],
  used: {budget: null, spent: over ? v.cost : "0", held: over ? "0" : v.cost, left: null, by_use: {spent: over ? v.cost : "0", held: over ? "0" : v.cost}, undecided: "0"}}; };
const reading = (state, text = "") => ({order: ONE, code: null, trouble: null, blocked_by: null, payment: null, over: state !== "Funded", text: text || "x".repeat(state === "Funded" ? 113 : 552), view: view(state)});
const linked = state => ({state, since: 1_800_000_000, address: "0x" + "b".repeat(40), why: null, cache: null, checked: state === "online" ? {at: 1_800_000_100, passed: true, steps: [], orders: {all: 1, open: 0, unknown: 0, new: 0}} : null});

async function open() {
  const nodes = {}, timers = new Map(), waiting = [], asked = [], thrown = [];
  let made = 0, now = "online";
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setInterval: () => 1, addEventListener() {}, location: {hash: "#key=k", pathname: "/", reload() {}},
    // How long a message stays is of no interest here.
    setTimeout: (f, ms) => { if (ms > 4000) return 0; if (ms) timers.set(++made, {f, ms}); else setImmediate(f); return ms ? made : 0; }, clearTimeout: n => { timers.delete(n); },
    history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}}, loadState: async () => {}, loadMarket: async () => {}, show: () => page.loadStreams(),
    fetch: (where, options) => new Promise((give, fail) => {
      const about = where.slice(5), here = (said, state = now) => give({ok: true, headers: {get: () => state}, json: async () => JSON.parse(JSON.stringify(said))});
      asked.push((options.method || "GET") + " " + about);
      if (about.startsWith("link")) here(linked(now)); else if (about === "pick") here({rows: []}); else waiting.push({about, here, fail: () => fail(new TypeError("made up"))});
    })};
  const node = name => nodes[name] ||= Object.assign(new Part("section"), {id: name});
  page.document = {createElement: tag => new Part(tag), getElementById: node, body: new Part("body"), activeElement: null, querySelector: () => ({id: "tab-streams"}), querySelectorAll: () => []};
  vm.runInNewContext(code, page, {timeout: 3000});
  await page.known; await settle();
  timers.clear(); asked.length = 0;  // what the other parts of the page wait for
  const root = node("s-list"), live = node("s-live"), buttons = where => where.find(n => n.tag === "button" && !n.hidden).map(n => n.textContent).filter(t => [...ENDS, HALT].includes(t));
  const go = f => { f().catch(e => thrown.push(e.message)); return settle(); };
  const one = async f => { const before = waiting.length; await go(f); assert.equal(waiting.length, before + 1); return waiting.pop(); };  // a reading, which is answered when the case says so
  return {page, asked, thrown, root, get toasts() { const said = node("toast").textContent; return [...thrown, ...(said ? [said] : [])]; },
    list: () => one(() => page.loadStreamList()), read: (key = "k1") => one(() => page.reads(key)), come: () => one(() => page.loadStreams()), next: () => { assert.equal(waiting.length, 1); return waiting.pop(); },
    async say(a, said, state) { a.here(said, state); await settle(); }, async fail(a) { a.fail(); await settle(); },
    async tick() { assert.equal(timers.size, 1); const [[n, {f}]] = timers; timers.delete(n); return one(async () => f()); },
    async lose() { now = "lost"; const a = await one(() => page.api("fees")); a.here({}, "lost"); await settle(); assert.equal(page.state(), "lost"); }, async check() { now = "online"; page.checkLink(); await settle(); assert.equal(page.state(), "online"); },
    waits: () => waiting.map(a => a.about), paces: () => [...timers.values()].map(t => t.ms),
    // What the list says of the order, what is spent and still held, and what can be pressed.
    shows() { const pair = name => { const dl = root.find(n => n.tag === "dl")[0], at = dl.children.findIndex(n => n.textContent === name); return dl.children[at + 1].textContent.split(" ")[0]; };
      return [root.find(n => n.className.includes("pill"))[0].textContent, pair("按量订单已花费"), pair("按量未结订单最多还会花"), buttons(root)]; },
    live: () => [live.find(n => n.className.includes("pill"))[0].textContent, live.find(n => n.tag === "pre")[0].textContent.length, live.find(n => n.className.includes("tile") && n.children.length === 3)[2].children[1].textContent, buttons(live)],
    alert: () => root.children.some(n => n.className.includes("failed"))};
}
const WAITS = ["已交付，待你决定", "0", "0.2232", ENDS], PAID = ["已结算", "0.2232", "0", []], WRITES = ["正在接收", 113, "0.0476", [HALT]], READ = ["已收完", 552, "0.2232", []];

const cases = {
  async "the list, in the right order"() {
    const w = await open(), a = await w.list(), b = await w.list();
    await w.say(a, list("Delivered")); assert.deepEqual(w.shows(), WAITS);
    await w.say(b, list("Settled")); assert.deepEqual([w.shows(), w.toasts, w.paces()], [PAID, [], []]);
  },
  async "the list, an old answer comes late"() {
    const w = await open(), a = await w.list(), b = await w.list();
    await w.say(b, list("Settled")); await w.say(a, list("Delivered")); assert.deepEqual([w.shows(), w.toasts], [PAID, []]);
    await w.say(await w.list(), list("Settled")); assert.deepEqual(w.shows(), PAID);
  },
  async "the list, an old failure comes late"() {
    const w = await open(), a = await w.list(), b = await w.list();
    await w.say(b, list("Settled")); await w.fail(a); assert.deepEqual([w.shows(), w.toasts, w.alert()], [PAID, [], false]);
  },
  async "somebody comes back, and that fails late"() {  // the first question of the page, which only has the price of gas
    const w = await open(), a = await w.come();
    await w.say(await w.list(), list("Settled")); await w.fail(a); assert.deepEqual([w.shows(), w.toasts, w.alert()], [PAID, [], false]);
  },
  async "a failure that is the newest is told"() {
    const w = await open();
    await w.say(await w.list(), list("Delivered")); await w.fail(await w.list()); assert.deepEqual([w.shows(), w.toasts.length], [WAITS, 1]);
    const old = await w.list(); await w.fail(await w.come()); assert.equal(w.alert(), true);
    await w.say(old, list("Delivered")); assert.equal(w.alert(), true, "and stays until something newer is read");
    await w.say(await w.come(), list("Settled")); await w.say(w.next(), list("Settled")); assert.deepEqual([w.shows(), w.alert()], [PAID, false]);
  },
  async "the list of an order that somebody else reads goes on by itself"() {  // one timer, and that of the newest answer
    const w = await open(), a = await w.list(), b = await w.list();
    await w.say(a, list("Funded")); assert.deepEqual(w.paces(), [2000]); await w.say(b, list("Funded")); assert.deepEqual(w.paces(), [2000]);
    const c = await w.tick(); await w.say(await w.list(), list("Settled")); await w.say(c, list("Funded")); assert.deepEqual([w.shows(), w.paces()], [PAID, []]);
  },
  async "the list, asked for again before every answer"() {
    const w = await open();
    let before = await w.list();
    for (let n = 1; n <= 5; n++) { const next = await w.list(); await w.say(before, list(n < 3 ? "Delivered" : "Settled")); assert.deepEqual(w.shows(), n < 3 ? WAITS : PAID); before = next; }
  },
  async "the answer, in the right order"() {
    const w = await open(), a = await w.read(), b = await w.read();
    await w.say(a, reading("Funded")); assert.deepEqual([w.live(), w.paces()], [WRITES, [400]]);
    await w.say(b, reading("Funded", "y".repeat(200))); assert.deepEqual([w.live()[1], w.paces()], [200, [400]], "one timer");
    await w.say(await w.tick(), reading("Delivered")); await w.say(w.next(), list("Delivered"));
    assert.deepEqual([w.live(), w.shows(), w.paces(), w.page.follows(), w.toasts], [READ, WAITS, [], null, []]);
  },
  async "the answer is over, an old one comes late"() {
    const w = await open(), a = await w.read(), b = await w.read();
    await w.say(b, reading("Delivered")); await w.say(w.next(), list("Delivered")); await w.say(a, reading("Funded"));
    assert.deepEqual([w.live(), w.shows(), w.paces(), w.waits(), w.toasts], [READ, WAITS, [], [], []]);
  },
  async "the answer is over, an old failure comes late"() {
    const w = await open(), a = await w.read(), b = await w.read();
    await w.say(b, reading("Delivered")); await w.say(w.next(), list("Delivered")); await w.fail(a);
    assert.deepEqual([w.live(), w.paces(), w.waits(), w.toasts], [READ, [], [], []]);
  },
  async "the answer goes on, an old one comes late"() {
    for (const fails of [false, true]) {
      const w = await open(), a = await w.read(), b = await w.read();
      await w.say(b, reading("Funded", "y".repeat(200))); if (fails) await w.fail(a); else await w.say(a, reading("Funded"));
      assert.deepEqual([w.live()[1], w.paces(), w.toasts], [200, [400], []]);
      await w.say(await w.tick(), reading("Delivered")); await w.say(w.next(), list("Delivered")); assert.deepEqual(w.live(), READ);
    }
  },
  async "another question is read by now"() {
    const w = await open(), a = await w.read("k1"), b = await w.read("k2");
    await w.say(a, reading("Delivered")); assert.deepEqual([w.page.follows(), w.waits(), w.paces()], ["k2", [], []]);
    await w.say(b, reading("Funded")); assert.deepEqual([w.live(), w.paces()], [WRITES, [400]]);
  },
  async "the answer, a failure that is the newest is told and tried again"() {
    const w = await open();
    await w.say(await w.read(), reading("Funded")); await w.fail(await w.tick()); assert.deepEqual([w.live(), w.paces(), w.toasts.length], [WRITES, [3000], 1]);
    await w.say(await w.tick(), reading("Delivered")); await w.say(w.next(), list("Delivered")); assert.deepEqual(w.live(), READ);
  },
  async "from before the check of the connection"() {
    for (const fails of [false, true]) {
      const w = await open(), a = await w.list(), b = await w.read();
      await w.lose(); await settle(); for (const about of w.waits()) { assert.match(about, /^streams\/request/); await w.fail(w.next()); }  // it is looked at once more, as before
      w.thrown.length = 0; assert.deepEqual([w.paces(), w.toasts], [[], []]); await w.check(); assert.deepEqual(w.waits(), ["streams"]);
      for (const [old, said] of [[a, list("Delivered")], [b, reading("Funded")]]) if (fails) await w.fail(old); else await w.say(old, said, "lost");
      assert.deepEqual([w.toasts, w.root.find(n => n.id === "stream-" + ONE).length, w.paces(), w.page.state()], [[], 0, [], "online"]);
      assert.deepEqual(w.asked.filter(x => x.startsWith("POST")), ["POST link/check"]);
    }
  }};
(async () => {
  const said = {};
  for (const [name, one] of Object.entries(cases)) said[name] = await one().then(() => null, error => String(error.stack));
  console.log(JSON.stringify(said));
})();
