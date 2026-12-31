// Run by test_orders_snapshot.py: node tests/test_orders_snapshot.cjs src/peercompute/web http://127.0.0.1:port key
// Node's built-ins only. The page of the buyer's orders against the real program. Its questions "orders" and "streams" can be held, so that an
// order ends exactly between the two answers. Lines come in as {first, ends}: what is read first ("orders", "streams", or null for neither: it
// ends before both), and between how many pairs of answers an order ends. "END" goes out when one shall end now, and any line comes back.
// Out goes what the page shows then: {now: {...}, next: {...}}, next after the page has asked once more by itself.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const [, , web, base, key] = process.argv, read = name => fs.readFileSync(path.join(web, name), "utf8");

const lines = [], waiting = [];
require("node:readline").createInterface({input: process.stdin}).on("line", l => waiting.length ? waiting.shift()(l) : lines.push(l)).on("close", () => process.exit(0));
const hear = () => lines.length ? Promise.resolve(lines.shift()) : new Promise(r => waiting.push(r));
const say = said => console.log(typeof said === "string" ? said : JSON.stringify(said));

let plan = null, asked = new Set(), again = null;
const turn = () => new Promise(r => setImmediate(r));
async function ask(where, options) {
  const about = where.slice(5).split("?")[0], mine = plan && ["orders", "streams"].includes(about) ? plan : null;
  asked.add(about);
  const real = () => fetch(base + where, options);
  if (!mine) return real();
  if (!mine.pair) {  // the first of two. A page that asks for both at once has done so before the next turn of the loop
    const pair = mine.pair = {first: null};
    pair.over = new Promise(r => pair.done = r);
    const both = turn().then(turn).then(() => asked.has("orders") && asked.has("streams"));
    pair.order = both.then(b => b && mine.first ? mine.first : mine.first && about);
  }
  const pair = mine.pair, first = await pair.order;
  const end = async () => { if (mine.ends-- > 0) { say("END"); await hear(); } };
  if (first === null) {
    await (pair.before ||= end());
    return finish(real(), mine, pair, about);
  }
  if (about === first) {
    const said = await real();
    await end();
    pair.done();
    return finish(said, mine, pair, about);
  }
  await pair.over;
  return finish(real(), mine, pair, about);
}
async function finish(answer, mine, pair, about) {
  const said = await answer;
  (pair.got ||= new Set()).add(about);
  if (pair.got.size === 2) { mine.pair = null; asked = new Set(); }
  return said;
}

const nodes = {}, page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setTimeout: f => { again = f; return 1; }, clearTimeout() {}, setInterval: () => 1,
  addEventListener() {}, location: {hash: "#key=" + encodeURIComponent(key), pathname: "/", reload() {}}, history: {replaceState() {}},
  sessionStorage: {getItem: () => key, setItem() {}, removeItem() {}}, fetch: ask};
const node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
page.document = {createElement: tag => new Element(tag), getElementById: node, body: new Element("body"), activeElement: null, querySelector: () => null, querySelectorAll: () => []};
const parts = ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read);
vm.runInNewContext([/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(read("hall.js"))[0]).join("\n") + "\n" + parts.join("\n") + "\nshowOrder = () => {}; Object.assign(this, {loadOrders});", page, {timeout: 3000});

const shown = () => {
  const tiles = node("orders").find(n => n.className.includes("tile") && n.children.length >= 3).map(n => n.children.map(c => c.textContent));
  const [list] = node("orders").find(n => n.id === "o-budget");
  if (!list) throw new Error("no figures: " + node("orders").textContent);
  const rows = list.children.map(c => c.textContent), of = name => tiles.find(([title]) => title === name);
  return {paid: of("已付出")[1], locked: of("固定价锁定中")[1], hint: of("已付出")[2], spent: rows[rows.indexOf("计入总额度，已花费") + 1], held: rows[rows.indexOf("计入总额度，未结最多") + 1]};
};
(async () => {
  for (;;) {
    plan = JSON.parse(await hear());
    asked = new Set();
    await page.loadOrders();
    const now = shown();
    plan = null;
    if (!again) throw new Error("the page does not ask again");
    await again();  // by itself, and not forced
    say({now, next: shown()});
  }
})().catch(error => { console.error(error); process.exitCode = 1; process.exit(); });
