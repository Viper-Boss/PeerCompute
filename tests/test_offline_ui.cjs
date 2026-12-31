// Run: node tests/test_offline_ui.cjs src/peercompute/web
// Node's built-ins only. The page while the program is not connected to the test chain, against made-up answers: what the banner says, that
// nothing with an effect leaves the page, that nothing is asked by itself, and what happens after a check. In a real browser: offline_browser.cjs.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {history, answer, Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), TABS = ["market", "orders", "streams", "bill", "fees", "checks"];

const steps = (...ends) => ["chain", "contracts", "wallet", "orders"].map((step, i) => ({step, ok: ends[i] ?? null}));
const WHY = {code: "unreachable", message: "连不上测试链。", english: "The test chain does not answer."}, OTHER = {code: "other_chain", message: "这是另一条测试链。", english: "This is another test chain."};
const cache = (change = {}) => ({block: 415, as_of: 1_800_000_100, saved_at: 1_800_000_000, age_s: 120, chain: "0x" + "5".repeat(64), old: "fresh", ...change});
const view = (state, change = {}) => ({state, since: 1_800_000_050, address: "0x" + "b".repeat(40), why: state === "online" ? null : WHY, cache: state === "offline" ? cache() : null, records: state === "offline" ? 60 : null, other_caches: 0, damaged_caches: 0, checked: null, ...change});
const passed = orders => ({at: 1_800_000_200, passed: true, steps: steps(true, true, true, true), orders});
const settle = () => new Promise(done => setImmediate(done));

class Part extends Element {
  constructor(tag, page) { super(tag); this.page = page; }
  focus() { this.page.document.activeElement = this; }
  get classList() {
    const node = this, list = super.classList;
    return {...list, toggle: (name, on) => { node.className = [...node.className.split(" ").filter(c => c && c !== name), ...(on ? [name] : [])].join(" "); }};
  }
}
/** One page that was just opened. `program(path, body)` gives [status, state in the header, answer]; `session` survives a reload. */
async function open(program, session = {}) {
  const w = {asked: [], shown: [], timers: [], cleared: [], reloads: 0, clock: 1_800_000_120_000, program, session};
  class Clock extends Date { constructor(...a) { super(...(a.length ? a : [w.clock])); } static now() { return w.clock; } }
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, Date: Clock, setTimeout: () => 1, addEventListener() {},
    clearTimeout: n => w.cleared.push(n), setInterval: act => w.timers.push(act), location: {hash: "#key=k", pathname: "/", reload: () => { w.reloads++; }}, history: {replaceState() {}},
    sessionStorage: {getItem: k => session[k] ?? null, setItem: (k, v) => { session[k] = String(v); }, removeItem: k => { delete session[k]; }},
    fetch: async (where, options) => {
      const said = options.body && JSON.parse(options.body);
      w.asked.push((options.method || "GET") + " " + where.slice(5).split("?")[0]);
      const [status, state, text] = await w.program(where.slice(5), said);
      return {ok: status === 200, status, headers: {get: name => name === "x-peercompute-link" ? state : null}, json: async () => JSON.parse(JSON.stringify(text))};
    }};
  const part = (tag, id) => Object.assign(new Part(tag, page), {id}), body = part("body", ""), tabs = TABS.map(name => part("button", "tab-" + name)), main = part("main", "main");
  main.append(part("section", "bill"));
  body.append(part("span", "who"), ...tabs, part("div", "link"), main, part("div", "toast"));
  page.document = {createElement: tag => new Part(tag, page), getElementById: name => body.find(n => n.id === name)[0] || null, activeElement: body, body,
    querySelector: what => what.startsWith("nav") ? tabs.find(t => t.attributes["aria-selected"] === "true") : body.querySelector(what),
    querySelectorAll: what => what.startsWith("nav") ? tabs : /^(\[data-|\.)/.test(what) ? body.querySelectorAll(what) : []};
  page.select = name => tabs.forEach(t => t.setAttribute("aria-selected", String(t.id === "tab-" + name)));
  page.show = async name => { page.select(name); w.shown.push(name); };
  vm.runInNewContext("let orderTimer = 11, streamTimer = 12, rows = [], underWay = false, watching = null;\n" + ["ui.js", "payment.js", "offline.js", "bill.js"].map(read).join("\n")
    + "\nObject.assign(this, {api, change, ask, button, Trouble, paymentCard, loadBill, linkFirst, known: linkKnown, state: () => link});", page, {timeout: 3000});
  await page.known;
  page.select("orders");
  const $ = page.document.getElementById;
  return Object.assign(w, {page, $, body, text: () => $("link").textContent, press: async id => { await $(id).handlers.click(); await settle(); },
    refused: async (...call) => { const before = w.asked.length; await assert.rejects(async () => page.api(...call), {code: "read_only"}); assert.equal(w.asked.length, before, "nothing was sent"); },
    says: (words, where) => { for (const one of words) assert.ok((where || $("link").textContent).includes(one), one); }});
}

