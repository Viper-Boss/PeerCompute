// Run: node tests/test_statement_ui.cjs src/peercompute/web
// Node's built-ins only. Where the money of one order is, against made-up answers of the program: what is not known is never a zero, nothing
// counts as checked after the link was lost, and looking at it sends nothing and asks nothing by itself. In a real browser: statement_browser.cjs.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), TABS = ["market", "orders", "streams", "bill", "fees", "checks"];

// -- made-up answers -----------------------------------------------------------------------------------------------------
const id = n => "0x" + n.toString(16).padStart(64, "0"), tx = n => "0x" + n.toString(16).padStart(64, "f");
const NAMES = ["authorised", "allowance_left", "locked", "back", "seller_net", "fee", "in_escrow"], CHECKS = ["permitted", "paid_in", "rules", "paid_out", "whole", "contract", "bill"];
const checks = (...ends) => CHECKS.map((name, i) => ({name, ok: i in ends ? ends[i] : true}));
const amounts = (...values) => Object.fromEntries(NAMES.map((name, i) => [name, values[i] ?? null]));
const event = (name, n, parts, from = null, to = null) => ({event: name, block: 10 + n, at: 1_800_000_000 + n, tx: tx(n), parts, from, to});
const said = (verdict, change = {}) => ({order: id(1), verdict, why: null, live: true, state: "settled", chain: "Settled", kind: "fixed", way: "market", model: "模拟模型 A", seller: "0x" + "d".repeat(40), contract: "0x" + "c".repeat(40),
  block: 4321, as_of: 1_800_000_100, fee_bps: 100, at_most: null, gross: "250199", amounts: amounts("250199", "0", "250199", "0", "247698", "2501", "0"), waiting: {buyer: "0", seller: "0", maintenance: "0"},
  checks: checks(), events: [event("Approval", 1, [["allowed", "250199"]]), event("Funded", 2, [["locked", "250199"]]), event("Transfer", 2, [["moved", "250199"]], "buyer", "escrow"), event("Closed", 3, [["to_buyer", "0"], ["to_seller", "247698"]])], record: "kept", ...change});
const UNKNOWN = {state: "unknown", chain: "None", gross: null, amounts: amounts(), waiting: null, checks: [], events: []};
const OPEN = said("open", {state: "open", chain: "Funded", gross: null, amounts: amounts("250199", "0", "250199", null, null, null, "250199"), waiting: null});
const UNPAID = said("unpaid", {state: "unpaid", chain: "None", gross: null, amounts: amounts("8000", "8000", "0", "0", "0", "0", "0"), waiting: null, checks: [], events: []});
const KEPT = said("unverified", {live: false, why: "offline", gross: null, fee_bps: null, waiting: null, checks: [], events: [], amounts: amounts(null, null, "250199", "0", "247698", "2501", null)});

