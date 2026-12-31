// Browserless Node VM tests for per-order answer availability pre-check in case.js (AG109).
// Uses Node built-ins only (zero Playwright / Chromium dependency).
// Usage: node tests/case_answer_availability_vm.cjs <web_dir>
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[2] || path.resolve(__dirname, "..", "src", "peercompute", "web");

const ORDER_A = "0x" + "a".repeat(64);
const ORDER_B = "0x" + "b".repeat(64);
const WARN_UNVERIFIED = "未能核实本机是否仍保留回答，本次登记不会附带回答原文。";
const EXTRA_LABEL = "把交付的结果一起存进本机文件，便于以后交给复核方";
const BUYER_EXTRA_LABEL = "把收到的结果一起存进本机文件，便于以后交给复核方";

function matchesSimple(node, sel) {
  if (!node || !node.tag || node.tag === "#text") return false;
  if (sel === "dialog[open]") {
    return node.tag.toLowerCase() === "dialog" && Boolean(node.open || Object.prototype.hasOwnProperty.call(node.attrs, "open"));
  }
  if (sel.startsWith("#")) return node.id === sel.slice(1);
  if (sel.startsWith(".")) return node.className.split(/\s+/).filter(Boolean).includes(sel.slice(1));
  const dot = sel.indexOf(".");
  if (dot > 0) {
    return node.tag.toLowerCase() === sel.slice(0, dot).toLowerCase()
      && node.className.split(/\s+/).filter(Boolean).includes(sel.slice(dot + 1));
  }
  return node.tag.toLowerCase() === sel.toLowerCase();
}

function walkElements(root, fn) {
  for (const child of root.children) {
    if (child && child.tag && child.tag !== "#text") {
      fn(child);
      walkElements(child, fn);
    }
  }
}

class Element {
  constructor(tag) {
    Object.assign(this, {
      tag,
      className: "",
      id: "",
      textContent: "",
      dataset: {},
      children: [],
      handlers: {},
      attrs: {},
      parent: null,
      disabled: false,
      type: "",
      accept: "",
      value: "",
      files: [],
      hidden: false,
      open: false,
      style: {},
      checked: false,
      maxLength: 0,
      _disconnected: false,
    });
    this.classList = {
      contains: cls => this.className.split(/\s+/).filter(Boolean).includes(cls),
    };
  }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children.find(c => c && c.tag !== "#text") || null; }
  get lastElementChild() {
    for (let i = this.children.length - 1; i >= 0; i--) {
      if (this.children[i] && this.children[i].tag !== "#text") return this.children[i];
    }
    return null;
  }
  get isConnected() {
    if (this._disconnected) return false;
    let cur = this;
    while (cur.parent) cur = cur.parent;
    return !cur._disconnected && cur.id !== "" && cur.tag !== "#detached";
  }
  get allText() {
    let out = this.textContent || "";
    for (const c of this.children) {
      if (typeof c === "object" && c) out += c.allText;
    }
    return out;
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n && typeof n === "object") {
        n.parent = this;
        this.children.push(n);
      } else if (n !== null && n !== undefined) {
        const textNode = new Element("#text");
        textNode.textContent = String(n);
        textNode.parent = this;
        this.children.push(textNode);
      }
    }
  }
  prepend(...nodes) {
    const items = [];
    for (const n of nodes) {
      if (n && typeof n === "object") {
        n.parent = this;
        items.push(n);
      } else if (n !== null && n !== undefined) {
        const textNode = new Element("#text");
        textNode.textContent = String(n);
        textNode.parent = this;
        items.push(textNode);
      }
    }
    this.children.unshift(...items);
  }
  replaceChildren(...nodes) {
    for (const c of this.children) {
      if (c && typeof c === "object") c.parent = null;
    }
    this.children = [];
    this.textContent = "";
    this.append(...nodes);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
    this.parent = null;
    this._disconnected = true;
  }
  setAttribute(k, v) {
    const s = String(v);
    this.attrs[k] = s;
    this[k] = s;
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : this[k];
  }
  addEventListener(k, fn) { this.handlers[k] = fn; }
  querySelector(sel) {
    const found = this.querySelectorAll(sel);
    return found.length ? found[0] : null;
  }
  querySelectorAll(sel) {
    const parts = sel.split(",").map(s => s.trim()).filter(Boolean);
    const results = [];
    for (const part of parts) {
      if (part.startsWith(":scope>")) {
        const target = part.slice(":scope>".length);
        for (const child of this.children) {
          if (matchesSimple(child, target)) results.push(child);
        }
      } else {
        walkElements(this, node => {
          if (matchesSimple(node, part)) results.push(node);
        });
      }
    }
    return results;
  }
  closest() { return null; }
  contains(node) {
    let found = false;
    walkElements(this, n => { if (n === node) found = true; });
    return found;
  }
  focus() {}
  scrollIntoView() {}
  showModal() {
    this.open = true;
    this.attrs.open = "";
  }
  close() {
    this.open = false;
    delete this.attrs.open;
    if (this.handlers.close) this.handlers.close();
  }
  click() { if (this.handlers.click) return this.handlers.click(); }
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

