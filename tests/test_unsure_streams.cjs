// Run: node tests/test_unsure_streams.cjs src/peercompute/web [--old-button]
// Node's built-ins only. The button "核对并开始" while nobody knows whether the order before was paid, with a program and a browser made of
// a few lines. --old-button puts back the fault of an earlier version: looking up drew the form anew and never showed the order.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, dataset: {}, own: "", typed: null, id: "", className: "", parent: null, style: {}}); }
  get textContent() { return this.own + this.children.map(c => c.textContent ?? c).join("|"); }
  set textContent(text) { this.own = text; this.children = []; }
  get classList() { return {contains: name => this.className.split(" ").includes(name)}; }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0]; }
  get lastElementChild() { return this.children.at(-1); }
  get lastChild() { return this.children.at(-1); }
  get isConnected() { return true; }
  get value() { return this.typed ?? (this.tag === "select" && this.children.length ? this.children[0].value : ""); }
  set value(text) { this.typed = text; }
  adopt(nodes) { for (const n of nodes) if (n instanceof Element) n.parent = this; return nodes; }
  append(...nodes) { this.children.push(...this.adopt(nodes)); }
  prepend(...nodes) { this.children.unshift(...this.adopt(nodes)); }
  replaceChildren(...nodes) { this.children = this.adopt(nodes); }
  replaceWith(node) { const all = this.parent.children; node.parent = this.parent; all[all.indexOf(this)] = node; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(n => n !== this); }
  contains(node) { return this === node || this.children.some(c => c instanceof Element && c.contains(node)); }
  setAttribute(name, value) { this[name] = value; }
  scrollIntoView() {}
  focus() {}
  querySelector(what) { return this.querySelectorAll(what)[0] ?? null; }
  querySelectorAll(what) {
    const fits = n => what === n.tag || what.startsWith(".") && n.classList.contains(what.slice(1)) || what === "[data-ends]" && "ends" in n.dataset;
    return this.children.flatMap(c => c instanceof Element ? [...(fits(c) ? [c] : []), ...c.querySelectorAll(what)] : []);
  }
  addEventListener(name, handler) { this.handlers[name] = handler; }
}
const folder = process.argv[2], old = process.argv.includes("--old-button"), kept = new Map();
const read = name => fs.readFileSync(path.join(folder, name), "utf8");
const source = () => {
  let text = read("stream.js");
  if (old) {
    const at = "  root.again = () => {";
    assert.ok(text.includes(at) && text.includes('again: now => now ? show("streams")'));
    text = text.replace(at, "  const show = () => draw();\n" + at);
  }
  return ["ui.js", "limit.js", "payment.js"].map(read).join("\n") + "\nconst DONE = {unknown: ['?', '']};\n" + text;
};

// The program: what it knows about each request and each order.
const program = {requests: new Map(), orders: [], posted: [], answer: null};
const payment = (state, more = {}) => ({state, about: null, order: "0x" + "a".repeat(64), asked: "8000", allowance: "0", charged: state === "unknown" ? null : "0", final: false, code: null, next: "look", until: null, ...more});
const CARD = {step: 6, patience: 3, input_price: "100", output_price: "400", max_input: 100, max_output: 2000, delivery_window: 60, review_window: 60};
const LISTING = {node: "0xs/chat", name: "chat", seller: "0x" + "b".repeat(40), revision: 1, terms: {model: "m", revision: "none", quantization: "none", weights_sha256: "none"}, metered: CARD};
async function fetched(url, options) {
  const at = url.replace("/api/", ""), say = (body, status = 200) => ({ok: status === 200, json: async () => JSON.parse(JSON.stringify(body))});
  if (at === "streams/exposure") return say({exposure: null, limit: null, damaged: false});
  if (options.method === "POST") { const body = JSON.parse(options.body); program.posted.push(body); return program.answer(body, say); }
  if (at === "streams") return say({offered: true, orders: program.orders, used: {spent: "0", held: "0"}, gas: null, allowances: []});
  const found = program.requests.get(at.replace("streams/request/", ""));
  if (found instanceof Error) throw found;
  return found ? say({order: null, text: "", over: true, trouble: null, view: null, ...found}) : say({error: "no_record", message: "没有记录"}, 404);
}
// One page. The storage is the same after a reload, and nothing else is.
async function open() {
  const nodes = {}, main = new Element("main"), shown = [], errors = [], page = {
    document: {createElement: tag => new Element(tag), getElementById: id => nodes[id] ??= new Element("div"), querySelector: () => main, querySelectorAll: () => [], activeElement: null, body: new Element("body")},
    location: {hash: "#key=k", pathname: "/"}, sessionStorage: {setItem: (k, v) => kept.set(k, v), getItem: k => kept.get(k) ?? null, removeItem: k => kept.delete(k)},
    history: {replaceState() {}}, URLSearchParams, Node: Element, console, setTimeout: () => 1, clearTimeout() {}, crypto: {randomUUID: () => "key-" + ++open.keys},
    addEventListener: (name, act) => { if (name === "load") page.loaded = act; }, fetch: fetched};
  vm.runInNewContext(source() + "\nask = async () => true; loadState = async () => {}; showCost = blockedBy = () => null;"
    + "\nshow = async name => { shown.push(name); await loadStreams(); };\nrows = [listing];", Object.assign(page, {shown, listing: LISTING, rows: [LISTING], show: null, loadState: null}), {timeout: 3000});
  await page.loaded();
  const button = (root, name) => root.querySelectorAll("button").find(b => b.textContent.startsWith(name));
  await vm.runInContext("loadStreams()", page);
  return {main, shown, errors, nodes, type: text => { const area = nodes["s-form"].querySelector("textarea"); area.value = text; area.handlers.input(); },
    press: () => button(nodes["s-form"], "核对并开始").handlers.click(), look: () => button(main, "去核实").handlers.click(),
    said: () => nodes.toast.textContent, box: () => main.querySelector(".doubt"), live: () => nodes["s-live"].textContent};
}
open.keys = 0;
const lost = () => { throw new TypeError("fetch failed"); };