async function main() {
  const code = read("offline.js");
  for (const word of ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "Function("]) assert.ok(!code.includes(word), word);

  // -- connected: no banner, but the place that is read aloud is there already
  let state = "online", check = null;
  const program = async (where, body) => where === "link" ? [200, state, view(state)] : where === "link/check" ? (body && check()) : [200, state, {orders: []}];
  let p = await open(program);
  assert.deepEqual([p.asked, p.$("link-box").className, p.$("link-said").attributes.role, p.$("link-more").hidden], [["GET link"], "", "status", true]);
  assert.equal(p.page.linkFirst(), "market");
  await p.page.api("streams/exposure", {listing: "x"});
  assert.equal(p.asked.at(-1), "POST streams/exposure");

  // -- the chain goes away: the header of any answer tells it
  state = "lost";
  await p.page.api("orders"); await settle();
  assert.deepEqual([p.page.state(), p.asked.at(-1), p.cleared], ["lost", "GET link", [11, 12]], "asks for the reason, and the lists stop asking");
  p.says(["连接已断开，现在只读", "Connection lost, read only", "连不上测试链。", "The test chain does not answer.", "读不到的写“未知”，不是 0", "Nothing connects or tries again by itself", "重新连接并核对 Connect and check"]);
  assert.equal(p.$("link-box").className, "panel");
  await p.refused("quotes/x/pay", {agreed: true});
  await p.refused("link/checks", {});
  await p.refused("pick", {});
  assert.throws(() => p.page.ask({title: "确认锁款"}), {code: "read_only"}, "not even the question before a payment");
  await assert.rejects(p.page.change("orders/x/confirm", {}, {name: "验收", happened: () => assert.fail("nothing was sent, so there is no doubt")}), {code: "read_only"});
  await p.page.api("orders");
  let before = p.asked.length;
  for (let i = 0; i < 100; i++) { p.clock += 15000; for (const act of p.timers) act(); }
  assert.equal(p.asked.length, before, "no timer asks anything");
  assert.equal(p.$("tab-market").getAttribute("aria-disabled"), null, "what is open can still be looked at");

  // -- a check that does not pass: which step, why and when
  check = () => [200, "lost", view("lost", {why: OTHER, checked: {at: 1_800_000_190, passed: false, orders: null, steps: steps(true, false)}})];
  await p.press("link-check");
  assert.equal(p.asked.at(-1), "POST link/check");
  assert.match(p.text(), /核对没有通过：这是另一条测试链。\|.*the check did not pass\. This is another test chain\./);
  assert.deepEqual(p.$("link-steps").children.map(li => li.dataset.ok + " " + li.textContent.replace(/\|/g, " ")), ["true ✓ 同一条测试链：通过 The same test chain: passed", "false ✕ 合约与部署文件一致：没有通过 The right contracts: did not pass",
    "null – 同一个测试钱包：没有核对到 The same test wallet: not reached", "null – 订单和付款对得上：没有核对到 Orders and payments agree: not reached"]);
  assert.deepEqual([p.page.state(), p.shown], ["lost", []]);
  check = () => [409, "lost", {error: "busy", message: "正在核对，请稍等。"}];
  await p.press("link-check");
  assert.match(p.$("toast").textContent, /另一个窗口正在核对/);
  check = () => { throw new Error("the program has ended"); };
  await p.press("link-check");
  assert.match(p.$("toast").textContent, /连不上本机程序/);
  assert.equal(p.$("link-check").textContent, "重新连接并核对 Connect and check", "ready to be pressed again, by the user");

  // -- two clicks are one check. After it the same page is read again, and nothing else is sent
  let done, late;
  check = () => new Promise(resolve => { done = () => { state = "online"; resolve([200, "online", view("online", {checked: passed({all: 158, open: 6, unknown: 7, new: 2})})]); }; });
  before = p.asked.length;
  const first = p.press("link-check"), second = p.press("link-check");
  assert.match(p.text(), /正在核对/);
  await settle();
  p.program = async () => new Promise(resolve => { late = () => resolve([200, "lost", {}]); });
  const old = p.page.api("orders");  // asked before the check has ended, answered after it
  await settle();
  p.program = program;
  done(); await first; await second;
  assert.deepEqual([p.asked.slice(before), p.shown, p.reloads], [["POST link/check", "GET orders"], ["orders"], 0]);
  late(); await old;
  assert.equal(p.page.state(), "online", "an answer from before the check does not close the page again");
  p.says(["已重新连接，核对通过", "Connected again, every check passed", "共 158 单：未结 6 单，付款未知 7 单。其中 2 单是上次没有读到的。", "158 orders: 6 open, 7 with an unknown payment. 2 of them", "没有重复付款", "Nothing was paid again", "按订单号逐单核对", "Do not order again"]);
  assert.equal(p.page.document.activeElement, p.$("link-title"));
  assert.deepEqual([p.$("link-check").hidden, p.$("link-orders").hidden, p.$("link-unknown").textContent], [true, false, "看付款未知的 7 单 See the unknown 7"]);
  await p.press("link-orders");
  assert.deepEqual(p.shown, ["orders", "orders"]);
  await p.press("link-close");
  assert.deepEqual([p.$("link-box").className, p.page.document.activeElement.id], ["", "main"]);

  // -- opened in another window: this page notices it with the next answer
  state = "lost";
  await p.page.api("orders"); await settle();
  assert.equal(p.page.state(), "lost");
  state = "online";
  await p.page.api("orders"); await settle();
  assert.equal(p.page.state(), "online");

  // -- started without the chain: the kept bill, and no other page
  const rows = history(60), kept = (change = {}) => async (where, body) => where === "link" ? [200, "offline", view("offline", change)] : where.startsWith("bill?") ? [200, "offline", answer(rows, where.slice(5))] : body && where === "link/check" ? check() : assert.fail(where);
  p = await open(kept());
  assert.equal(p.page.linkFirst(), "bill");
  p.page.select("bill");
  await p.page.loadBill({page: "1"}, true);
  assert.deepEqual(p.asked, ["GET link", "GET bill"]);
  p.says(["离线只读", "Offline, read only", "2 分钟前", "2 min ago", "10 分钟内", "区块 415", "未知就是未知，不是 0"]);
  assert.ok(!p.text().includes("份缓存"));
  assert.match(p.$("who").textContent, /^余额未知 Balance unknown/);
  for (const name of TABS) assert.equal(p.$("tab-" + name).getAttribute("aria-disabled"), name === "bill" ? null : "true", name);
  assert.ok(p.$(p.$("tab-market").getAttribute("aria-describedby")).textContent.includes("离线时只能看账单"));
  for (const where of ["orders", "streams", "state", "wallet", "owed", "limit"]) await p.refused(where);
  await p.refused("limit", {most: null});
  const sheet = p.$("bill").textContent;
  p.says(["缓存的账单，截至区块 4321", "A kept bill, up to block 4321", "缓存：共 60 单，到区块 4321", "kept bill: all 60", "当时未结 · |Open then", "缓存时等卖家交付，之后可能变了", "as of then. It may have changed", "当时未结|open then", "缓存时锁在合约里"], sheet);
  assert.doesNotMatch(p.text() + sheet, /null|undefined|NaN/);
  before = p.asked.length;  // it gets old while the page is open, without being asked for again
  p.clock += 300_000; for (const act of p.timers) act();
  assert.ok(p.text().includes("7 分钟前") && p.text().includes("7 min ago") && !p.text().includes("已过期"));
  p.clock += 300_000; for (const act of p.timers) act();
  p.says(["离线只读，缓存已过期", "Out of date", "12 min ago"]);
  assert.equal(p.asked.length, before);

  // -- an age that cannot be right, and what is here but not shown
  p = await open(kept({cache: cache({old: "unclear", age_s: 0}), other_caches: 2, damaged_caches: 1}));
  p.says(["缓存时间不清楚", "晚于本机时钟", "Age unclear", "另有 2 份缓存属于别的钱包、链或合约，没有显示", "2 other kept bills belong to", "有 1 份缓存已损坏", "1 kept bill is damaged"]);
  assert.doesNotMatch(p.text(), /秒前|分钟前/);

  // -- no kept bill: said plainly, with the number of records and without any sum. If that number cannot be read, it is not 0
  for (const [records, words, numbers] of [[12, ["本机记录里有 12 单", "Orders on record here: 12."], "12"], [null, ["本机有多少单记录现在读不出来，不是 0", "cannot be read now. It is not 0"], "0"]]) {
    p = await open(async where => where === "link" ? [200, "offline", view("offline", {cache: null, records})] : [503, "offline", {error: "no_cache", message: "本机没有账单缓存。"}]);
    await p.page.loadBill({page: "1"}, true);
    const bill = p.$("bill").textContent;
    p.says(["离线只读，没有账单缓存", "No kept bill", ...words]);
    p.says(["No bill to show", "不表示没有订单或没有花费", ...words], bill);
    assert.deepEqual([...new Set(bill.match(/\d+/g))], [numbers], "no amount");
    assert.ok(!p.body.find(n => n.className.includes("sums")).length && !p.$("bill").find(n => n.tag === "button").length);
  }

  // -- a check that passes from here: the page is loaded again once, and says then what was found
  check = () => [200, "online", view("online", {checked: passed({all: 1, open: 0, unknown: 0, new: 0})})];
  p = await open(kept());
  p.press("link-check");
  await settle(); await settle();
  assert.deepEqual([p.reloads, p.shown, p.asked], [1, [], ["GET link", "POST link/check"]]);
  assert.ok(p.$("link-check").disabled, "a second click finds nothing to press");
  const opened = async where => where === "link" ? [200, "online", view("online", {checked: passed({all: 1, open: 0, unknown: 0, new: 0})})] : [200, "online", {}];
  p = await open(opened, p.session);
  assert.equal(p.page.linkFirst(), "bill");
  p.says(["共 1 单：未结 0 单，付款未知 0 单。"]);
  assert.ok(!p.text().includes("上次没有读到"));
  assert.ok(p.$("link-unknown").hidden && p.page.document.activeElement === p.$("link-title"));
  assert.deepEqual([p.reloads, p.asked], [0, ["GET link"]]);
  p = await open(opened, p.session);
  assert.deepEqual([p.page.linkFirst(), p.$("link-box").className], ["market", ""], "said once");

  // -- nothing was here to compare with: that is said, and not "0 new"
  p = await open(async where => where === "link" ? [200, "online", view("online", {checked: passed({all: 9, open: 1, unknown: 1, new: null})})] : [200, "online", {}], {"link-opened": "1"});
  p.says(["共 9 单：未结 1 单，付款未知 1 单。之前没有账单可以比较。", "There was no earlier bill to compare them with.", "断开前没做完的操作已经停止", "What was not finished before that has stopped"]);
  assert.doesNotMatch(p.text(), /null|0 单是上次|0 of them/);

  // -- a step that was begun before the connection was lost, and is refused after the check: in both languages, on the button and on the order
  await p.page.button(p.$("main"), "x", "", () => { throw new p.page.Trouble("interrupted", "这一步是测试链断开前开始的，已经停止。"); }).handlers.click();
  p.says(["这一步是测试链断开前开始的", "begun before the connection was lost and has stopped. Nothing was signed, sent or paid by it"], p.$("toast").textContent);
  const card = p.page.paymentCard(p.$("main"), {state: "not_authorised", about: null, order: "0x" + "ab".repeat(32), asked: "8000", allowance: "0", charged: "0", final: true, code: "interrupted", next: "order_again", until: null});
  p.says(["重连后不会自动继续", "does not go on by itself", "也没有付款", "nothing was paid"], card.textContent);

  // -- a program without such a door: as before
  p = await open(async where => where === "link" ? [404, null, {error: "nothing_here", message: ""}] : [200, null, {}]);
  assert.equal(p.page.linkFirst(), "market");
  await p.page.api("quotes", {});
  console.log("ok");
}
main().catch(error => { console.error(error); process.exit(1); });
