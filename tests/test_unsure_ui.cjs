// Run: node tests/test_unsure_ui.cjs src/peercompute/web/ui.js
// Node's built-ins only. What a page does after it sent something and heard nothing.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, textContent: "", parent: null}); }
  get all() { return [this.textContent, ...this.children.map(c => c.all)].join(" "); }
  get isConnected() { return true; }
  append(node) { node.parent = this; this.children.push(node); }
  prepend(node) { node.parent = this; this.children.unshift(node); }
  remove() { this.parent.children = this.parent.children.filter(n => n !== this); }
  scrollIntoView() { this.shown = true; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
}
const main = new Element("main"), said = new Element("div");
let answer, sent = 0;
const page = {
  document: {createElement: tag => new Element(tag), getElementById: () => said, querySelector: () => main, querySelectorAll: () => [], activeElement: null, addEventListener() {}, body: new Element("body")},
  location: {hash: "#key=k", pathname: "/"}, sessionStorage: {setItem() {}, getItem: () => "k"}, history: {replaceState() {}},
  addEventListener() {}, matchMedia: () => ({matches: false, addEventListener() {}}), URLSearchParams, setTimeout: () => 1, clearTimeout() {}, console,
  fetch: async () => { sent += 1; return answer(); }
};
page.window = page;
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8") + "\nthis.change = change;", page, {timeout: 3000});

const says = (ok, body) => () => ({ok, json: async () => body});
const cases = {
  "the program is gone": () => { throw new TypeError("fetch failed"); },
  "half an answer": () => ({ok: true, json: async () => JSON.parse('{"tx": "0x')}),
  "the program does not know": says(false, {error: "unsure", message: "待核实", unsure: true})
};
(async () => {
  for (const [name, lost] of Object.entries(cases)) for (const ended of [true, false]) {
    let state = null, drawn = [];
    const press = () => page.change("collect", {}, {name: "领取", happened: async () => { if (state === "broken") throw new Error("x"); return state; }, again: now => { drawn.push(now); }});
    sent = 0;
    answer = lost;
    await assert.rejects(press(), e => e.code === "unsure" && e.message.includes("待核实") && !/没有成功|失败|已领取/.test(e.message), name);
    await assert.rejects(press(), e => e.code === "unsure");
    assert.equal(sent, 1, name + ": the second press sends nothing");
    assert.equal(main.children.length, 1);
    const box = main.children[0], look = box.children.find(n => n.tag === "button");
    assert.ok(box.shown && box.all.includes("待核实") && look.textContent === "去核实");
    for (state of [null, "broken"]) {  // still nobody can say
      await look.handlers.click();
      assert.ok(main.children.includes(box) && said.textContent.includes("仍待核实"));
      await assert.rejects(press(), e => e.code === "unsure");
    }
    assert.equal(sent, 1);
    state = ended;
    await look.handlers.click();
    assert.equal(main.children.length, 0);
    assert.ok(said.textContent.includes(ended ? "已经生效，没有重复操作" : "没有生效"), said.textContent);
    assert.deepEqual(drawn, [ended]);
    answer = says(true, {tx: "0x1"});
    assert.equal((await press()).tx, "0x1");  // looked up, so it may be pressed again
    assert.equal(sent, 2);
  }
  // A clear no is told as one, and leaves nothing to check.
  answer = says(false, {error: "not_listed", message: "没有这个名称的有效挂牌。"});
  await assert.rejects(page.change("withdraw", {}, {name: "下架", happened: async () => true}), e => e.code === "not_listed");
  assert.equal(main.children.length, 0);
  console.log("ok");
})().catch(error => { console.error(error); process.exitCode = 1; });
