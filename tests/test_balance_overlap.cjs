// Run: node tests/test_balance_overlap.cjs src/peercompute/web
// Node's built-ins only. The balance at the top of the page is asked for twice at once, and the answers come in any order that is wanted here, also
// around a lost connection. The answers are made up. One line of JSON goes out: {name of the case: null, or what was wrong}.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), hall = read("hall.js");
const code = [/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(hall)[0]).join("\n") + "\n"
  + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n")
  + "\n" + /(?:^const stateTurns = .*\n)?^async function loadState\(\) \{[\s\S]*?^\}/m.exec(hall)[0]
  + "\nconst bringBack = async () => {}, quoteUnread = () => {};"  // see test_quote_back.cjs
  + "\nObject.assign(this, {api, loadState, checkLink, known: linkKnown, state: () => link});";
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise(r => setImmediate(r)); };
const has = balance => ({address: "0x" + "b".repeat(40), balance, drafts: [], now: 1});
const linked = state => ({state, since: 1_800_000_000, address: "0x" + "b".repeat(40), why: null, cache: null, checked: state === "online" ? {at: 1_800_000_100, passed: true, steps: [], orders: {all: 1, open: 0, unknown: 0, new: 0}} : null});

async function open() {
  const nodes = {}, waiting = [], asked = [], told = [];
  let now = "online", silent = false;
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setInterval: () => 1, addEventListener() {}, location: {hash: "#key=k", pathname: "/", reload() {}},
    setTimeout: () => 1, clearTimeout() {}, history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
    show: () => { page.loadState().catch(e => told.push(e.message)); },  // the page that is open asks anew after a check
    fetch: (where, options) => new Promise((give, fail) => {
      const about = where.slice(5), here = (said, state = now) => give({ok: true, headers: {get: () => state}, json: async () => JSON.parse(JSON.stringify(said))});
      asked.push((options.method || "GET") + " " + about);
      if (about.startsWith("link")) { if (!silent) here(linked(now)); } else waiting.push({about, here, refuse: message => give({ok: false, headers: {get: () => now}, json: async () => ({error: "made_up", message})}), fail: () => fail(new TypeError("made up"))});
    })};
  const node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
  page.document = {createElement: tag => new Element(tag), getElementById: node, body: new Element("body"), activeElement: null, querySelector: () => ({id: "tab-orders"}), querySelectorAll: () => []};
  vm.runInNewContext(code, page, {timeout: 3000});
  await page.known; await settle(); asked.length = 0;
  const next = () => { assert.equal(waiting.length, 1); return waiting.pop(); };
  return {page, asked, told, next, silence() { silent = true; }, top: () => node("who").textContent.split(" · ")[0],
    async ask() { const back = page.loadState().catch(e => { told.push(e.message); return "failed"; }); await settle(); return Object.assign(next(), {back}); },
    async say(a, balance, state) { a.here(has(balance), state); await settle(); }, async fail(a) { a.fail(); await settle(); },
    async lose(answered = true) { now = "lost"; silent = !answered; page.api("fees").catch(() => {}); await settle(); next().here({}, "lost"); await settle(); assert.equal(page.state(), "lost"); },
    async check() { now = "online"; silent = false; page.checkLink(); await settle(); assert.equal(page.state(), "online"); return next(); }};
}
const FULL = "5000000", LOCKED = "4197600", BACK = "4776800", say = n => "余额 " + n + " 模拟 USDC", BEFORE = "断开前 Before that: ";

const cases = {
  async "in the right order"() {
    const w = await open(), a = await w.ask(), b = await w.ask();
    await w.say(a, FULL); assert.equal(w.top(), say("5")); await w.say(b, LOCKED); assert.equal(w.top(), say("4.1976"));
    await w.say(await w.ask(), BACK); assert.deepEqual([w.top(), w.told], [say("4.7768"), []]);
  },
  async "paid, an old balance comes late"() {
    const w = await open(), a = await w.ask(), b = await w.ask();
    await w.say(b, LOCKED); await w.say(a, FULL); assert.deepEqual([w.top(), w.told], [say("4.1976"), []]);
    assert.equal((await a.back).balance, FULL, "who asked still gets the answer");
    await w.say(await w.ask(), BACK); assert.equal(w.top(), say("4.7768"));
  },
  async "given back, an old balance comes late"() {
    const w = await open(), a = await w.ask(), b = await w.ask();
    await w.say(b, BACK); await w.say(a, LOCKED); assert.deepEqual([w.top(), w.told], [say("4.7768"), []]);
  },
  async "an old failure comes late"() {
    const w = await open(), a = await w.ask(), b = await w.ask();
    await w.say(b, LOCKED); await w.fail(a); assert.deepEqual([w.top(), w.told, await a.back], [say("4.1976"), [], null]);
  },
  async "a failure that is the newest is told"() {
    const w = await open();
    await w.say(await w.ask(), FULL); await w.fail(await w.ask()); assert.deepEqual([w.top(), w.told.length], [say("5"), 1]);
    const a = await w.ask(), b = await w.ask(); await w.fail(b); await w.say(a, LOCKED); assert.deepEqual([w.top(), w.told.length], [say("4.1976"), 2], "it is newer than what is shown");
  },
  async "both fail, and the later one is told"() {
    const w = await open(), a = await w.ask(), b = await w.ask();
    b.refuse("later"); await settle(); await w.fail(a); assert.deepEqual([w.told, await a.back], [["later"], null]);
    await w.fail(await w.ask()); assert.equal(w.told.length, 2, "the next one is told again");
    const c = await w.ask(), d = await w.ask(), e = await w.ask(); e.refuse("last"); await settle(); await w.say(d, LOCKED); await w.fail(c); assert.deepEqual([w.top(), w.told.length], [say("4.1976"), 3]);
  },
  async "asked again before every answer"() {
    const w = await open();
    let before = await w.ask();
    for (let n = 1; n <= 5; n++) { const next = await w.ask(); await w.say(before, String(5000000 - n * 100000)); assert.equal(w.top(), say(String((50 - n) / 10))); before = next; }
  },
  async "lost meanwhile: it is from before that at once"() {
    const w = await open();
    await w.say(await w.ask(), FULL); const a = await w.ask(); await w.lose(false); assert.equal(w.top(), BEFORE + say("5"));
    await w.say(a, LOCKED, "online"); assert.equal(w.top(), BEFORE + say("4.1976")); assert.equal(w.page.state(), "lost");
    assert.deepEqual(w.asked.filter(x => x.startsWith("POST")), []);
  },
  async "from before the check, first or last"() {
    for (const fails of [false, true]) for (const first of [true, false]) {
      const w = await open();
      await w.say(await w.ask(), FULL); const a = await w.ask(); await w.lose(); const b = await w.check(), told = w.top();
      const old = () => fails ? w.fail(a) : w.say(a, FULL, "lost");
      if (first) { await old(); assert.equal(w.top(), told); }
      await w.say(b, LOCKED); if (!first) await old();
      assert.deepEqual([w.top(), w.told, w.page.state(), w.asked.filter(x => x.startsWith("POST"))], [say("4.1976"), [], "online", ["POST link/check"]]);
    }
  }};
(async () => {
  const said = {};
  for (const [name, one] of Object.entries(cases)) said[name] = await one().then(() => null, error => String(error.stack));
  console.log(JSON.stringify(said));
})();
