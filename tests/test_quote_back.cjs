// Run: node tests/test_quote_back.cjs src/peercompute/web
// Node's built-ins only. The page was opened anew while there is a quote that was not paid. The answers are made up and come in any order that is
// wanted here. One line of JSON goes out: {name of the case: null, or what was wrong}.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), hall = read("hall.js");
const part = what => { const found = what.exec(hall); assert.ok(found, String(what)); return found[0]; }, whole = name => part(new RegExp("^async function " + name + "\\([\\s\\S]*?^\\}", "m"));
const code = [/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m, /^let replacing = [^;]*;/m].map(part).join("\n") + "\n"
  + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n") + "\n"
  + [whole("getQuote"), whole("dropQuote"), part(/^let quoteDue = [\s\S]*?(?=^\/\/ -- the page -)/m), part(/^const stateTurns = .*$/m), whole("loadState")].join("\n")
  + "\nfunction showQuote() { const root = $('quote'); root.replaceChildren(); el('div', 'panel', 'quote ' + draft.id + ' ' + draft.expires_in, root); }\nasync function refusedDraft(error) { throw error; }"
  + "\nObject.assign(this, {api, loadState, getQuote, dropQuote, checkLink, known: linkKnown, state: () => link});";
const settle = async () => { for (let i = 0; i < 40; i++) await new Promise(r => setImmediate(r)); };
const quote = (id, more) => ({id, state: "quoted", expires_in: 300, held_for: null, ...more}), KEPT = quote("A", {state: "reserved", held_for: 100});
const linked = state => ({state, since: 1_800_000_000, address: "0x" + "b".repeat(40), why: null, cache: null, checked: state === "online" ? {at: 1_800_000_100, passed: true, steps: [], orders: {all: 1, open: 0, unknown: 0, new: 0}} : null});

async function open() {
  const nodes = {}, waiting = [], asked = [], told = [], node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
  let now = "online";
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setInterval: () => 1, clearInterval() {}, addEventListener() {}, location: {hash: "#key=k", pathname: "/", reload() {}},
    setTimeout: () => 1, clearTimeout() {}, history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
    show: () => { page.loadState().catch(e => told.push(e.message)); },
    fetch: (where, options) => new Promise((give, fail) => {
      const about = where.slice(5), here = (said, state = now, ok = true) => { give({ok, headers: {get: () => state}, json: async () => JSON.parse(JSON.stringify(said))}); return settle(); };
      asked.push((options.method || "GET") + " " + about);
      if (about.startsWith("link")) here(linked(now)); else waiting.push({about, here, refuse: error => here({error, message: error}, now, false), fail: () => { fail(new TypeError("made up")); return settle(); }});
    })};
  page.document = {createElement: tag => new Element(tag), getElementById: node, body: new Element("body"), activeElement: null, querySelector: () => ({id: "tab-orders"}), querySelectorAll: () => []};
  vm.runInNewContext(code, page, {timeout: 3000});
  await page.known; await settle(); asked.length = 0;
  const next = about => { assert.deepEqual(waiting.map(w => w.about), [about]); return waiting.pop(); };
  const w = {page, told, waiting, next, asks: () => asked.splice(0), seen: () => node("quote").textContent, toast: () => node("toast").textContent,
    say: (a, ...drafts) => a.here({address: "0x" + "b".repeat(40), balance: "5000000", drafts, now: 1}),
    async tab() { page.show(); await settle(); return next("state"); },
    async back(...drafts) { await w.say(await w.tab(), ...drafts); },  // a page is opened, and the program has these
    async again() { const b = node("quote").querySelector("button"); assert.equal(b.textContent, "重新读取报价"); b.handlers.click(); await settle(); },
    async choose(id) { const done = page.getQuote({node: "n", revision: 1, price: "180000"}).catch(e => told.push(e.message)); await settle(); return Object.assign(waiting.splice(waiting.findIndex(x => x.about === "quotes"), 1)[0], {done, id}); },
    async lose() { now = "lost"; page.api("fees").catch(() => {}); await settle(); await waiting.splice(waiting.findIndex(x => x.about === "fees"), 1)[0].here({}, "lost"); assert.equal(page.state(), "lost"); },
    async check() { now = "online"; page.checkLink(); await settle(); assert.equal(page.state(), "online"); }};
  return w;
}
const UNREAD = /没能读到上次的报价.*重新读取报价/, ENDED = "上次的报价或预留已过期，没有付款。需要时请重新获取报价。";

