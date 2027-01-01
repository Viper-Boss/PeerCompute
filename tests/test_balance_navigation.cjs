// Run the real tab switch, order and balance functions with a controllable clock and local, made-up answers.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {test} = require("node:test");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), hall = read("hall.js");
const code = [/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(hall)[0]).join("\n") + "\n"
  + ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read).join("\n")
  + "\n" + hall.slice(hall.indexOf("let quoteDue ="), hall.indexOf('$("limits").textContent'))
  + "\nfunction showQuote() { $('quote').textContent = draft.id; } showOrders = () => {};"
  + "\nObject.assign(this, {show, api, checkLink, rememberFixed, known: linkKnown, begun: id => paying.add(id)});";
const settle = () => new Promise(resolve => setImmediate(resolve));
const id = "0x" + "1".repeat(64), detail = "orders/" + id;
const paying = {order: id, state: "None", phase: "paying"}, paid = {order: id, state: "Funded", phase: "working"};
const refused = {order: id, state: "unpaid", phase: "failed"}, unsure = {order: id, state: "None", payment: {state: "unknown"}};
const balance = amount => ({balance: String(amount), address: "0x" + "b".repeat(40), drafts: []});

async function open(storage = new Map()) {
  const nodes = {}, node = id => nodes[id] ||= Object.assign(new Element("section"), {id, focus() { page.document.activeElement = this; }});
  const timers = new Map(), waiting = [], calls = [];
  let timer = 0, state = "online", checks = 0;
  const page = {
    URLSearchParams, Node: Element, console, setInterval: () => 1, addEventListener() {}, loadFees() {}, loadChecks() {},
    location: {hash: "", pathname: "/"}, sessionStorage: {
      getItem: k => storage.get(k) || null, setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k)},
    setTimeout(f, ms) { if (ms) timers.set(++timer, f); return timer; }, clearTimeout(n) { timers.delete(n); },
    document: {getElementById: node, createElement: tag => new Element(tag), body: new Element("body"), activeElement: null,
      querySelectorAll: () => [], querySelector: () => ({id: "tab-fees"})},
    fetch: (where, options) => new Promise((give, fail) => {
      const about = where.slice(5), answer = async said => {
        const link = state;
        give({ok: !said?.error, headers: {get: () => link}, json: async () => said});
        await settle();
      };
      calls.push((options.method || "GET") + " " + about);
      if (about.startsWith("link")) answer({state, since: 1_800_000_000});
      else waiting.push({about, answer, fail: async () => { fail(new TypeError("test")); await settle(); }});
    })};
  node("main").append(node("orders"));
  node("orders").before = box => node("main").prepend(box);
  vm.runInNewContext(code, page, {timeout: 3000});
  await page.known;
  const take = about => {
    const at = waiting.findIndex(w => w.about === about);
    assert.ok(at >= 0, "missing request: " + about);
    return waiting.splice(at, 1)[0];
  };
  const w = {page, timers, take, calls, top: () => node("who").textContent, message: () => node("main").textContent,
    quote: () => node("quote").textContent, see: () => node("main").querySelector("button").handlers.click(),
    async tab(name) { w.displayed = false; page.show(name).then(() => { w.displayed = true; }); await settle(); return take("state"); },
    async orders(...orders) {
      await take("orders").answer({orders});
      await take("streams").answer({offered: false});
    },
    async start(...orders) {
      await (await w.tab("orders")).answer(balance(5000000));
      await w.orders(...orders);
    },
    async leave(...drafts) { await (await w.tab("fees")).answer({...balance(5000000), drafts}); },
    async tick(about = detail) {
      assert.equal(timers.size, 1, "a single follow-up is due");
      const [[n, f]] = timers;
      timers.delete(n);
      f(); await settle(); return take(about);
    },
    async lose() { state = "lost"; page.api("fees"); await settle(); await take("fees").answer({}); },
    async reconnect() { state = "online"; checks++; page.checkLink(); await settle(); await take("state").answer(balance(5000000)); },
    idle() {
      assert.deepEqual(waiting.map(w => w.about), []);
      assert.equal(timers.size, 0);
      assert.deepEqual(calls.filter(c => !c.startsWith("GET ")), Array(checks).fill("POST link/check"));
    }};
  return w;
}

test("payment completes on another tab, an older balance cannot undo it", async () => {
  const w = await open(); await w.start(paying);
  const old = await w.tab("fees");
  await (await w.tick()).answer(paying);
  const later = await w.tab("checks");
  await (await w.tick()).answer(paid);
  await old.answer(balance(5000000)); assert.match(w.top(), /余额待更新/);
  await w.take("state").answer(balance(4820000)); await later.answer(balance(5000000));
  assert.match(w.top(), /余额 4\.82 /);
  assert.equal(w.calls.filter(c => c === "GET streams").length, 1);
  w.idle();
});