async function flushMicrotasks(turns = 16) {
  for (let i = 0; i < turns; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

function makeCaseView(order, {
  side = "seller",
  ways = [{open: true, who: side, do: side === "seller" ? "appeal" : "answer", until: 1767312000}],
  timeline = [],
  sending = false,
  holds = {files: true, answer: true},
} = {}) {
  return {
    order,
    side,
    state: "Rejected",
    question: "quality",
    status: "no appeal",
    kind: "fixed",
    amount: "1000000",
    clocks: [],
    final: {back: "500000", seller_net: "495000", fee: "5000", adds_up: true, failed_then: {}},
    stakes: null,
    findings: [],
    timeline,
    sending,
    ways,
    holds,
    register: true,
  };
}

function makeCasesPayload(orders) {
  return {
    running: [],
    orders: orders.map(({order, amount = "1000000", status = "no appeal", entries = []}) => ({
      order,
      amount,
      status,
      entries,
      by_use: null,
    })),
    total: orders.length,
  };
}

function createHarness({sellerSide = true, useRealAsk = true} = {}) {
  const docBody = new Element("body");
  docBody.id = "body";
  const main = new Element("main");
  main.id = "main";
  docBody.append(main);
  const byId = {};
  const ids = sellerSide ? ["cases", "who", "toast"] : ["orders", "who", "toast"];
  for (const id of ids) {
    const e = new Element("div");
    e.id = id;
    main.append(e);
    byId[id] = e;
  }

  let casesBody = makeCasesPayload([
    {order: ORDER_A, status: "no appeal", entries: []},
    {order: ORDER_B, status: "no appeal", entries: []},
  ]);
  const views = new Map([
    [ORDER_A, makeCaseView(ORDER_A, {side: sellerSide ? "seller" : "buyer", holds: {files: true, answer: true}})],
    [ORDER_B, makeCaseView(ORDER_B, {side: sellerSide ? "seller" : "buyer", holds: {files: true, answer: true}})],
  ]);

  let viewHandler = null;
  const viewCalls = [];
  const asks = [];
  const posts = [];
  const toasts = [];
  const openCases = sellerSide ? undefined : new Set();

  const sandbox = {
    Node: Element,
    document: {
      createElement: tag => new Element(tag),
      getElementById: id => byId[id] || null,
      querySelector: sel => sel === "main" ? main : docBody.querySelector(sel),
      querySelectorAll: sel => docBody.querySelectorAll(sel),
      activeElement: null,
      addEventListener() {},
      body: docBody,
    },
    location: {hash: "#key=local", pathname: "/", reload() {}},
    sessionStorage: {setItem() {}, getItem: () => "local"},
    history: {replaceState() {}},
    addEventListener() {},
    URLSearchParams,
    Blob,
    URL: {createObjectURL: () => "blob:test", revokeObjectURL() {}},
    setTimeout: () => 1,
    clearTimeout() {},
    setInterval: () => 1,
    console,
    fetch: async (url, options = {}) => {
      if (url === "/api/cases") {
        return {ok: true, json: async () => JSON.parse(JSON.stringify(casesBody))};
      }
      if (url === "/api/case") {
        const {order} = JSON.parse(options.body || "{}");
        const rec = {order, url};
        viewCalls.push(rec);
        if (viewHandler) return viewHandler(order, rec);
        const v = views.get(order);
        return {ok: true, json: async () => JSON.parse(JSON.stringify(v))};
      }
      const buyerView = url.match(/^\/api\/orders\/(0x[0-9a-f]+)\/case$/);
      if (buyerView) {
        const order = buyerView[1];
        const rec = {order, url};
        viewCalls.push(rec);
        if (viewHandler) return viewHandler(order, rec);
        const v = views.get(order);
        return {ok: true, json: async () => JSON.parse(JSON.stringify(v))};
      }
      if (url === "/api/appeal" || url.match(/^\/api\/orders\/0x[0-9a-f]+\/dispute$/)) {
        const body = JSON.parse(options.body || "{}");
        posts.push({url, body});
        return {ok: true, json: async () => ({already: false})};
      }
      throw new Error("unexpected fetch: " + url);
    },
  };
  if (!sellerSide) sandbox.openCases = openCases;
  sandbox.window = sandbox;

  for (const name of ["ui.js", "case.js"]) {
    vm.runInNewContext(fs.readFileSync(path.join(webDir, name), "utf8"), sandbox, {filename: name, timeout: 3000});
  }

  vm.runInNewContext(`
    const __origToast = toast;
    toast = function(text, bad) {
      globalThis.__toasts.push({text, bad: Boolean(bad)});
      return __origToast(text, bad);
    };
    if (!globalThis.__useRealAsk) {
      ask = function(opts) {
        const req = globalThis.__deferred();
        req.opts = opts;
        globalThis.__asks.push(req);
        return req.promise;
      };
    }
    this.__test = {
      loadCases,
      showCase,
      enterCase,
      caseInFlight,
      caseInFlightKey,
      getShownCase: () => shownCase,
    };
  `, Object.assign(sandbox, {
    __toasts: toasts,
    __asks: asks,
    __deferred: deferred,
    __useRealAsk: useRealAsk,
  }));

  return {
    docBody,
    main,
    byId,
    api: sandbox.__test,
    asks,
    posts,
    toasts,
    viewCalls,
    setCasesBody: b => { casesBody = b; },
    setView: (order, v) => { views.set(order, v); },
    setViewHandler: fn => { viewHandler = fn; },
  };
}

function buttonsByText(root, text) {
  return root.querySelectorAll("button").filter(b => b.allText === text);
}

function buttonsForKey(root, h, order, entry) {
  const key = h.api.caseInFlightKey(order, entry);
  return root.querySelectorAll("button").filter(b => b.dataset && b.dataset.caseKey === key);
}

function confirmRealDialog(h, text, {checkExtra = false} = {}) {
  const dialog = h.docBody.querySelector("dialog");
  assert.ok(dialog, "expected open confirmation dialog");
  const ta = dialog.querySelector("textarea");
  ta.value = text;
  const checks = dialog.querySelectorAll("input").filter(i => i.type === "checkbox");
  if (checkExtra) {
    assert.equal(checks.length, 2, "expected with_answer + agree checkboxes");
    checks[0].checked = true;
    checks[0].handlers.change && checks[0].handlers.change();
  }
  const agree = checks[checks.length - 1];
  agree.checked = true;
  agree.handlers.change && agree.handlers.change();
  const submit = dialog.querySelectorAll("button").find(b => b.className.includes("do") || b.className.includes("danger"));
  assert.ok(submit, "expected dialog confirm button");
  assert.equal(submit.disabled, false, "confirm button should be enabled after agree");
  submit.click();
  return dialog;
}

async function run() {
  // 1. Seller list button with holds.answer=true: fetches view, shows checkbox; checked=true and unchecked=false.
  for (const checkExtra of [true, false]) {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    await h.api.loadCases();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 0);

    const p = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 1);
    assert.equal(h.viewCalls[0].order, ORDER_A);

    const dialog = h.docBody.querySelector("dialog");
    assert.ok(dialog);
    assert.ok(dialog.allText.includes(EXTRA_LABEL), "checkbox label must be shown when holds.answer=true");
    assert.ok(!dialog.allText.includes(WARN_UNVERIFIED), "unverified warning must not appear on valid response");
    const checks = dialog.querySelectorAll("input").filter(i => i.type === "checkbox");
    assert.equal(checks.length, 2);

    confirmRealDialog(h, checkExtra ? "with-answer" : "without-answer", {checkExtra});
    await p;
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    assert.deepEqual(h.posts[0].body, {
      order: ORDER_A,
      entry: "appeal",
      text: checkExtra ? "with-answer" : "without-answer",
      with_answer: checkExtra,
      agreed: true,
    });
    assert.equal(h.api.caseInFlight.size, 0);
  }

  // 2. Seller list button with holds.answer=false: fetches view, NO checkbox, sends with_answer: false.
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    h.setView(ORDER_A, makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: false}}));
    await h.api.loadCases();
    await flushMicrotasks();

    const p = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 1);
    const dialog = h.docBody.querySelector("dialog");
    assert.ok(dialog);
    assert.ok(!dialog.allText.includes(EXTRA_LABEL), "checkbox label must be omitted when holds.answer=false");
    assert.ok(!dialog.allText.includes(WARN_UNVERIFIED), "warning only applies to failed/invalid verification");
    const checks = dialog.querySelectorAll("input").filter(i => i.type === "checkbox");
    assert.equal(checks.length, 1, "only agree checkbox should remain");

    confirmRealDialog(h, "erased-answer");
    await p;
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, false);
  }

  // 3. Seller detail button checks live availability too (answer erased after detail panel opened).
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    h.setCasesBody(makeCasesPayload([{order: ORDER_A, status: "no appeal", entries: []}]));
    await h.api.loadCases();
    await flushMicrotasks();
    buttonsByText(h.byId.cases, "查看")[0].click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 1, "opening detail fetches initial view");

    // Answer disappears before Seller clicks detail 申诉 button
    h.setView(ORDER_A, makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: false}}));
    const dual = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal");
    assert.equal(dual.length, 2, "table + detail buttons expected");
    const p = dual[1].click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 2, "detail button must perform fresh live view check");

    const dialog = h.docBody.querySelector("dialog");
    assert.ok(dialog);
    assert.ok(!dialog.allText.includes(EXTRA_LABEL), "detail button must omit checkbox when answer was erased");
    assert.equal(dialog.querySelectorAll("input").filter(i => i.type === "checkbox").length, 1);
    confirmRealDialog(h, "detail-live-erased");
    await p;
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, false);
  }

  // 4. Read failures (HTTP 500, HTTP 503, network error): NO checkbox, clear warning, with_answer: false, zero auto-upload.
  for (const mode of ["http-500", "http-503", "network"]) {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    await h.api.loadCases();
    await flushMicrotasks();
    h.setViewHandler(async () => {
      if (mode === "network") throw new TypeError("network down");
      const status = mode === "http-500" ? 500 : 503;
      return {ok: false, status, json: async () => ({error: "boom", message: "unavailable"})};
    });

    const p = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 1);
    assert.equal(h.posts.length, 0, "zero auto-upload on read failure");

    const dialog = h.docBody.querySelector("dialog");
    assert.ok(dialog);
    assert.ok(!dialog.allText.includes(EXTRA_LABEL), `${mode}: must omit checkbox`);
    assert.ok(dialog.allText.includes(WARN_UNVERIFIED), `${mode}: must display unverified warning`);
    assert.equal(dialog.querySelectorAll("input").filter(i => i.type === "checkbox").length, 1);

    confirmRealDialog(h, "after-" + mode);
    await p;
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, false);
  }

  // 5. Invalid/incomplete fresh view responses: missing/wrong order, non-object/array fresh,
  // missing/null/array holds, non-boolean holds.answer -> NO checkbox, warning shown, with_answer: false.
  const withoutKey = (obj, key) => {
    const copy = {...obj};
    delete copy[key];
    return copy;
  };
  const invalidViews = [
    ["omitted-order", withoutKey(makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: true}}), "order")],
    ["wrong-order", makeCaseView(ORDER_B, {side: "seller", holds: {files: true, answer: true}})],
    ["fresh-null", null],
    ["fresh-array", []],
    ["fresh-string", "ok"],
    ["missing-holds", withoutKey(makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: true}}), "holds")],
    ["holds-null", makeCaseView(ORDER_A, {side: "seller", holds: null})],
    ["holds-array", makeCaseView(ORDER_A, {side: "seller", holds: []})],
    ["answer-undefined", makeCaseView(ORDER_A, {side: "seller", holds: {files: true}})],
    ["answer-null", makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: null}})],
    ["answer-string-true", makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: "true"}})],
    ["answer-number-1", makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: 1}})],
    ["answer-object", makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: {}}})],
  ];
  for (const [name, payload] of invalidViews) {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    await h.api.loadCases();
    await flushMicrotasks();
    h.setViewHandler(async () => ({ok: true, json: async () => payload}));

    const p = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    const dialog = h.docBody.querySelector("dialog");
    assert.ok(dialog, `${name}: expected dialog`);
    assert.ok(!dialog.allText.includes(EXTRA_LABEL), `${name}: invalid view must omit checkbox`);
    assert.ok(dialog.allText.includes(WARN_UNVERIFIED), `${name}: invalid view must show warning`);
    assert.equal(dialog.querySelectorAll("input").filter(i => i.type === "checkbox").length, 1, `${name}: only agree checkbox`);
    confirmRealDialog(h, "invalid-" + name);
    await p;
    await flushMicrotasks();
    assert.equal(h.posts.length, 1, `${name}: expected 1 post`);
    assert.equal(h.posts[0].body.order, ORDER_A, `${name}: expected ORDER_A`);
    assert.equal(h.posts[0].body.with_answer, false, `${name}: expected with_answer: false`);
  }

  // 6. Late detail pre-check after switching Seller detail view to Order B: aborts cleanly, zero stale modal, zero POST, releases guard.
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    await h.api.loadCases();
    await flushMicrotasks();
    buttonsByText(h.byId.cases, "查看")[0].click();
    await flushMicrotasks();
    assert.equal(h.api.getShownCase(), ORDER_A);

    const lateA = deferred();
    h.setViewHandler(async order => {
      if (order === ORDER_A) return lateA.promise;
      return {ok: true, json: async () => makeCaseView(order, {side: "seller", holds: {files: true, answer: true}})};
    });

    const pA = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[1].click();
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 1);
    assert.equal(h.docBody.querySelector("dialog"), null);

    // Switch Seller detail view to ORDER_B while ORDER_A pre-check is still pending
    buttonsByText(h.byId.cases, "查看")[1].click();
    await flushMicrotasks();
    assert.equal(h.api.getShownCase(), ORDER_B);

    // Resolve stale ORDER_A pre-check -> must abort cleanly
    lateA.resolve({ok: true, json: async () => makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: true}})});
    await pA;
    await flushMicrotasks();
    assert.equal(h.docBody.querySelector("dialog"), null, "no stale modal may open");
    assert.equal(h.posts.length, 0);
    assert.equal(h.api.caseInFlight.size, 0, "guard must be released cleanly");
  }

  // 7. Background loadCases() redraw while view() pre-check is pending does NOT abort active pre-check.
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    h.setCasesBody(makeCasesPayload([{order: ORDER_A, status: "no appeal", entries: []}]));
    await h.api.loadCases();
    await flushMicrotasks();
    buttonsByText(h.byId.cases, "查看")[0].click();
    await flushMicrotasks();

    const gate = deferred();
    let gateUsed = false;
    h.setViewHandler(async order => {
      if (!gateUsed && order === ORDER_A) {
        gateUsed = true;
        return gate.promise;
      }
      return {ok: true, json: async () => makeCaseView(order, {side: "seller", holds: {files: true, answer: true}})};
    });

    const p = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 1);

    // Trigger background loadCases() redraw while pre-check is still pending
    await h.api.loadCases();
    await flushMicrotasks();
    assert.equal(h.docBody.querySelector("dialog"), null);
    assert.ok(buttonsForKey(h.byId.cases, h, ORDER_A, "appeal").every(b => b.disabled));

    // Resolve pre-check -> modal opens normally for ORDER_A
    gate.resolve({ok: true, json: async () => makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: false}})});
    await flushMicrotasks();
    const dialog = h.docBody.querySelector("dialog");
    assert.ok(dialog, "modal must still open after background loadCases() redraw");
    assert.ok(dialog.allText.includes(ORDER_A));
    assert.ok(!dialog.allText.includes(EXTRA_LABEL));
    confirmRealDialog(h, "after-bg-redraw");
    await p;
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, false);
  }

  // 8. Double-click while pre-check view() is pending: only 1 view call, 1 dialog, 1 POST.
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    await h.api.loadCases();
    await flushMicrotasks();
    const gate = deferred();
    h.setViewHandler(async () => gate.promise);

    const btn = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0];
    const p1 = btn.click();
    await flushMicrotasks();
    assert.equal(btn.disabled, true);
    btn.click();
    const p2 = h.api.enterCase(ORDER_A, "appeal", null);
    assert.equal(await p2, false);
    assert.equal(h.viewCalls.length, 1, "double-click must only issue 1 view call");

    gate.resolve({ok: true, json: async () => makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: true}})});
    await flushMicrotasks();
    assert.equal(h.docBody.querySelectorAll("dialog").length, 1);
    confirmRealDialog(h, "single-click-only", {checkExtra: true});
    await p1;
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, true);
  }

  // 9. Cancel (button + Escape) and reopen: releases guard, zero POST, fresh re-check on reopen.
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    await h.api.loadCases();
    await flushMicrotasks();
    const btn = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0];

    // First open: answer=true, cancel via button
    const p1 = btn.click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 1);
    const d1 = h.docBody.querySelector("dialog");
    assert.ok(d1.allText.includes(EXTRA_LABEL));
    buttonsByText(d1, "返回，不操作")[0].click();
    await p1;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(h.posts.length, 0);

    // Second open: answer=true, cancel via Escape
    const p2 = btn.click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 2, "reopen must trigger fresh view check");
    const d2 = h.docBody.querySelector("dialog");
    d2.close();
    await p2;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(h.posts.length, 0);

    // Third open: answer erased in the meantime -> checkbox gone
    h.setView(ORDER_A, makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: false}}));
    const p3 = btn.click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 3);
    const d3 = h.docBody.querySelector("dialog");
    assert.ok(!d3.allText.includes(EXTRA_LABEL));
    confirmRealDialog(h, "reopen-erased");
    await p3;
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, false);
  }

  // 10. dialog[open] guard & Buyer side behavior (direct null verifies; detail keeps c.holds)
  {
    // Direct enterCase with holds=null on Buyer side still performs fresh check
    const hb = createHarness({sellerSide: false, useRealAsk: true});
    hb.setView(ORDER_A, makeCaseView(ORDER_A, {side: "buyer", holds: {files: true, answer: false}}));
    const pDirect = hb.api.enterCase(ORDER_A, "answer", null);
    await flushMicrotasks();
    assert.equal(hb.viewCalls.length, 1);
    const d = hb.docBody.querySelector("dialog");
    assert.ok(d && !d.allText.includes(BUYER_EXTRA_LABEL));
    confirmRealDialog(hb, "buyer-direct-null");
    await pDirect;
    assert.equal(hb.posts.length, 1);
    assert.equal(hb.posts[0].body.with_answer, false);

    // Buyer detail button keeps using c.holds from showCase view (no extra view call)
    const box = new Element("div");
    box.id = "buyer-box";
    hb.byId.orders.append(box);
    hb.setView(ORDER_A, makeCaseView(ORDER_A, {side: "buyer", holds: {files: true, answer: true}}));
    await hb.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    const callsBeforeClick = hb.viewCalls.length;
    const pBtn = buttonsForKey(box, hb, ORDER_A, "answer")[0].click();
    await flushMicrotasks();
    assert.equal(hb.viewCalls.length, callsBeforeClick, "buyer detail keeps c.holds");
    assert.ok(hb.docBody.querySelector("dialog").allText.includes(BUYER_EXTRA_LABEL));
    confirmRealDialog(hb, "buyer-detail-holds", {checkExtra: true});
    await pBtn;
    assert.equal(hb.posts[1].body.with_answer, true);

    // If another dialog[open] exists when pre-check finishes, abort cleanly without stacking modals
    const hs = createHarness({sellerSide: true, useRealAsk: true});
    await hs.api.loadCases();
    await flushMicrotasks();
    const gate = deferred();
    hs.setViewHandler(async () => gate.promise);
    const pStacked = buttonsForKey(hs.byId.cases, hs, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    const existing = new Element("dialog");
    existing.showModal();
    hs.docBody.append(existing);
    gate.resolve({ok: true, json: async () => makeCaseView(ORDER_A, {side: "seller", holds: {files: true, answer: true}})});
    await pStacked;
    await flushMicrotasks();
    assert.equal(hs.docBody.querySelectorAll("dialog").length, 1);
    assert.equal(hs.posts.length, 0);
    assert.equal(hs.api.caseInFlight.size, 0);
  }

  // 11. Entry without words.extra (appeal-withdrawal) skips answer availability pre-check
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    h.setCasesBody(makeCasesPayload([{order: ORDER_A, status: "appealed", entries: [{entry: "appeal"}]}]));
    await h.api.loadCases();
    await flushMicrotasks();
    const p = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal-withdrawal")[0].click();
    await flushMicrotasks();
    assert.equal(h.viewCalls.length, 0, "withdrawal should not pre-check answer availability");
    confirmRealDialog(h, "withdraw-now");
    await p;
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.entry, "appeal-withdrawal");
    assert.equal(h.posts[0].body.with_answer, false);
  }

  console.log("ok: case.js answer availability VM tests passed");
}

run().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
