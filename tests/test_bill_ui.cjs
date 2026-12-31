// Run: node tests/test_bill_ui.cjs src/peercompute/web
// Node's built-ins only. The page 账单 Bill against made-up answers of the program: what is not known is never a zero, the three sums keep
// their names, the pages belong to one bill, and nothing is sent that has an effect. In a real browser: bill_browser.cjs.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

// -- a made-up history, and the program's answers about it ----------------------------------------------------
const id = n => "0x" + n.toString(16).padStart(64, "0"), sum = list => String(list.reduce((n, v) => n + BigInt(v), 0n)), of = (rows, name) => sum(rows.map(r => r[name]));
function order(n, change = {}) {
  const way = n % 3 ? "market" : "direct", locked = 250_000 + n, fee = way === "market" ? Math.floor(locked / 100) : 0;
  return {order: id(n), contract: "0x" + "c".repeat(40), kind: ["fixed", "staged", "metered"][n % 3], way, seller: "0x" + "d".repeat(40), model: "模拟模型 A", at: 1_800_000_000 - n * 600, at_is: "paid", state: "settled", chain: "Settled",
    locked: String(locked), back: "0", kept: "0", cost: String(locked), seller_net: String(locked - fee), fee: String(fee), at_most: null, why: null, record: "kept", ...change};
}
const none = {locked: null, back: null, kept: null, cost: null, seller_net: null, fee: null};
const SPECIAL = [
  order(1, {state: "open", chain: "Funded", back: null, kept: null, cost: null, seller_net: null, fee: null}),
  order(2, {...none, state: "unknown", chain: "None", why: "maybe_paid", at_most: "320000", at_is: "quote_until"}),
  order(3, {...none, state: "unknown", chain: null, why: "unreadable", record: "unreadable", at: null, at_is: null, model: null, seller: null, way: null, kind: null}),
  order(4, {locked: "0", back: "0", kept: "0", cost: "0", seller_net: "0", fee: "0", state: "unpaid", chain: "None"}),
  order(5, {chain: "Rejected", locked: "9007199254740993", back: "4503599627370497", kept: "0", cost: "4503599627370496", seller_net: "4458563631096792", fee: "45035996273704"}),
  order(6, {chain: "Refunded", back: "100006", kept: "150000", cost: "0", seller_net: "0", fee: "0", record: "missing"}),
  order(7, {model: "<img src=x onerror=document.title='broken'>" + "长".repeat(80)})];
const history = n => [...SPECIAL, ...Array.from({length: Math.max(0, n - SPECIAL.length)}, (_, i) => order(i + 8))].slice(0, n), GAPS = ["missing", "unreadable", "differs"];
function sums(rows) {
  const is = state => rows.filter(r => r.state === state), done = is("settled"), way = w => { const all = done.filter(r => r.way === w); return {orders: all.length, cost: of(all, "cost"), fee: of(all, "fee")}; };
  const unknown = is("unknown"), known = unknown.filter(r => r.at_most != null);
  return {orders: rows.length, settled: {orders: done.length, ...Object.fromEntries(["locked", "back", "kept", "cost", "seller_net", "fee"].map(k => [k, of(done, k)]))}, market: way("market"), direct: way("direct"),
    open: {orders: is("open").length, locked: of(is("open"), "locked")}, unpaid: {orders: is("unpaid").length},
    unknown: {orders: unknown.length, at_most: known.length ? of(known, "at_most") : null, without_amount: unknown.length - known.length}, gaps: rows.filter(r => GAPS.includes(r.record)).length};
}
function answer(rows, query, snapshot = "s1") {
  const q = new URLSearchParams(query), f = {state: q.get("state"), way: q.get("way"), by: q.get("by")}, size = Number(q.get("size"));
  const fits = rows.filter(r => (f.state === "all" || (f.state === "gaps" ? GAPS.includes(r.record) : r.state === f.state)) && (f.way === "all" || r.way === f.way) && (f.by === "all" || (f.by === "fixed") === (r.kind === "fixed")));
  const pages = Math.max(1, Math.ceil(fits.length / size)), number = Math.min(Number(q.get("page")), pages), part = fits.slice((number - 1) * size, number * size);
  return {snapshot, block: 4321, as_of: 1_800_000_100, address: "0x" + "b".repeat(40), filter: f, page: {number, pages, size, from: part.length ? (number - 1) * size + 1 : 0, to: (number - 1) * size + part.length},
    sums: {page: sums(part), filter: sums(fits), all: sums(rows)}, orders: part};
}