test("a late first list cannot undo a payment confirmed while away", async () => {
  const w = await open(); w.page.begun(id);
  await (await w.tab("orders")).answer(balance(5000000)); await w.leave();
  await (await w.tick()).answer(paid); await w.take("state").answer(balance(4820000));
  await w.orders(paying); assert.match(w.top(), /余额 4\.82 /); w.idle();
});

test("a first list that arrives after navigation still starts the check", async () => {
  const w = await open();
  await (await w.tab("orders")).answer(balance(5000000)); await w.leave();
  await w.orders(unsure);
  await (await w.tick()).answer(paid); await w.take("state").answer(balance(4820000));
  assert.match(w.top(), /余额 4\.82 /); w.idle();
});

test("two pending payments share one check, with no unrelated orders followed", async () => {
  const other = "0x" + "2".repeat(64), unrelated = "0x" + "3".repeat(64);
  const w = await open(); await w.start(paying, {...unsure, order: other}); await w.leave();
  await (await w.tick("orders")).answer({orders: [paid, {...paying, order: other}, {...paying, order: unrelated}]});
  const first = w.take("state");
  await (await w.tick("orders/" + other)).answer({...paid, order: other});
  await w.take("state").answer(balance(4600000)); await first.answer(balance(4820000));
  assert.match(w.top(), /余额 4\.6 /); w.idle();
});

test("no pending payment, or a refusal: no extra balance read", async () => {
  for (const initial of [paid, paying]) {
    const w = await open(); await w.start(initial); await w.leave();
    if (initial === paying) await (await w.tick()).answer(refused);
    assert.match(w.top(), /余额 5 /); assert.equal(w.message(), ""); w.idle();
  }
});

test("an incomplete or mismatched answer cannot settle a pending payment", async () => {
  const w = await open(); await w.start(paying); await w.leave();
  for (const bad of [null, {order: id}, {...paid, order: "0x" + "4".repeat(64)}]) await (await w.tick()).answer(bad);
  assert.match(w.top(), /余额 5 /);
  await (await w.tick()).answer(paid); await w.take("state").answer(balance(4820000));
  assert.match(w.top(), /余额 4\.82 /); w.idle();
});

test("returning to orders discards a stale background answer", async () => {
  const w = await open(); await w.start(paying); await w.leave();
  const old = await w.tick();
  await w.start(paying);
  await old.answer(refused);
  await (await w.tick("orders")).answer({orders: [paid]}); await w.take("streams").answer({offered: false});
  await w.take("state").answer(balance(4820000));
  await (await w.tab("fees")).answer(balance(4820000)); assert.match(w.top(), /余额 4\.82 /); w.idle();
});

test("read-only mode stops checks, and a prior answer is ignored after reconnect", async () => {
  const w = await open(); await w.start(paying); await w.leave();
  const old = await w.tick(); await w.lose(); w.idle(); await w.reconnect();
  await old.answer(paid); assert.match(w.top(), /余额 5 /);
  await (await w.tick()).answer(paid); await w.take("state").answer(balance(4820000));
  assert.match(w.top(), /余额 4\.82 /); w.idle();
  const other = await open(); await other.start(paying); await other.leave(); await other.lose(); other.idle();
});

test("unknown payment or read errors: stop after a bounded wait and point to orders", async () => {
  const w = await open(); await w.start(unsure); await w.leave();
  for (let n = 0; n < 8 && w.timers.size; ++n) {
    const request = await w.tick();
    if (n % 2) await request.answer(unsure); else await request.fail();
  }
  assert.match(w.message(), /我的订单/); assert.doesNotMatch(w.message(), /已付款/); w.idle();
  await (await w.tab("checks")).answer(balance(5000000)); assert.match(w.message(), /我的订单/); w.idle();
  await w.start(refused); assert.equal(w.message(), ""); await w.leave(); w.idle();
});

test("confirmed payment and failed balance read: say what was paid", async () => {
  const w = await open(); await w.start(paying); await w.leave();
  await (await w.tick()).answer(paid); await w.take("state").fail();
  assert.match(w.top(), /余额待更新/); assert.match(w.message(), /已付款，不用再付/); w.idle();
});

const saved = (text = id) => new Map([["pending-fixed", text]]);
const draft = {id: "A", order: id, state: "reserved", expires_in: 100, held_for: 60};

