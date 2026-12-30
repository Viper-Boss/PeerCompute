// Run: node tests/test_loss_limits_ui.cjs src/peercompute/web
// Node's built-ins only. The own limit on the buyer's page: answers that come too late, and the words of a refusal.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag) { Object.assign(this, {tag, children: [], handlers: {}, dataset: {}, own: ""}); }
  get textContent() { return this.own + this.children.map(c => c.textContent ?? c).join("|"); }
  set textContent(text) { this.own = text; this.children = []; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  find(test) { return this.children.flatMap(c => c instanceof Element ? [...(test(c) ? [c] : []), ...c.find(test)] : []); }
}
const timers = [], page = {
  document: {createElement: tag => new Element(tag), getElementById: () => new Element("div"), querySelectorAll: () => [], activeElement: null, body: new Element("body")},
  location: {hash: "#key=k", pathname: "/"}, sessionStorage: {setItem() {}, getItem: () => "k"}, history: {replaceState() {}}, URLSearchParams, Node: Element, console,
  setTimeout: (act, after) => timers.push({act, after}), clearTimeout: id => { if (id) timers[id - 1] = null; }, fetch: async () => { throw new Error("nothing is asked here"); }};
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8");
vm.runInNewContext(read("ui.js") + read("limit.js") + "\nObject.assign(this, {latest, waysOf, blockedBy, refusedBy, showCost, lossLines, stakeLines, REFUSED_FOR, limitIs: x => { own = x; }});", page, {timeout: 3000});
const plain = x => JSON.parse(JSON.stringify(x)), rest = () => new Promise(go => setImmediate(go));
const pause = () => { for (const t of timers.splice(0, timers.length, ...timers.map(() => null))) if (t) t.act(); };