// -- a browser of a few lines -------------------------------------------------------------------------------------
class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, dataset: {}, own: "", parentNode: null, className: "", attributes: {}, hidden: false, value: ""}); }
  get classList() { return {contains: name => this.className.split(" ").includes(name), add: name => { this.className += " " + name; }}; }
  get textContent() { return [this.own, ...this.children.map(c => c.textContent ?? c)].filter(Boolean).join("|"); }
  set textContent(text) { this.own = String(text); this.children = []; }
  get childNodes() { return [...this.children]; }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0]; }
  get lastChild() { return this.children.at(-1); }
  get isConnected() { return this === body || Boolean(this.parentNode && this.parentNode.isConnected); }
  #take(nodes) { for (const n of nodes) if (n instanceof Element) { if (n.parentNode) n.remove(); n.parentNode = this; } return nodes; }
  append(...nodes) { this.children.push(...this.#take(nodes)); }
  prepend(...nodes) { this.children.unshift(...this.#take(nodes)); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { this.parentNode.children = this.parentNode.children.filter(n => n !== this); this.parentNode = null; }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  contains(node) { return node === this || this.find(n => n === node).length > 0; }
  closest(what) { return this.classList.contains(what.slice(1)) ? this : this.parentNode && this.parentNode.closest(what); }
  focus() { page.document.activeElement = this; }
  scrollIntoView() {}
  find(test) { return this.children.flatMap(c => c instanceof Element ? [...(test(c) ? [c] : []), ...c.find(test)] : []); }
  // Only what these pages ask for: "tag", ".class", "[data-x]", "[data-x=y]", lists of them, children (:scope>) and one below another.
  querySelectorAll(what) {
    return what.split(",").flatMap(one => one.replace(":scope>", ">").split(" ").reduce((found, step) => found.flatMap(n => {
      const [, child, tag, cls, data, value] = /^(>?)([a-z]*)(?:\.([\w-]+))?(?:\[data-(\w+)(?:="?([^"\]]+)"?)?\])?$/.exec(step);
      return (child ? n.children : n.find(() => true)).filter(e => e instanceof Element && (!tag || e.tag === tag) && (!cls || e.classList.contains(cls)) && (!data || data in e.dataset && (value == null || e.dataset[data] === value)));
    }), [this]));
  }
  querySelector(what) { return this.querySelectorAll(what)[0] || null; }
}
const body = new Element("body"), root = new Element("section"), toasted = new Element("div"), asked = [], shown = [];
root.id = "bill"; toasted.id = "toast"; body.append(root, toasted);
let program = null;
const page = {innerWidth: 1280, document: {createElement: tag => new Element(tag), getElementById: name => body.find(n => n.id === name)[0] || null, querySelectorAll: what => body.querySelectorAll(what), activeElement: body, body},
  location: {hash: "#key=k", pathname: "/"}, sessionStorage: {setItem() {}, getItem: () => "k"}, history: {replaceState() {}}, URLSearchParams, Node: Element, console, addEventListener() {}, setTimeout: () => 1, clearTimeout() {},
  show: name => shown.push(name), fetch: async (where, options) => { asked.push([options.method || "GET", where]); const [ok, said] = await program(where); return {ok, json: async () => JSON.parse(JSON.stringify(said))}; }};

async function main() {
  const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), code = read("bill.js");
  vm.runInNewContext(read("ui.js") + read("payment.js") + code + "\nObject.assign(this, {loadBill, moreInBill});", page, {timeout: 3000});
  for (const word of ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function(", "parseFloat"]) assert.ok(!code.includes(word), word);
  const $ = name => page.document.getElementById(name), rowOf = n => root.find(e => e.dataset.order === id(n))[0], cell = (n, name) => rowOf(n).children.find(c => c.dataset.k.includes(name)).textContent;
  const button = (name, below) => $(below ? "b-pages-below" : "b-pages").find(b => b.dataset.go === name)[0], go = (name, below) => button(name, below).handlers.click();
  const pick = async (name, value) => { const field = $("b-" + name); field.value = value; await field.handlers.change(); };
  const coins = n => { const v = BigInt(n), rest = String(v % 1000000n).padStart(6, "0").replace(/0+$/, ""); return v / 1000000n + (rest ? "." + rest : ""); }, sumOf = (which, name) => root.find(n => n.tag === "tr").find(tr => tr.children[0].textContent.startsWith(name)).children.find(c => c.dataset.of === which).textContent;
  const head = which => root.find(n => n.tag === "th" && n.dataset.of === which)[0].textContent, paid = which => sumOf(which, "你付出|");
  let rows = history(151), snapshots = 0;
  const kept = new Map(), honest = async where => {
    const q = new URL(where, "http://x").searchParams, old = q.get("snapshot"), name = old || "s" + ++snapshots;
    if (old && !kept.has(old)) return [false, {error: "snapshot_over", message: "账单已经更新，请重新载入。"}];
    if (!old) kept.set(name, rows);
    return [true, answer(kept.get(name), q, name)];
  };
  program = honest;

  // -- the first page: three sums with their own names and ranges
  await page.loadBill({page: "1"}, true);
  assert.equal(head("all"), "全部历史|Everything|共 151 单，到区块 4321|all 151, up to block 4321");
  assert.equal(head("filter"), "当前筛选|This filter|没有筛选，同全部历史|no filter: everything");
  assert.equal(head("page"), "本页|This page|只有第 1–25 单|only orders 1–25");
  const s = sums(rows), first25 = sums(rows.slice(0, 25)), both = n => coins(n) + "|" + n;
  assert.equal(paid("all"), both(s.settled.cost) + "|147 单 orders", "the whole number is there too, no digit lost");
  assert.equal(paid("page"), both(first25.settled.cost) + "|21 单 orders");
  assert.equal(sumOf("all", "未结"), "1 单 order|0.250001|250001");
  assert.equal(sumOf("all", "未知"), "2 单 orders|最多 at most|0.32|320000|另 1 单连上限也不知道 more, no upper bound");
  assert.match(root.textContent, /未知\|Unknown\|付没付、付了多少还不能确定。不是 0，也不算已付款。没有算进“你付出”/);
  assert.equal(sumOf("all", "没有付款"), "1 单 order");
  assert.equal(sumOf("all", "本机记录有缺"), "2 单 orders");
  for (const [name, value] of [["锁入", s.settled.locked], ["− 退回", s.settled.back], ["− 在合约里", "150000"], ["= 你付出", s.settled.cost], ["其中卖家净得", s.settled.seller_net], ["其中维护费", s.settled.fee]]) assert.equal(sumOf("all", name), both(value), name);
  assert.equal(sumOf("all", "直连订单"), both(s.direct.cost) + "|" + s.direct.orders + " 单 orders");
  assert.deepEqual([$("b-parts").hidden, $("b-more").attributes["aria-expanded"]], [false, "true"]);
  await $("b-more").handlers.click();
  assert.deepEqual([$("b-parts").hidden, $("b-more").attributes["aria-expanded"]], [true, "false"]);

  // -- the rows: unknown and open are words, never a number
  const amounts = ["锁入", "退回", "卖家净得", "维护费", "你付出"];
  for (const name of amounts) assert.equal(cell(3, name), "未知|unknown", name);
  assert.equal(cell(2, "你付出"), "未知|unknown|最多|at most|0.32|320000");
  assert.match(cell(2, "状态"), /未知 · \|Unknown\|付款已经发出，还不知道有没有成功/);
  assert.match(cell(2, "时间"), /报价到这时为止\|end of the quote/);
  assert.equal(cell(1, "锁入"), "0.250001|250001");
  for (const name of amounts.slice(1)) assert.equal(cell(1, name), "未结|open", name);
  assert.equal(cell(4, "你付出"), "0|0");
  assert.equal(cell(5, "锁入"), "9007199254.740993|9007199254740993");
  assert.equal(cell(6, "退回"), "0.100006|100006|另在合约里等你领取|and kept by the contract|0.15|150000");
  assert.match(cell(6, "状态"), /已退款.*本机没有这一单的记录/);
  assert.equal(cell(3, "时间"), "未知|unknown");
  assert.match(cell(3, "订单"), /渠道未知，计价未知/);
  assert.doesNotMatch(root.textContent, /null|undefined|NaN/);
  assert.equal(cell(9, "维护费"), "0|0|直连不收|direct: none");
  assert.ok(rowOf(7).textContent.includes("<img src=x") && !root.find(n => n.tag === "img").length, "a name is text");

  // -- every page of one bill, while a new order arrives: each order once, none left out
  const here = () => root.find(n => n.dataset.order).map(n => n.dataset.order), seen = here();
  rows = [order(900), ...rows];
  while (button("next").getAttribute("aria-disabled") === "false") { await go("next"); seen.push(...here()); }
  assert.deepEqual([seen.length, new Set(seen).size, seen.includes(id(900))], [151, 151, false]);
  assert.match($("b-where").textContent, /第 7 \/ 7 页，第 151–151 单，共 151 单\|Page 7 of 7, orders 151–151 of 151/);
  assert.equal($("b-where").attributes.role, "status");
  const before = asked.length;
  await go("next"); await go("last");
  assert.equal(asked.length, before, "nothing after the last page");
  await go("first", true);
  assert.equal(page.document.activeElement, button("first"), "the keyboard goes up with the page");

  // -- the filter starts at page 1 of the same bill, and its sum names it
  await go("next");
  await pick("state", "unknown");
  assert.match(asked.at(-1)[1], /state=unknown.*page=1&snapshot=s1$/);
  assert.equal(head("filter"), "当前筛选|This filter|未知，共 2 单|Unknown, 2 in all");
  for (const name of ["你付出|", "未结", "锁入", "= 你付出", "其中卖家净得", "其中维护费", "市场订单"]) assert.equal(sumOf("filter", name), "没有 none", "no zero next to orders that are unknown: " + name);
  assert.ok($("b-parts").hidden, "stays folded");
  assert.match(sumOf("filter", "未知"), /^2 单 orders/);
  assert.equal(here().length, 2);
  await pick("way", "direct"); await pick("state", "unpaid");
  assert.match($("b-where").textContent, /没有订单.*no orders/);
  assert.match($("b-list").textContent, /这里没有订单/);
  assert.match(head("page"), /没有订单\|no orders/);
  await pick("state", "all"); await pick("way", "all");

  // -- load again: a new bill with the new order
  await $("b-again").handlers.click();
  assert.doesNotMatch(asked.at(-1)[1], /snapshot/);
  assert.match(head("all"), /共 152 单/);
  assert.equal(here()[0], id(900));

  // -- the program forgot the bill: what is shown stays, the fields say what is shown, and only the button begins a new one
  kept.clear();
  await pick("state", "open");
  const box = () => root.children.find(n => n.classList.contains("failed"));
  assert.match(box().textContent, /账单已经更新，请重新载入。 This bill was replaced.*重新载入 Load again/);
  assert.deepEqual([$("b-state").value, here()[0]], ["all", id(900)]);
  await box().find(n => n.tag === "button")[0].handlers.click();
  assert.equal(box(), undefined);
  assert.equal($("b-state").value, "open");
  assert.deepEqual(here(), [id(1)]);
  await pick("state", "all");

  // -- the chain is silent: no half bill, no zero, and the next step is not taken from the question that failed
  program = async () => [false, {error: "unreachable", message: "连不上测试链。"}];
  const figures = [paid("all"), $("b-where").textContent];
  await pick("state", "open");
  assert.match(box().textContent, /连不上测试链。.*says nothing about any payment.*再试一次 Try again/);
  assert.deepEqual([paid("all"), $("b-where").textContent, $("b-state").value], [...figures, "all"]);
  program = honest;
  await go("next");
  assert.match(asked.at(-1)[1], /state=all.*page=2&snapshot=/);
  assert.equal(box(), undefined);

  // -- answers that come in another order than they were asked: the last question counts
  let late;
  program = where => /state=open/.test(where) ? new Promise(done => { late = async () => done(await honest(where)); }) : honest(where);
  const first = pick("state", "open");
  await pick("state", "unknown");
  await late(); await first;
  assert.equal($("b-state").value, "unknown");
  assert.match(head("filter"), /未知，共 2 单/);
  program = honest;

  // -- numbers of orders at the edges
  for (const [n, size, pages, last] of [[0, 25, 1, "没有订单"], [1, 25, 1, "第 1–1 单"], [50, 50, 1, "第 1–50 单"], [51, 50, 2, "第 51–51 单"], [100, 100, 1, "第 1–100 单"], [101, 100, 2, "第 101–101 单"]]) {
    rows = history(n);
    await page.loadBill({state: "all", way: "all", by: "all", size: String(size), page: "1"}, true);
    await go("last");
    assert.ok($("b-where").textContent.includes("第 " + pages + " / " + pages + " 页，" + last), n + ": " + $("b-where").textContent);
  }

  // -- orders of another wallet are named, and are in no sum
  assert.ok($("b-others").hidden);
  program = async where => { const [ok, said] = await honest(where); return [ok, {...said, other_wallets: 3}]; };
  await page.loadBill({page: "1"}, true);
  assert.ok(!$("b-others").hidden);
  assert.match($("b-others").textContent, /另有 3 单属于别的钱包地址，不在这份账单里.*in none of its sums/);
  assert.match(head("all"), /共 101 单/);
  program = honest;

  // -- below the shortened lists: how many of how many, and the way to all of them
  const below = new Element("div");
  await page.moreInBill(below, 100, 151).find(n => n.tag === "button")[0].handlers.click();
  assert.match(below.textContent, /只显示最近 100 单，本机记录共 151 单.*newest 100 of 151 orders/);
  assert.deepEqual(shown, ["bill"]);
  page.moreInBill(below, 50, undefined);
  assert.match(below.textContent, /只显示最近 50 单。更早的在账单里/);
  assert.ok(asked.every(([method, where]) => method === "GET" && where.startsWith("/api/bill?")), "the page only reads");
  console.log("ok");
}
if (require.main === module) main().catch(error => { console.error(error); process.exit(1); });
else module.exports = {history, answer, Element};  // for test_offline_ui.cjs, and for a look at the page without a program
