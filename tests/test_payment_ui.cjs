// Run: node tests/test_payment_ui.cjs src/peercompute/web
// Node's built-ins only. The card that says whether an order was paid: its words, and what must stay as it is while it is asked again.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, dataset: {}, own: "", parent: null, className: ""}); }
  get classList() { return {contains: name => this.className.split(" ").includes(name), add: name => { this.className += " " + name; }}; }
  get textContent() { return this.own + this.children.map(c => c.textContent ?? c).join("|"); }
  set textContent(text) { this.own = text; this.children = []; }
  get lastChild() { return this.children.at(-1); }
  append(...nodes) { for (const n of nodes) { if (n instanceof Element) n.parent = this; this.children.push(n); } }
  remove() { this.parent.children = this.parent.children.filter(n => n !== this); }
  replaceWith(node) { node.parent = this.parent; this.parent.children = this.parent.children.map(n => n === this ? node : n); }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  contains(node) { return node === this || this.find(n => n === node).length > 0; }
  focus() { page.document.activeElement = this; }
  find(test) { return this.children.flatMap(c => c instanceof Element ? [...(test(c) ? [c] : []), ...c.find(test)] : []); }
  querySelectorAll(what) { return this.find(n => what === "[data-ends]" ? "ends" in n.dataset : n.tag === what); }
  querySelector(what) { return this.querySelectorAll(what)[0] || null; }
}
let now = 1_800_000_000_000;
const RealDate = Date;
class Clock extends RealDate { constructor(...a) { super(...(a.length ? a : [now])); } static now() { return now; } }
const page = {
  document: {createElement: tag => new Element(tag), getElementById: () => new Element("div"), querySelectorAll: () => [], activeElement: null, body: new Element("body")},
  location: {hash: "#key=k", pathname: "/"}, sessionStorage: {setItem() {}, getItem: () => "k"}, history: {replaceState() {}}, URLSearchParams, Node: Element, console, Date: Clock,
  addEventListener() {}, setTimeout: () => 1, clearTimeout() {}, fetch: async () => { throw new Error("nothing is asked here"); }};
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), wasPaid = /^const wasPaid = .*$/m.exec(read("hall.js"))[0];
vm.runInNewContext(read("ui.js") + read("payment.js") + wasPaid + "\nObject.assign(this, {paymentCard, allowanceNote, wasPaid});", page, {timeout: 3000});

const order = "0x" + "ab".repeat(32), base = {state: "confirmed", about: null, order, asked: "8000", allowance: "0", charged: "8000", final: false, code: null, next: "decide", until: null};
const card = p => page.paymentCard(new Element("div"), {...base, ...p}), fact = (root, name) => root.find(n => n.tag === "dt" && n.textContent.includes(name))[0].parent.children[1].textContent;

// -- what is unknown is neither zero nor a failure, and "nothing was paid" is only said if it is certain
const unknown = card({state: "unknown", about: "payment", allowance: null, charged: null, next: "look", until: {what: "quote", at: 1_800_000_095, left_s: 95}});
for (const name of ["实扣", "授权余额"]) assert.equal(fact(unknown, name), "未知|unknown", name);
assert.doesNotMatch(unknown.textContent, /没有付款|失败|[Nn]othing was paid|failed/);
assert.match(unknown.textContent, /付款未知.*Payment unknown/);
assert.match(fact(unknown, "下一步"), /查询原单，不要重新下单.*Do not order again/);
const allowing = card({state: "unknown", about: "authorisation", allowance: null, charged: "0", next: "look"});  // the payment itself was certainly not sent
assert.match(allowing.textContent, /这一单还没有付款。授权交易已经发出，没有收到回应.*not paid yet.*authorisation was sent/);
assert.match(fact(allowing, "实扣"), /^0 模拟 USDC/);
assert.equal(fact(allowing, "授权余额"), "未知|unknown");
const mute = card({state: "unknown", about: null, order: null, asked: null, allowance: null, charged: null, next: "look", code: "bad_record"});  // the chain does not answer, or the record is damaged
assert.match(mute.textContent, /记录已损坏.*没有收到回应/);
assert.doesNotMatch(mute.textContent, /没有付款|not paid/);
for (const [state, chinese, english] of [["not_authorised", "未授权", "Not authorised"], ["authorised_unpaid", "已授权未付款", "Authorised, not paid"], ["refused", "已拒绝", "Refused"]]) {
  const root = card({state, charged: "0", final: true, next: "order_again"});
  assert.ok(root.textContent.includes(chinese) && root.textContent.includes(english) && /没有.*付款/.test(root.textContent) && /othing was .*paid/.test(root.textContent), state);
  assert.match(fact(root, "实扣"), /^0 模拟 USDC/);
}
assert.match(card({state: "authorised_unpaid", allowance: "8000", charged: "0", code: "over_loss_limit"}).textContent, /损失限额.*授权不是付款.*not a payment/);
assert.doesNotMatch(card({}).textContent, /授权不是付款/, "nothing about an allowance that is not there");
assert.match(card({}).textContent, /实扣，还没有结清/);
assert.doesNotMatch(card({final: true, charged: "3801"}).textContent, /没有结清/);
assert.match(fact(card({final: true, charged: "9007199254740993"}), "实扣"), /^9007199254\.740993 /, "no digit is lost");

