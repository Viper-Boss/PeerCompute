// Run: node tests/test_unsure_quote.cjs src/peercompute/web
// Node's built-ins only. A quote whose payment was sent and not answered: nobody knows whether it was paid, and the quote is still on the page. The
// answers are made up. One line of JSON goes out: {name of the case: null, or what was wrong}.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), START = '$("limits").textContent = LIMITS;', hall = read("hall.js");
assert.ok(hall.includes(START));
const code = ["ui.js", "fees.js", "checks.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js", "market.js", "case.js"].map(read).join("\n") + "\n" + hall.split(START)[0]
  + "\nlet questions = 0, opened_ = []; ask = async () => { needLink(); questions++; return true; }; show = async name => { opened_.push(name); };"
  + "\nObject.assign(this, {revealed: order => open.has(order), notice: orders => { const box = document.createElement('div'); repeatedPayment(box, orders); return box.textContent; }});"
  + "\nObject.assign(this, {known: linkKnown, lay: d => { draft = d; showQuote(); }, drop: dropQuote, hears: state => linkHeard(state), questions: () => questions, opened: () => opened_.join(), quote: () => draft && draft.id});";
const settle = async () => { for (let i = 0; i < 40; i++) await new Promise(r => setImmediate(r)); };
const quote = n => ({id: "Q" + n, order: "0x" + String(n).repeat(64), state: "reserved", model: "made up", price: "180000", list_price: null, fee: "1800", budget: "180000", seller_net: "178200", seller: "0x" + "2".repeat(40), revision: 1,
  expires_in: 300, held_for: 100, delivery_window: 600, review_window: 600, max_prompt_chars: 2000, max_output_tokens: 256, pricing: {kind: "fixed"}, schedule: {machines: null}, price_block: null, instead_of: null,
  if_rejected: {back_to_you: "90000", seller_net: "89100", maintenance_fee: "900"}, exposure: null, limit: null, trouble: null});

async function open() {
  const nodes = {}, main = new Element("main"), sent = [], storage = new Map(), node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
  let program = {}, now = "online";
  const page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setInterval: () => 1, clearInterval() {}, addEventListener() {}, location: {hash: "#key=k", pathname: "/", reload() {}}, setTimeout: () => 1, clearTimeout() {},
    matchMedia: () => ({matches: false, addEventListener() {}}), history: {replaceState() {}},
    sessionStorage: {getItem: k => storage.get(k) || null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k)},
    fetch: async (where, options) => {
      const about = where.slice(5), said = about === "link" ? {state: now, since: 0} : program[about.replace(/0x\d+/, "N").replace(/Q\d/, "Q")];
      if (options.method === "POST") sent.push(about);
      if (!said) throw new TypeError("made up");
      return {ok: !said.error, headers: {get: () => now}, json: async () => JSON.parse(JSON.stringify(said))};
    }};
  page.document = {createElement: tag => Object.assign(new Element(tag), {focus() { page.document.activeElement = this; }}), getElementById: node, body: new Element("body"), activeElement: null, querySelector: what => what === "main" ? main : null, querySelectorAll: () => [], addEventListener() {}};
  vm.runInNewContext(code, page, {timeout: 3000});
  await page.known; await settle();
  const press = async (root, name) => { const b = root.find(n => n.tag === "button" && n.textContent.startsWith(name))[0]; assert.ok(b, name); node("toast").textContent = ""; await b.handlers.click(); await settle(); return b; };
  return {page, sent, main, saved: () => [...storage].filter(([k]) => k !== "key"), toast: () => node("toast").textContent, doubts: () => main.children.length, answers(more) { program = more; },
    async lay(n) { page.lay(quote(n)); node("quote").find(n => n.id === "prompt")[0].value = "a made up question"; await settle(); },
    pay: () => press(node("quote"), "核对并锁款"), look: () => press(main, "去核实"), lost() { now = "lost"; page.hears("lost"); }};
}
const PAY = n => "quotes/Q" + n + "/pay", FIRST = /是否已经付款还不知道，现在不能再付。请先点“去核实”查询原单/;
const order = (state, payment) => ({"orders/N": {order: quote(1).order, state, payment, phase: null}});
async function unsure() {
  const w = await open(); await w.lay(1); await w.pay();
  assert.deepEqual([w.page.questions(), w.sent, w.doubts()], [1, [PAY(1)], 1]); assert.match(w.toast(), /待核实/);
  assert.deepEqual(w.saved(), [["pending-fixed", quote(1).order]], "only the order number, never the question");
  return w;
}