// -- a browser of a few lines ------------------------------------------------------------------------------------------------
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(done => setImmediate(done)); };
class Part extends Element {
  constructor(tag, page) { super(tag); this.page = page; }
  focus() { this.page.document.activeElement = this; }
  get tagName() { return this.tag.toUpperCase(); }
  get firstChild() { return this.children[0]; }
  get lastElementChild() { return this.children.at(-1); }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n.tag === "body"; }
  after(node) { const all = this.parentNode.children; if (node.parentNode) node.remove(); all.splice(all.indexOf(this) + 1, 0, node); node.parentNode = this.parentNode; }
  closest(what) { return (what === "[id]" ? this.id : what === "[data-row]" ? this.dataset.row : super.closest(what)) ? this : this.parentNode && this.parentNode.closest(what); }
  replaceChildren(...nodes) { for (const n of this.children) if (n instanceof Element) n.parentNode = null; super.replaceChildren(...nodes); }
  querySelectorAll(what) { return what === "[aria-expanded]" ? this.find(n => "aria-expanded" in n.attributes) : super.querySelectorAll(/^[A-Z]+$/.test(what) ? what.toLowerCase() : what); }
  get classList() {
    const node = this, list = super.classList;
    return {...list, toggle: (name, on) => { node.className = [...node.className.split(" ").filter(c => c && c !== name), ...(on ? [name] : [])].join(" "); }};
  }
}
async function open(first = "online") {
  const w = {asked: [], timers: [], state: first, answers: {}, orders: [], streams: [], shown: []};
  const view = () => ({state: w.state, since: 1_800_000_050, address: "0x" + "b".repeat(40), why: null, cache: null, records: 5, other_caches: 0, damaged_caches: 0, checked: null});
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setTimeout: act => { w.timers.push(act); return w.timers.length; }, clearTimeout() {}, setInterval: () => 1, addEventListener() {}, navigator: {clipboard: {writeText: async text => { w.copied = text; }}},
    location: {hash: "#key=k", pathname: "/", reload() {}}, history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}}, crypto: {randomUUID: () => "u"},
    fetch: async (where, options) => {
      const about = where.slice(5).split("?")[0];
      w.asked.push((options.method || "GET") + " " + about);
      const order = /^orders\/(0x\w+)\/money$/.exec(about), found = about === "link" ? view() : about === "link/check" ? (w.state = "online", view()) : order ? w.answers[order[1]] : about === "orders" ? {orders: w.orders, total: w.orders.length, allowances: []}
        : about === "streams" ? {offered: true, orders: w.streams, total: w.streams.length, used: {spent: "0", held: "0"}, allowances: [], gas: null} : assert.fail("nobody asks for " + about);
      const text = await (typeof found === "function" ? found() : found);
      return {ok: !text.error, headers: {get: () => w.state}, json: async () => JSON.parse(JSON.stringify(text))};
    }};
  const part = (tag, name) => Object.assign(new Part(tag, page), {id: name}), body = part("body", ""), tabs = TABS.map(name => part("button", "tab-" + name)), main = part("main", "main");
  main.append(...["orders", "streams", "s-list", "bill-rows"].map(name => part("section", name)));
  body.append(part("span", "who"), ...tabs, part("div", "link"), main, part("div", "toast"));
  let active = body;
  page.document = {createElement: tag => new Part(tag, page), getElementById: name => body.find(n => n.id === name)[0] || null, body,
    // taking a node out of the page takes the keyboard from it, as in a real browser
    get activeElement() { return active.isConnected ? active : body; }, set activeElement(node) { active = node; },
    querySelector: what => what.startsWith("nav") ? tabs.find(t => t.attributes["aria-selected"] === "true") : body.querySelector(what),
    querySelectorAll: what => what.startsWith("nav") ? tabs : /^(\[data-|\.)/.test(what) ? body.querySelectorAll(what) : []};
  tabs[1].setAttribute("aria-selected", "true");
  page.show = async name => { w.shown.push(name); if (name === "orders") await page.loadOrders(true); };
  vm.runInNewContext("let rows = [], open = new Set(), openCases = new Set();\n" + /^const DONE = [^;]*;/m.exec(read("hall.js"))[0] + "\n" + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n")
    + "\nObject.assign(this, {loadOrders, showStreamList, billList, moneyOpen, linkHeard: state => linkHeard(state), checkLink, known: linkKnown, showCase() {}});", page, {timeout: 3000});
  await page.known;
  const $ = page.document.getElementById;
  return Object.assign(w, {page, $, body, money: () => w.asked.filter(a => a.endsWith("/money")).length, box: (n, place = "bill") => $("money-" + place + "-" + id(n)),
    toggle: (n, place = "bill") => body.find(b => b.attributes["aria-controls"] === "money-" + place + "-" + id(n))[0],
    /** One row of the bill, and its statement opened with this answer. */
    async look(answer, n = 1, change = {}) {
      w.answers[id(n)] = answer;
      w.bill([row(n, change)]);
      await w.toggle(n).handlers.click(); await settle();
      return w.box(n);
    },
    bill: orders => page.billList($("bill-rows"), orders)});
}
const row = (n, change = {}) => ({order: id(n), contract: "0x" + "c".repeat(40), kind: "fixed", way: "market", seller: "0x" + "d".repeat(40), model: "模拟模型 A", at: 1_800_000_000, at_is: "paid", state: "settled", chain: "Settled",
  locked: "250199", back: "0", kept: "0", cost: "250199", seller_net: "247698", fee: "2501", at_most: null, why: null, record: "kept", ...change});