// -- it only shows: the one button copies the whole number
for (const root of [unknown, card({}), card({state: "authorised_unpaid", allowance: "8000"})]) assert.deepEqual(root.find(n => n.tag === "button").map(b => b.textContent), ["复制 Copy"]);
assert.equal(page.paymentCard(new Element("div"), undefined), null, "an earlier program says nothing");
assert.equal(page.paymentCard(new Element("div"), {...base, state: "something new"}), null);

// -- asked again, the same card stays, with the keyboard in it, and its clock does not jump
const place = new Element("div"), until = {what: "delivery", at: 1_800_000_300, left_s: 300}, first = page.paymentCard(place, {...base, until}), clock = first.querySelector("[data-ends]"), ends = clock.dataset.ends;
assert.match(clock.textContent, /还剩 5:00/);
now += 61_500;
assert.equal(page.paymentCard(place, {...base, until: {...until, left_s: 240}}), first);
assert.equal(clock.dataset.ends, ends);
assert.match(clock.textContent, /还剩 3:59/);
first.find(n => n.tag === "button")[0].focus();
const next = page.paymentCard(place, {...base, state: "confirmed", charged: "3801", final: true, next: "none"});
assert.ok(next !== first && place.children.length === 1);
assert.equal(page.document.activeElement, next.find(n => n.tag === "button")[0], "the keyboard stays on the button");
now += 1_000_000;
page.paymentCard(place, {...base, until});
page.paymentCard(place, {...base, until: {...until, left_s: 0}});
assert.match(place.textContent, /已经到期/);

// -- allowances that are left, for whichever contract
const above = new Element("div");
page.allowanceNote(above, [{contract: "market_staged", amount: "8000", order, at: 1_800_000_000}, {contract: "direct", amount: null, order: null, at: null}, {contract: "later kind", amount: "1", order: null, at: null}]);
for (const words of ["市场，按量，分段确认", "market, by use, confirmed in steps", "直连，固定价", "未知|unknown", "later kind", "授权不是付款", "0.000001 模拟 USDC"]) assert.ok(above.textContent.includes(words), words);
page.allowanceNote(above, null);
assert.ok(above.children.length === 1 && /授权余额未知.*Allowances unknown/.test(above.textContent) && !/ 0 /.test(above.textContent));
for (const none of [[], undefined]) { page.allowanceNote(above, none); assert.equal(above.children.length, 0); }

// -- what "去核实" may say about a payment with a fixed price
const says = (state, more) => page.wasPaid({payment: {...base, state, next: "order_again"}, ...more});
assert.equal(says("confirmed"), true);
assert.equal(says("unknown"), null);
for (const state of ["refused", "authorised_unpaid", "not_authorised"]) { assert.equal(says(state), false, state); assert.equal(says(state, {phase: "paying"}), null, state); }
assert.equal(says("refused", {trouble: "超过限额。没有付款。"}), "超过限额。没有付款。");
console.log("ok");