const cases = {
  async "it comes back, asked anew and once"() {
    const w = await open();
    await w.back(KEPT); assert.equal(w.seen(), ""); await w.next("quotes/A").here({...KEPT, expires_in: 290}); assert.equal(w.seen(), "quote A 290");
    await w.back(KEPT); assert.deepEqual([w.waiting.length, w.asks(), w.told], [0, ["GET state", "GET quotes/A", "GET state"], []]);
  },
  async "nothing to bring back"() {
    const w = await open(); await w.back(); await w.back(KEPT); assert.deepEqual([w.seen(), w.asks()], ["", ["GET state", "GET state"]], "that one is of another window");
  },
  async "an old failure comes late"() {
    const w = await open(), a = await w.tab(), b = await w.tab();
    await w.say(b, KEPT); await w.next("quotes/A").here(KEPT); await a.fail(); assert.deepEqual([w.seen(), w.told], ["quote A 300", []]);
  },
  async "it fails, says so, and the next page brings it"() {
    const w = await open(), a = await w.tab();
    await a.fail(); assert.match(w.seen(), UNREAD); assert.equal(w.told.length, 1);
    await w.back(KEPT); await w.next("quotes/A").here(KEPT); assert.equal(w.seen(), "quote A 300");
    const x = await open(); await x.back(KEPT); await x.next("quotes/A").fail(); assert.match(x.seen(), UNREAD);
    await x.back(KEPT); await x.next("quotes/A").here(KEPT); assert.deepEqual([x.seen(), x.told], ["quote A 300", []]);
  },
  async "tried again by hand"() {
    const w = await open();
    await (await w.tab()).fail(); w.asks(); await w.again(); await w.next("state").fail(); assert.match(w.seen(), UNREAD); assert.match(w.toast(), /连不上本机程序/);
    await w.again(); await w.say(w.next("state"), KEPT); await w.next("quotes/A").fail(); assert.match(w.seen(), UNREAD); assert.match(w.toast(), /还是没能读到/);
    await w.again(); await w.say(w.next("state"), KEPT); await w.next("quotes/A").here(KEPT); assert.equal(w.seen(), "quote A 300"); assert.equal(w.page.document.getElementById("toast").hidden, true);
    assert.deepEqual(w.asks().filter(x => !x.startsWith("GET ")), []);
  },
  async "there was none after all"() {
    const w = await open(); await (await w.tab()).fail(); assert.match(w.seen(), UNREAD); await w.back(); assert.equal(w.seen(), "");
  },
  async "ended, cancelled or paid meanwhile"() {
    for (const [now, words] of [[{expires_in: 0}, ENDED], [{held_for: 0}, ENDED], [{state: "paying"}, ""], [{state: "cancelled"}, ""], [null, ""]]) {
      const w = await open(); await w.back(KEPT); const a = w.next("quotes/A");
      await (now ? a.here({...KEPT, ...now}) : a.refuse("no_draft")); assert.equal(w.seen(), words); w.asks();
      await w.back(KEPT); assert.deepEqual([w.seen(), w.asks()], [words, ["GET state"]]);
    }
    const w = await open(); await w.back(KEPT, quote("B")); await w.next("quotes/A").here({...KEPT, held_for: 0}); await w.next("quotes/B").here(quote("B")); assert.equal(w.seen(), "quote B 300");
  },
  async "something else was chosen meanwhile"() {
    for (const late of ["state", "quotes/A"]) {
      const w = await open(), a = await w.tab();
      let old = a; if (late !== "state") { await w.say(a, KEPT); old = w.next("quotes/A"); }
      const b = await w.choose(); if (late === "state") await w.say(old, KEPT); else await old.here(KEPT);
      assert.deepEqual([w.seen(), w.waiting.length], ["", 0]); await b.here(quote("B")); assert.equal(w.seen(), "quote B 300");
      w.page.dropQuote(true); await settle(); await w.next("quotes/B/cancel").here({}); await w.back(KEPT); assert.deepEqual([w.seen(), w.waiting.length], ["", 0], "cancelled, and the old one does not take its place");
    }
  },
  async "what was chosen is refused"() {
    const w = await open(); await (await w.tab()).fail(); const b = await w.choose(); await b.refuse("made_up"); assert.match(w.seen(), UNREAD);
    await w.back(KEPT); await w.next("quotes/A").here(KEPT); assert.equal(w.seen(), "quote A 300");
  },
  async "read only: nothing is asked, and the check brings it"() {
    const w = await open(); await (await w.tab()).fail(); const a = await w.tab(); await w.lose(); w.asks();
    await w.say(a, KEPT); await w.again(); assert.deepEqual([w.waiting.length, w.asks()], [0, []]);
    await w.check(); await w.say(w.next("state"), KEPT); await w.next("quotes/A").here(KEPT); assert.equal(w.seen(), "quote A 300");
    assert.deepEqual(w.asks().filter(x => !x.startsWith("GET ")), ["POST link/check"]);
  },
  async "from before the check"() {
    const w = await open(); await w.back(KEPT); const old = w.next("quotes/A"); await w.lose(); await w.check(); const b = w.next("state");
    await old.here(KEPT, "lost"); assert.equal(w.seen(), ""); await w.say(b); assert.equal(w.seen(), "");
  }};
(async () => {
  const said = {};
  for (const [name, one] of Object.entries(cases)) said[name] = await one().then(() => null, error => String(error.stack));
  console.log(JSON.stringify(said));
})();