const figure = (box, name) => { const dd = box.find(n => n.dataset.part === name)[0]; return dd && dd.textContent; };
const pill = box => box.find(n => n.classList.contains("pill"))[0].textContent, text = (box, cls) => box.find(n => n.classList.contains(cls)).map(n => n.textContent).join("\n");
const MONEY = ["locked", "back", "seller_net", "fee", "in_escrow"], UNSURE = "待核实|to be verified";
/** No figure at all: not in the list, not in the equation, and no digit that could be taken for an amount. */
function noFigures(box, but = "") {
  for (const name of MONEY) assert.equal(figure(box, name), UNSURE, name);
  assert.doesNotMatch(text(box, "money-equation"), /\d/);
  assert.doesNotMatch(box.textContent.replace(but, ""), /\d\.\d{6}|\|0\|/);
}
const advice = box => assert.match(box.textContent, /不要重新下单，也不要再付款。\|Look up this order\. Do not order again and do not pay again\./);

async function main() {
  // -- checked: every amount with six places and as a whole number, the equation, the steps and the events
  let w = await open(), box = await w.look(said("agrees"));
  assert.equal(pill(box), "已核对 · |Checked");
  assert.deepEqual(MONEY.map(name => figure(box, name)), ["0.250199|250199", "0.000000|0", "0.247698|247698", "0.002501|2501", "0.000000|0"]);
  assert.match(text(box, "money-numbers").replaceAll("|", "").replace(/ +/g, " "), /^0\.250199 − 0\.000000 − 0\.247698 − 0\.002501 = 0\.000000 $/);
  assert.match(text(box, "money-units").replaceAll("|", "").replace(/ +/g, " "), /^250199 − 0 − 247698 − 2501 = 0 $/);
  assert.match(text(box, "money-words"), /锁款 − 已退 − 卖家净收 − 维护费 = 剩余托管\|Locked − returned − seller's net − maintenance = still in escrow/);
  assert.match(box.textContent, /1% × 成交 0\.250199，向下取整\|1% of 0\.250199 sold, rounded down/);
  assert.match(text(box, "money-as-of"), /^截至区块 4321，.*\|Up to block 4321$/);
  assert.equal(figure(box, "authorised"), "0.250199|250199");
  assert.match(box.textContent, /授权：不是付款，不在等式里\|Allowance: not a payment, not in the equation/);
  assert.match(box.textContent, /现在的授权余额\|Allowance left now\|整个钱包给这个合约的，不只是这一单的\|Of the whole wallet for this contract, not of this order\|0\.000000\|0/);
  assert.doesNotMatch(box.textContent, /待核实|null|undefined|NaN/);
  assert.match(text(box, "money-checks"), /核对 7 项，全部通过\|7 checks, all passed/);
  assert.equal(box.find(n => n.dataset.ok === "true").length, 7);
  assert.deepEqual(box.find(n => n.tag === "details").map(d => Boolean(d.open)), [false, false], "folded until somebody wants to see it");
  assert.deepEqual(box.find(n => n.dataset.event).map(n => n.dataset.event), ["Approval", "Funded", "Transfer", "Closed"]);
  assert.match(text(box, "money-events"), /币转账\|Coin moved\|你 → 合约\|you → contract\|转账\|moved\|0\.250199\|250199\|区块 block 12/);
  await box.find(n => n.tag === "button" && n.textContent === "复制 Copy")[2].handlers.click();
  assert.equal(w.copied, tx(2));

  // -- both languages wherever there are words, and the names that a screen reader needs
  for (const node of box.find(n => n.classList.contains("two"))) assert.ok(node.children.length === 2 && node.children[1].lang === "en" && node.children.every(c => c.textContent), node.textContent);
  assert.equal(box.attributes["aria-label"], "这一单的钱在哪里 Where the money of this order is");
  assert.equal(box.children[1].attributes.role, "status");
  const toggle = w.toggle(1);
  assert.deepEqual([toggle.textContent, toggle.attributes["aria-expanded"], toggle.attributes["aria-controls"], box.id], ["对账 Reconcile", "true", box.id, "money-bill-" + id(1)]);
  assert.match(toggle.attributes["aria-label"], /^对账 Reconcile 0x0000…0001$/);
  assert.deepEqual(box.find(n => n.tag === "button").map(b => b.textContent).filter(t => t !== "复制 Copy"), ["再核对一次（只读） Check again (read only)"], "nothing to pay, sign or collect");
  assert.deepEqual([box.parentNode.tag, box.parentNode.colSpan, box.parentNode.parentNode.className], ["td", 8, "money-line"]);

  // -- it is closed again, and asks anew when it is opened again
  await toggle.handlers.click();
  assert.deepEqual([w.box(1), toggle.attributes["aria-expanded"], w.body.find(n => n.className === "money-line").length], [null, "false", 0]);
  await toggle.handlers.click(); await settle();
  assert.equal(w.money(), 2);

  // -- half back, direct, more than 2**53, and what a payment that failed leaves in the contract
  box = await (w = await open()).look(said("agrees", {chain: "Rejected", way: "direct", fee_bps: 0, gross: "4503599627370496", amounts: amounts("9007199254740993", "0", "9007199254740993", "4503599627370497", "4503599627370496", "0", "0")}));
  assert.deepEqual(MONEY.map(name => figure(box, name)), ["9007199254.740993|9007199254740993", "4503599627.370497|4503599627370497", "4503599627.370496|4503599627370496", "0.000000|0", "0.000000|0"], "no digit lost");
  assert.match(box.textContent, /维护费\|Maintenance\|直连不收\|direct: none/);
  box = await (w = await open()).look(said("agrees", {chain: "Refunded", gross: "0", amounts: amounts("900000", "0", "250199", "0", "0", "0", "250199"), waiting: {buyer: "250199", seller: "0", maintenance: "0"}}));
  assert.equal(figure(box, "in_escrow"), "0.250199|250199");
  assert.match(box.textContent, /没能转出，由合约留着：.*你的 0\.250199 模拟 USDC\|yours/);
  assert.match(box.textContent, /没有成交，不收\|nothing was sold, so none/);
  assert.match(box.textContent, /比这一单多/);

  box = await (w = await open()).look(said("agrees", {amounts: amounts(String(2n ** 256n - 1n), String(2n ** 256n - 1n), "250199", "0", "247698", "2501", "0")}));
  assert.deepEqual(["authorised", "allowance_left"].map(name => figure(box, name)), ["不限额|no limit", "不限额|no limit"]);

  // -- open: words, and no zero for what was not divided yet
  box = await (w = await open()).look(OPEN);
  assert.equal(pill(box), "未结 · |Open");
  assert.deepEqual(MONEY.map(name => figure(box, name)), ["0.250199|250199", "未结|open", "未结|open", "未结|open", "0.250199|250199"]);
  assert.match(text(box, "money-units").replaceAll("|", ""), /250199 +− 未结 +− 未结 +− 未结 += 250199/);

  // -- certainly not paid: zeros, and an allowance that is still there is no payment
  box = await (w = await open()).look(UNPAID);
  assert.equal(pill(box), "没有付款 · |Not paid");
  assert.deepEqual([...MONEY, "allowance_left"].map(name => figure(box, name)), [...MONEY.map(() => "0.000000|0"), "0.008000|8000"]);
  assert.match(box.textContent, /授权不是付款。.*An allowance is not a payment\./);

  // -- unknown, for whatever reason: no amount, no zero, and not to be paid again
  for (const [why, words] of [["maybe_paid", /付款已经发出，还不知道有没有成功/], ["not_on_the_chain", /这条测试链上没有/], ["unreadable", /记录已损坏/], ["other_contract", /测试链以外的合约/], ["listed_twice", /两份不同的记录/],
    ["unreachable", /测试链没有回应.*did not answer/], ["not_read", /没有读完整.*no result/], ["under_way", /正在付款.*being paid right now/], ["incomplete", /事件不齐.*Some events/], ["something new", /没有读完整/]]) {
    box = await (w = await open()).look(said("unknown", {...UNKNOWN, why, at_most: why === "maybe_paid" ? "320000" : null, record: null}));
    assert.equal(pill(box), "待核实 · |To be verified", why);
    assert.match(box.textContent, words);
    assert.equal(/最多 0\.32 模拟 USDC（320000 最小单位 units）\|at most this much/.test(box.textContent), why === "maybe_paid");
    noFigures(box); advice(box);
    assert.equal(w.asked.filter(a => a === "GET link").length, ["unreachable", "not_read"].includes(why) ? 2 : 1, "asks once whether it is the connection: " + why);
  }

  // -- two sources contradict each other: no amounts, but what does not fit is in sight
  box = await (w = await open()).look(said("differs", {why: "contradiction", gross: null, amounts: amounts(null, "0"), waiting: null, checks: checks(true, true, false, null)}));
  assert.equal(pill(box), "对不上，待核实 · |Does not agree");
  assert.deepEqual(MONEY.map(name => figure(box, name)), MONEY.map(() => undefined));
  assert.equal(text(box, "money-equation"), "");
  assert.deepEqual([box.find(n => n.className === "money-checks")[0].open, box.find(n => n.dataset.ok === "false").length], [true, 1]);
  assert.match(box.textContent, /核对 7 项，通过 5 项\|5 of 7 checks passed.*✕\|分账符合规则.*没有通过\|.*did not pass.*–\|每一份都已转出.*没有核对到\|.*not reached/);
  advice(box);
  // The contract stores the order, but its payment is in no event: one step, and nothing else is known.
  box = await (w = await open()).look(said("differs", {why: "contradiction", gross: null, amounts: amounts(), waiting: null, checks: [{name: "contract", ok: false}], events: []}));
  assert.match(box.textContent, /核对 1 项，通过 0 项\|0 of 1 checks passed\|✕\|合约里存的和事件一致：没有通过/);
  assert.deepEqual([box.find(n => n.className === "money-events").length, figure(box, "allowance_left")], [0, UNSURE]);
  assert.doesNotMatch(box.textContent, /\d\.\d{6}/); advice(box);
  // The page adds up once more itself. What does not add up is never shown as checked.
  for (const wrong of ["1", null]) {
    box = await (w = await open()).look(said("agrees", {amounts: amounts("250199", "0", "250199", "0", "247698", "2501", wrong)}));
    assert.equal(pill(box), "对不上，待核实 · |Does not agree");
    assert.equal(text(box, "money-equation"), "");
  }

  // -- nobody knows the order; or the program says nothing useful: unknown, and the statement stays
  box = await (w = await open()).look({error: "no_record", message: "本机和测试链上都没有这个钱包的这一单。"});
  assert.equal(pill(box), "待核实 · |To be verified");
  assert.match(box.textContent, /都没有这个钱包的这一单。\|No record of this order was found here\. That does not mean that nothing was paid\./);
  assert.doesNotMatch(box.textContent, /\d/); advice(box);
  box = await (w = await open()).look({error: "chain", message: "测试链出错。"});
  assert.match(box.textContent, /测试链出错。\|It could not be read just now\. This says nothing about any payment\./);
  assert.doesNotMatch(box.textContent, /\d/); advice(box);

  // -- offline: the kept bill, all of it to be verified. What the bill does not say stays open
  box = await (w = await open("offline")).look(KEPT);
  assert.deepEqual([w.asked.at(-1), pill(box)], ["GET orders/" + id(1) + "/money", "待核实 · |To be verified"]);
  assert.deepEqual(["authorised", "allowance_left", ...MONEY].map(name => figure(box, name)), [UNSURE, UNSURE, "0.250199|250199", "0.000000|0", "0.247698|247698", "0.002501|2501", UNSURE]);
  assert.match(box.textContent, /离线。这是缓存账单里的数字.*全部待核实\|.*All of it to be verified/);
  assert.match(box.textContent, /卖家应得的数。有没有到账，缓存里没有记/);
  assert.match(text(box, "money-numbers").replaceAll("|", ""), /= 待核实/);
  assert.match(text(box, "money-as-of"), /截至区块 4321，.*之后没有核对\|.*not checked since/);
  assert.doesNotMatch(box.textContent, /已核对|Connect and check/); advice(box);
  box = await (w = await open("offline")).look({...KEPT, state: "unpaid", chain: "None", amounts: amounts()}, 1, {state: "unpaid"});
  assert.match(box.textContent, /缓存账单里这一单没有付款.*当时没有付款，待核实\|Not paid as of then, to be verified/);
  noFigures(box); advice(box);
  box = await (w = await open("offline")).look({...KEPT, state: "open", chain: "Funded", amounts: amounts(null, null, "250199", null, null, null, "250199")}, 1, {state: "open"});
  assert.deepEqual(MONEY.map(name => figure(box, name)), ["0.250199|250199", "当时未结|open then", "当时未结|open then", "当时未结|open then", "0.250199|250199"]);
  box = await (w = await open("offline")).look({...KEPT, ...UNKNOWN, why: "maybe_paid", at_most: "320000"}, 1, {state: "unknown"});
  assert.match(box.textContent, /付款已经发出，还不知道有没有成功。离线，没有核对过/);
  noFigures(box); advice(box);

  // -- what sellers write is text
  box = await (w = await open()).look(said("agrees", {model: "<img src=x onerror=document.title='broken'>"}));
  assert.ok(box.textContent.includes("<img src=x") && !w.body.find(n => n.tag === "img").length);

  // -- the list is drawn anew: the same box, nothing is asked, what was unfolded stays, the keyboard too. Another state: asked again
  w = await open(); box = await w.look(said("agrees"));
  const folds = () => w.box(1).find(n => n.tag === "details"), again = () => w.box(1).find(n => n.tag === "button" && n.textContent.startsWith("再核对"))[0];
  for (const fold of folds()) fold.open = true;
  for (let i = 0; i < 20; i++) w.bill([row(1), row(2)]);
  assert.deepEqual([w.money(), w.box(1) === box, w.toggle(1).attributes["aria-expanded"], w.toggle(2).attributes["aria-expanded"]], [1, true, "true", "false"]);
  assert.deepEqual(w.$("bill-rows").find(n => n.tag === "tr").map(tr => tr.dataset.order || tr.className).slice(1), [id(1), "money-line", id(2)]);
  const waiting = []; w.answers[id(1)] = () => new Promise(done => waiting.push(done));
  again().focus();
  const press = again().handlers.click(); await settle();
  assert.equal(pill(box), "正在核对 · |Checking", "what is read anew does not look checked");
  assert.deepEqual([figure(box, "locked"), box.find(n => n.className === "money-body")[0].attributes["aria-busy"]], ["0.250199|250199", "true"], "and does not flicker");
  waiting.pop()(said("agrees", {block: 4400})); await press;
  assert.deepEqual([w.money(), pill(box), folds().map(d => d.open), w.page.document.activeElement === again()], [2, "已核对 · |Checked", [true, true], true]);
  assert.match(text(box, "money-as-of"), /4400/);
  w.answers[id(1)] = OPEN;
  w.bill([row(1, {state: "open", chain: "Funded"})]); await settle();
  assert.deepEqual([w.money(), pill(w.box(1))], [3, "未结 · |Open"]);
  assert.ok(w.timers.every(act => !/money/.test(String(act))), "no clock of its own");

  // -- two answers in the wrong order: the last question counts. One that comes after it was closed changes nothing
  w.answers[id(1)] = () => new Promise(done => waiting.push(done));
  const one = again().handlers.click(); await settle(); again().disabled = false; const two = again().handlers.click(); await settle();
  waiting[1](said("agrees")); waiting[0](OPEN); await one; await two;
  assert.equal(pill(w.box(1)), "已核对 · |Checked");
  waiting.length = 0;
  const late = again().handlers.click(); await settle();
  await w.toggle(1).handlers.click(); waiting[0](OPEN); await late;
  assert.equal(w.box(1), null);

  // -- the cards of the orders and of the streams, also one that the chain says nothing about, and one with a damaged record
  w = await open();
  const card = change => ({order: id(1), seller: "0x" + "d".repeat(40), model: "模拟模型 A", amount: "250199", way: "market", actions: [], answer: null, state: "Funded", phase: null, trouble: null, times: {}, deliver_in: 500, outcomes: {confirm: {}, reject: {}, refund: {}}, ...change});
  w.answers[id(1)] = OPEN; w.answers[id(2)] = said("agrees");
  w.orders = [card(), card({order: id(2), state: "unusable", trouble: "本机的订单记录已损坏。"})];
  await w.page.loadOrders(true);
  for (const n of [1, 2]) { await w.toggle(n, "orders").handlers.click(); await settle(); }
  assert.deepEqual([1, 2].map(n => pill(w.box(n, "orders"))), ["未结 · |Open", "已核对 · |Checked"]);
  assert.equal(w.box(1, "orders").parentNode.parentNode.id, "order-" + id(1));
  const before = w.money(), same = w.box(1, "orders");
  w.toggle(1, "orders").focus();
  for (const deliver_in of [400, 300, 200]) { w.orders[0] = card({deliver_in}); await w.page.loadOrders(); }
  assert.deepEqual([w.money(), w.box(1, "orders") === same, w.box(1, "orders").parentNode.hidden, w.page.document.activeElement === w.toggle(1, "orders")], [before, true, false, true], "the clock of the card runs, nothing is asked");
  w.orders[0] = card({state: "Settled", outcomes: {confirm: {back: "0", seller: "247698", fee: "2501"}, reject: {}, refund: {}}}); w.answers[id(1)] = said("agrees");
  await w.page.loadOrders(); await settle();
  assert.deepEqual([w.money(), pill(w.box(1, "orders"))], [before + 1, "已核对 · |Checked"]);
  const silent = {order: id(3), model: "m", state: "unknown", counted: null, trouble: "连不上测试链。", writing: false, actions: [], payment: {state: "unknown", about: null, order: id(3), asked: null, allowance: null, charged: null, final: false, code: "unreachable", next: "look", until: null}};
  w.answers[id(3)] = said("unknown", {...UNKNOWN, why: "maybe_paid"});
  w.page.showStreamList({offered: true, orders: [silent], total: 1, used: null, allowances: null});
  await w.toggle(3, "streams").handlers.click(); await settle();
  assert.equal(w.box(3, "streams").parentNode.parentNode.id, "stream-" + id(3));
  noFigures(w.box(3, "streams"));

  // -- the link is lost: marked at once, without a question. Only the user has it read, and it stays marked until the check
  const old = w.box(1, "orders"), asked = w.money();
  w.state = "lost"; w.page.linkHeard("lost");
  assert.equal(pill(old), "待核实 · |To be verified");
  await settle();
  assert.equal(pill(w.box(3, "streams")), "待核实 · |To be verified");
  assert.match(old.textContent, /连接断开过，还没有重新核对测试链.*Press “Connect and check”/);
  assert.match(old.textContent, /当时的授权余额\|Allowance left then/);
  assert.match(old.textContent, /全部通过（当时）\|7 checks, all passed as of then/);
  assert.equal(figure(old, "locked"), "0.250199|250199"); advice(old);
  w.orders[0] = card({state: "unknown", payment: {...silent.payment, order: id(1)}});
  await w.page.loadOrders(true); w.bill([row(1)]); await settle();
  assert.equal(w.money(), asked, "a list that is drawn anew asks nothing while the link is lost");
  const check = () => w.box(1, "orders").find(n => n.tag === "button" && n.textContent.startsWith("再核对"))[0].handlers.click();
  w.answers[id(1)] = said("unknown", {...UNKNOWN, why: "unreachable"});
  await check();
  assert.deepEqual([pill(old), figure(old, "locked")], ["待核实 · |To be verified", "0.250199|250199"], "what was read before stays, marked");
  w.answers[id(1)] = UNPAID;  // the chain is back, but nobody has checked yet that it is the same one
  await check();
  assert.equal(pill(old), "待核实 · |To be verified"); noFigures(old, /0\.008000\|8000/g); advice(old);
  assert.match(old.textContent, /当时没有付款，待核实/);
  w.answers[id(1)] = said("agrees");
  await check();
  assert.equal(pill(old), "待核实 · |To be verified");
  // One question is still on its way during the check. Its answer is from before, wherever it comes in.
  let arrive; w.answers[id(3)] = () => new Promise(done => { arrive = done; });
  const slow = w.box(3, "streams").find(n => n.tag === "button" && n.textContent.startsWith("再核对"))[0].handlers.click(); await settle();
  const read1 = w.money();
  w.orders[0] = card({state: "Settled", outcomes: {confirm: {back: "0", seller: "247698", fee: "2501"}, reject: {}, refund: {}}});
  await w.page.checkLink(); await settle();
  assert.deepEqual([w.shown, w.money(), pill(old)], [["orders"], read1 + 2, "已核对 · |Checked"], "both of this list, once each, after the check");
  arrive(said("agrees")); await slow;
  assert.equal(pill(w.box(3, "streams")), "待核实 · |To be verified");
  w.answers[id(3)] = said("agrees");
  w.page.showStreamList({offered: true, orders: [silent], total: 1, used: null, allowances: null}); await settle();
  assert.deepEqual([w.money(), pill(w.box(3, "streams"))], [read1 + 3, "已核对 · |Checked"], "and this one when its list is drawn");
  assert.doesNotMatch(old.textContent, /待核实/);
  assert.deepEqual(w.asked.filter(a => a.startsWith("POST")), ["POST link/check"]);

  // -- the chain is silent, but the page has not lost it: marked as well, and only read again when somebody asks
  w = await open(); box = await w.look(said("agrees"));
  w.answers[id(1)] = said("unknown", {...UNKNOWN, why: "not_read"});
  await box.find(n => n.tag === "button" && n.textContent.startsWith("再核对"))[0].handlers.click();
  assert.deepEqual([pill(box), figure(box, "locked")], ["待核实 · |To be verified", "0.250199|250199"]);
  assert.match(box.textContent, /刚才没有读到新的结果/);
  const n = w.money();
  for (let i = 0; i < 5; i++) w.bill([row(1)]);
  await settle();
  assert.equal(w.money(), n);
  w.answers[id(1)] = said("agrees");
  await box.find(n => n.tag === "button" && n.textContent.startsWith("再核对"))[0].handlers.click();
  assert.equal(pill(box), "已核对 · |Checked");
  assert.ok(w.asked.every(a => a.startsWith("GET ")), "it only reads");
  console.log("ok");
}
main().catch(error => { console.error(error); process.exit(1); });