const cases = {
  async "a payment that is answered"() {
    const w = await open(); await w.lay(1); w.answers({"quotes/Q/pay": {order: quote(1).order}}); await w.pay();
    assert.deepEqual([w.page.questions(), w.sent, w.doubts(), w.page.opened(), w.page.quote()], [1, [PAY(1)], 0, "orders", null]);
    assert.ok(w.page.revealed(quote(1).order));
    assert.equal(w.page.notice([]), "");
  },
  async "another window submitted this quote"() {
    const w = await open(), id = quote(1).order;
    await w.lay(1); w.answers({"quotes/Q/pay": {order: id, already: true}}); await w.pay();
    assert.deepEqual([w.page.opened(), w.page.quote(), w.page.revealed(id), w.sent], ["orders", null, false, [PAY(1)]]);
    const other = {order: quote(2).order, state: "Delivered", payment: {state: "confirmed"}};
    const words = o => w.page.notice([other, {order: id, ...o}]);
    assert.match(w.page.notice([other]), /待核实/);
    assert.match(words({state: "None", phase: "paying"}), /没有再次锁款.*待核实/);
    assert.match(words({state: "Funded", payment: {state: "unknown"}}), /待核实/);
    assert.match(words({state: "unpaid", phase: "failed"}), /原单未付款/);
    assert.match(words({state: "Delivered", payment: {state: "confirmed"}}), /原单已有锁款记录/);
    assert.match(words({state: "Refunded"}), /原单已有锁款记录/);
    await w.lay(3); w.answers({"quotes/Q/pay": {order: quote(3).order, already: false}}); await w.pay();
    assert.equal(w.page.notice([other]), "");
  },
  async "checking an earlier payment leaves a newer draft intact"() {
    const w = await unsure(); await w.lay(3);
    w.answers(order("Funded", {state: "confirmed"})); await w.look();
    assert.deepEqual([w.page.quote(), w.page.revealed(quote(1).order), w.sent], ["Q3", false, [PAY(1)]]);
  },
  async "not asked again while nobody knows"() {
    const w = await unsure();
    for (let n = 0; n < 2; n++) {
      await w.pay(); assert.deepEqual([w.page.questions(), w.sent.length, w.doubts()], [1, 1, 1]); assert.match(w.toast(), FIRST); assert.doesNotMatch(w.toast(), /没有付款|已付款|失败/, "neither yes nor no");
      assert.equal((w.page.document.activeElement || {}).textContent, "去核实", "the way to find out is at hand");
      await w.look(); assert.match(w.toast(), /仍待核实/);  // nobody can say yet
    }
  },
  async "drawn anew it is still the same quote"() { const w = await unsure(); await w.lay(1); await w.pay(); assert.deepEqual([w.page.questions(), w.sent.length], [1, 1]); assert.match(w.toast(), FIRST); },
  async "it was paid"() {
    const w = await unsure(); w.answers(order("Funded", {state: "confirmed"})); await w.look();
    assert.deepEqual([w.doubts(), w.page.opened(), w.page.quote(), w.sent.length], [0, "orders", null, 1]); assert.match(w.toast(), /已经生效，没有重复操作/);
  },
  async "it was not paid, and may be"() {
    const w = await unsure(); w.answers({...order("unpaid", {state: "refused"}), "quotes/Q/pay": {order: quote(1).order}}); await w.look(); assert.match(w.toast(), /没有生效/); assert.deepEqual([w.doubts(), w.page.quote()], [0, "Q1"]);
    assert.deepEqual(w.saved(), []);
    await w.pay(); assert.deepEqual([w.page.questions(), w.sent], [2, [PAY(1), PAY(1)]]);
  },
  async "missing or unrelated evidence is not proof of nonpayment"() {
    const w = await unsure(), id = quote(1).order, other = quote(2).order;
    for (const evidence of [{error: "no_record", message: "none"}, {order: other, state: "unpaid"},
      {order: id, payment: {order: other, state: "confirmed"}}, {order: id, payment: {state: "unrecognised"}},
      {order: id, state: "unpaid", phase: "paying"}, {order: id, state: "unusable"}]) {
      w.answers({"orders/N": evidence}); await w.look();
      assert.match(w.toast(), /仍待核实/);
      assert.deepEqual(w.saved(), [["pending-fixed", id]]);
      await w.pay();
      assert.deepEqual([w.doubts(), w.page.questions(), w.sent], [1, 1, [PAY(1)]]);
    }
    w.answers({"quotes/Q/cancel": {cancelled: true, paid: false}});
    await w.page.drop();
    assert.deepEqual([w.doubts(), w.saved()], [0, []]);
  },
  async "a quote timeout does not prove nonpayment"() {
    const w = await unsure();
    w.page.lay({...quote(1), held_for: 0});
    const text = w.page.document.getElementById("quote").textContent;
    assert.match(text, /已过期.*付款状态待核实/);
    assert.doesNotMatch(text, /已过期.*没有付款/);
  },
  async "another quote is not in doubt"() {
    const w = await unsure(); await w.lay(3); w.answers({"quotes/Q/pay": {order: quote(3).order}}); await w.pay(); assert.deepEqual([w.page.questions(), w.sent, w.doubts()], [2, [PAY(1), PAY(3)], 1]);
  },
  async "read only"() { const w = await unsure(); w.lost(); await w.pay(); assert.deepEqual([w.page.questions(), w.sent.length, w.doubts()], [1, 1, 1]); assert.match(w.toast(), /只读/); }};
(async () => {
  const said = {};
  for (const [name, one] of Object.entries(cases)) said[name] = await one().then(() => null, error => String(error.stack));
  console.log(JSON.stringify(said));
})();