(async () => {
  // -- only the answer to the latest question counts
  const open = [], shown = [];
  const ask = what => new Promise((yes, no) => open.push({what, yes, no})), form = page.latest(ask, got => shown.push(got && got.said ? got.said.of : got && got.error ? "error" : got));
  form.want({input: 1});
  form.want({input: 12});
  pause();
  assert.deepEqual(plain(open.map(q => q.what)), [{input: 12}], "one question for one pause in the typing");
  form.want({input: 12});
  assert.equal(timers.filter(Boolean).length, 0, "the same is not asked twice");
  form.want({input: 120});
  pause();
  open[1].yes({of: 120});
  await rest();
  open[0].yes({of: 12});
  await rest();
  assert.equal(shown.at(-1), 120, "the late answer to the shorter question is thrown away");
  assert.ok(!shown.includes(12));
  form.want({input: 7});
  pause();
  form.want(null);
  open[2].yes({of: 7});
  await rest();
  assert.equal(shown.at(-1), null, "nothing to ask any more, so nothing is shown");
  form.want({input: 8});
  pause();
  open[3].no(new Error("gone"));
  await rest();
  assert.equal(shown.at(-1), "error");
  // Before a payment it is asked anew, and there is no payment if somebody typed meanwhile.
  const pay = form.now({input: 8});
  open[4].yes({of: 8});
  assert.equal((await pay).of, 8);
  const overtaken = form.now({input: 8});
  form.want({input: 9});
  open[5].yes({of: 8});
  await assert.rejects(overtaken, /没有付款/);
  assert.equal(shown.at(-1), "waiting");
  const lost = form.now({input: 9});
  open[6].no(new Error("gone"));
  await assert.rejects(lost, /gone/);
  // Another limit gives another answer to the same question, and the one under way is of the old limit.
  form.want({input: 5});
  pause();
  form.forget();
  form.want({input: 5});
  pause();
  assert.equal(open.length, 9);
  open[8].yes({of: "new limit"});
  open[7].yes({of: "old limit"});
  await rest();
  assert.equal(shown.at(-1), "new limit");

  // -- the words. Amounts are whole numbers of any size.
  const huge = "9007199254740993000001", loss = (a, b) => ({buyer_objects: a, buyer_silent: b, seller: a});
  const staged = {rule: "staged", locked: "9", first: loss("8550", "17100"), confirmed: loss("8000", huge)}, fixed = {rule: "fixed", locked: "9", first: loss("4", "9"), confirmed: null};
  const ways = ["shorter_question", "shorter_answer", "shorter_step", "cheaper"].map(way => ({way, most: "80"}));
  const over = {most: "8000", silent: true, loss: huge, fits: false, ways: [...ways, {way: "object_in_time", most: null}, {way: "raise_limit", most: huge}, {way: "a new one", most: "1"}]};
  const box = new Element("div"), buttons = root => root.find(n => n.tag === "button").map(n => n.textContent);
  let set = null;
  assert.equal(page.blockedBy(box, {exposure: staged, limit: {...over, fits: true}, damaged: false}, {}), null);
  assert.equal(page.blockedBy(box, {exposure: staged, limit: null, damaged: false}, {}), null, "no limit: as before");
  const said = page.blockedBy(box, {exposure: staged, limit: over, damaged: false}, {asked: 130, steps: [200, null], rates: ["80"], answer: n => { set = n; }}).textContent;
  for (const words of ["9007199254740993.000001 模拟 USDC", "你的限额是 0.008 模拟 USDC，算上没按时异议", "把问题缩短到 80 字符以内，现在是 130 字符", "把“回答最多”降到 80 字符以内",
    "选每段不超过 80 字符的卖家，现在列出的都不符合", "选输出单价不超过每千字符 0.00008 模拟 USDC 的卖家", "把限额提高到 9007199254740993.000001 模拟 USDC"]) assert.ok(said.includes(words), words + " in " + said);
  assert.deepEqual(buttons(box), ["改成 80 字符", "去改算法", "去提高限额"]);
  await box.find(n => n.tag === "button")[0].handlers.click();
  assert.equal(set, "80");
  assert.ok(page.waysOf({...over, ways}, {steps: [80]})[2][0].endsWith("80 字符的卖家"), "one of them fits");
  assert.match(page.waysOf({...over, ways}, {})[3][0], /每次不超过 0\.00008/);
  // A file that cannot be read, and a loss that nobody can compute, are never taken for "no limit".
  for (const [view, mine] of [[{exposure: staged, limit: null, damaged: true}, null], [{exposure: null, limit: null, damaged: false}, {limit: {most: "1", silent: true}, damaged: false}],
    [{exposure: null, limit: {most: "1", silent: true, loss: null, fits: false, ways: []}, damaged: false}, null]]) {
    page.limitIs(mine);
    assert.match(page.blockedBy(new Element("div"), view, {}).textContent, /不能付款/);
  }
  page.limitIs({limit: null, damaged: false});
  assert.equal(page.blockedBy(box, {exposure: null, limit: null, damaged: false}, {}), null);
  const cost = new Element("div");
  page.showCost(cost, {exposure: fixed, limit: null, damaged: false});
  for (const words of ["交付后|0.000004|0.000009", "按时拒收", "不能证明用了哪个模型，也不保证质量", "没有用但已经确认收到的内容，照样要付款"]) assert.ok(cost.textContent.includes(words), cost.textContent);
  assert.deepEqual(plain(page.lossLines(staged, null)).map(l => l[0]), ["第一次确认前按时异议，最多损失", "第一次确认前没按时异议，最多损失", "确认过之后按时异议，最多损失", "确认过之后没按时异议，最多损失", "你的每单损失限额"]);

  // -- a refusal: what was paid or given back is said by the program alone, never by the page
  assert.deepEqual(Object.keys(page.REFUSED_FOR).sort(), ["loss_limit_unreadable", "over_loss_limit", "seller_loss_limit"]);
  for (const code of Object.keys(page.REFUSED_FOR)) for (const byUse of [true, false]) {
    const root = new Element("div");
    page.refusedBy(root, {code, message: "MESSAGE"}, byUse);
    const all = root.textContent;
    assert.ok(all.includes("MESSAGE"), code);
    assert.doesNotMatch(all, /没有付款|没有扣款|名额已|已释放|已退回/, code);
    assert.ok(/怎样才能下单/.test(all) || buttons(root).length, "what to do next: " + code);
    if (code === "seller_loss_limit") {
      assert.match(all, /数字不公开/);
      assert.doesNotMatch(all, /\d/, "the seller's number is not known here");
      assert.equal(all.includes("改短"), byUse, "a fixed price does not get smaller by shorter words");
    }
  }

  // -- orders that are paid: new records, those of earlier versions, and the earlier rule
  assert.equal(page.stakeLines({confirmed: {output: 0}, exposure: staged})[0][1], "按时异议 0.00855，没按时异议 0.0171 模拟 USDC");
  assert.match(page.stakeLines({confirmed: {output: 40}, exposure: staged})[0][1], /^按时异议 0\.008，/);
  assert.match(page.stakeLines({confirmed: undefined, exposure: {...fixed, rule: "metered"}})[0][1], /^按时异议 0\.000004，/);
  assert.match(page.stakeLines({confirmed: {output: 40}, at_risk: {after_a_confirmation: {buyer: "5", buyer_silent: "10", seller: "5"}}})[0][1], /^按时异议 0\.000005，/);
  assert.equal(page.stakeLines({}).length, 0);
  console.log("ok");
})().catch(error => { console.error(error); process.exitCode = 1; });