test("a fresh tab finds a payment in state or in the rechecked draft, without opening a quote", async () => {
  for (const reply of [null, {state: "paying"}, {state: "paid"}, {state: "failed", may_be_paid: true}]) {
    const w = await open();
    await w.leave(reply ? draft : {...draft, state: "paying"});
    if (reply) await w.take("quotes/A").answer({...draft, ...reply});
    assert.match(w.message(), /查看原单/); assert.equal(w.quote(), "");
    await (await w.tick()).answer(paid); await w.take("state").answer(balance(4820000));
    assert.match(w.top(), /余额 4\.82 /);
    assert.equal(w.calls.some(c => c === "GET orders" || c.endsWith("/answer")), false);
    w.idle();
  }
});

test("a reload after losing /pay checks only the original number, even if its old quote remains", async () => {
  const storage = saved(), w = await open(storage);
  await w.leave(draft);
  assert.equal(w.displayed, true, "a pending lookup does not block the page");
  const check = w.take(detail); await w.leave();
  assert.equal(w.quote(), ""); assert.match(w.message(), /查看原单/);
  await check.answer(unsure); await (await w.tick()).answer(paid);
  await w.take("state").answer(balance(4820000)); assert.equal(storage.size, 0);
  assert.match(w.message(), /已查到原单/); w.idle();
  const seen = w.see(); await settle(); await w.take("state").answer(balance(4820000)); await w.orders(paid); await seen;
  assert.equal(w.page.document.activeElement.id, "order-" + id);
  await w.leave(); assert.equal(w.message(), ""); assert.ok(!w.calls.some(c => c.endsWith("/answer"))); w.idle();
  const next = await open(storage); await next.leave(); next.idle();
});

test("a simultaneous draft and saved number share one check, and a later stale state cannot rearm it", async () => {
  const storage = saved(), w = await open(storage), active = {...draft, state: "paying"};
  await w.leave(active); await w.leave(active);
  await (await w.tick()).answer(paid); await w.take("state").answer(balance(4820000));
  await (await w.tab("checks")).answer({...balance(4820000), drafts: [active]});
  assert.equal(w.calls.filter(c => c === "GET " + detail).length, 1);
  assert.equal(storage.size, 0); w.idle();
});

test("an earlier recovery reply cannot overwrite the newer order list", async () => {
  const storage = saved(), w = await open(storage);
  await w.leave(); const earlier = w.take(detail);
  await w.start(refused); await earlier.answer(paid); await w.leave();
  assert.equal(storage.size, 0); assert.equal(w.message(), ""); w.idle();
});

test("a missing, mismatched or unreachable original is never called unpaid or repeatedly requested", async () => {
  for (const answer of [{error: "no_record"}, {...paid, order: "0x" + "2".repeat(64)}, null]) {
    const w = await open(saved()); await w.leave();
    const check = w.take(detail); if (answer) await check.answer(answer); else await check.fail();
    await w.leave(); assert.match(w.message(), /核实/); assert.doesNotMatch(w.message(), /没有付款|已付款|已查到/); w.idle();
  }
});

test("a lost connection retires the old check, even when an answer comes after reconnecting", async () => {
  const storage = saved(), w = await open(storage);
  await w.leave(); const first = w.take(detail); await w.lose(); assert.equal(w.message(), ""); w.idle();
  await w.reconnect(); await first.answer(refused); assert.equal(storage.size, 1);
  await w.take(detail).answer(paid); await w.take("state").answer(balance(4820000));
  assert.equal(storage.size, 0); assert.match(w.top(), /余额 4\.82 /); w.idle();
});

test("only four unique, strictly formatted numbers can be retained and checked", async () => {
  for (const bad of ["oops", id + "/answer", id + "\n", id + ",bad", "0x" + "B".repeat(64), Array(5).fill(id).join(",")]) {
    const w = await open(saved(bad)); await w.leave(); assert.equal(w.message(), ""); w.idle();
  }
  const storage = new Map(), w = await open(storage);
  const ids = [1, 2, 3, 4, 5].map(i => "0x" + String(i).repeat(64));
  for (const n of [...ids, ids[3], "not a number"]) w.page.rememberFixed(n, true);
  assert.deepEqual([...storage], [["pending-fixed", ids.slice(1).join(",")]]);
  const next = await open(storage); await next.leave();
  for (const order of ids.slice(1)) await next.take("orders/" + order).answer({...refused, order});
  assert.equal(storage.size, 0); next.idle();
});

test("a disabled storage slot cannot prevent following a payment reported by the hall", async () => {
  const denied = k => { if (k === "pending-fixed") throw new Error("storage is disabled"); };
  const w = await open({get: denied, set: denied, delete: denied});
  w.page.rememberFixed(id, true); await w.leave({...draft, state: "paying"});
  await (await w.tick()).answer(paid); await w.take("state").answer(balance(4820000));
  assert.match(w.top(), /余额 4\.82 /); w.idle();
});