(async () => {
  // -- the answer to the press is lost, and the order is there
  let page = await open();
  page.type("示例");
  program.answer = body => { program.requests.set(body.key, {over: false, payment: payment("not_authorised", {next: "wait"})}); return lost(); };
  await page.press();
  assert.ok(page.box() && page.said().includes("待核实"));
  assert.equal(program.posted.length, 1);
  await page.press();
  await page.look();
  assert.match(page.said(), /仍待核实/, "it is still on its way, so nobody can say");
  assert.equal(program.posted.length, 1, "neither the second press nor looking sends anything");
  program.requests.set("key-1", {over: true, text: "回答在这里", payment: payment("confirmed", {charged: "8000", next: "decide"})});
  await page.look();
  assert.match(page.said(), /已经生效，没有重复操作/);
  assert.deepEqual(page.shown, ["streams"], "it was looked up, but the order was not shown");
  assert.ok(!page.box() && page.live().includes("回答在这里"));

  // -- the program itself does not know: neither another question nor a reload leads to another order
  page = await open();
  assert.equal(page.box(), null);
  page.type("另一个示例");
  program.answer = (body, say) => { program.requests.set(body.key, {over: true, trouble: "待核实", code: "unsure", payment: payment("unknown", {about: "payment"})}); return say({}); };
  await page.press();
  assert.ok(page.box() && page.live().includes("待核实") && page.live().includes("付款未知"), page.live());
  assert.doesNotMatch(page.live() + page.box().textContent, /失败|没有完成|没有付款/);
  const id = program.posted.at(-1).key;
  for (const text of [null, "换一个问题"]) {
    if (text) page.type(text);
    await page.press();
    assert.match(page.said(), /仍待核实/);
  }
  page = await open();
  assert.ok(page.box(), "the box is there again after a reload");
  assert.ok(![...kept.values()].join().includes("示例"), "the question is not kept");
  page.type("重新加载以后");
  await page.press();
  assert.match(page.said(), /仍待核实/);
  program.requests.set(id, new TypeError("the program is gone"));
  await page.look();
  assert.match(page.said(), /仍待核实/);
  assert.equal(program.posted.length, 2);

  // -- a certain no, with its reason, and only then another order
  for (const [state, words] of [["authorised_unpaid", /没有生效。没有付款.*授权还在/], ["refused", /没有生效。没有付款/]]) {
    program.requests.set(kept.get("unsettled"), {over: true, trouble: null, payment: payment(state, {next: "order_again"})});
    await page.press();
    assert.match(page.said(), words);
    assert.equal(page.box(), null);
    const before = program.posted.length;
    program.answer = (body, say) => { program.requests.set(body.key, {over: true, trouble: "待核实", code: "unsure", payment: payment("unknown")}); return say({}); };
    await page.press();
    assert.equal(program.posted.length, before + 1);
    assert.equal(new Set(program.posted.map(p => p.key)).size, program.posted.length, "another order has another key");
  }

  // -- somebody else, for example another window, has an order that nobody knows about: that one is looked up
  program.requests.set(kept.get("unsettled"), {over: true, payment: payment("refused", {next: "order_again"})});
  await page.press();
  const other = "0x" + "c".repeat(64), row = {order: other, state: "None", writing: false, actions: [], trouble: "待核实"};
  program.orders = [{...row, payment: payment("unknown", {order: other})}];
  program.answer = (_, say) => say({error: "maybe_paid", message: "原单还待核实", order: other}, 409);
  await page.press();
  assert.equal(kept.get("unsettled"), other);
  const sent = program.posted.length;
  await page.press();
  assert.match(page.said(), /仍待核实/);
  program.orders = [{...row, payment: payment("confirmed", {order: other, charged: "8000"})}];
  await page.look();
  assert.match(page.said(), /已经生效/);
  assert.equal(program.posted.length, sent);
  assert.equal(kept.has("unsettled"), false);
  console.log("ok");
})().catch(error => { console.error(error); process.exitCode = 1; });
