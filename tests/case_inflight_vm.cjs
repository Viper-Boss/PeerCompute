// Browserless Node VM tests for per-(order, entry) in-flight duplicate-POST guard in case.js (AG92).
// Uses Node built-ins only (zero Playwright / Chromium dependency).
// Usage: node tests/case_inflight_vm.cjs <web_dir>
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[2] || path.resolve(__dirname, "..", "src", "peercompute", "web");

const ORDER_A = "0x" + "a".repeat(64);
const ORDER_B = "0x" + "b".repeat(64);

function matchesSimple(node, sel) {
  if (!node || !node.tag || node.tag === "#text") return false;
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
  showModal() {}
  close() { if (this.handlers.close) this.handlers.close(); }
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

function createHarness({sellerSide = true, useRealAsk = false} = {}) {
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
    [ORDER_A, makeCaseView(ORDER_A, {side: sellerSide ? "seller" : "buyer"})],
    [ORDER_B, makeCaseView(ORDER_B, {side: sellerSide ? "seller" : "buyer"})],
  ]);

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
        const v = views.get(order);
        return {ok: true, json: async () => JSON.parse(JSON.stringify(v))};
      }
      const buyerView = url.match(/^\/api\/orders\/(0x[0-9a-f]+)\/case$/);
      if (buyerView) {
        const v = views.get(buyerView[1]);
        return {ok: true, json: async () => JSON.parse(JSON.stringify(v))};
      }
      if (url === "/api/appeal" || url.match(/^\/api\/orders\/0x[0-9a-f]+\/dispute$/)) {
        const req = Object.assign(deferred(), {url, body: JSON.parse(options.body || "{}")});
        posts.push(req);
        const res = await req.promise;
        if (res.throwError) throw res.throwError;
        return {ok: res.status >= 200 && res.status < 300, json: async () => res.body};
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
      doubts,
      caseInFlight,
      caseInFlightKey,
      setShownCase: v => { shownCase = v; },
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
    openCases,
    setCasesBody: b => { casesBody = b; },
    setView: (order, v) => { views.set(order, v); },
  };
}

function buttonsByText(root, text) {
  return root.querySelectorAll("button").filter(b => b.allText === text);
}

function buttonsForKey(root, h, order, entry) {
  const key = h.api.caseInFlightKey(order, entry);
  return root.querySelectorAll("button").filter(b => b.dataset && b.dataset.caseKey === key);
}

async function run() {
  // 0. Collision-free key check
  {
    const h = createHarness({sellerSide: true});
    assert.notEqual(h.api.caseInFlightKey("a:b", "c"), h.api.caseInFlightKey("a", "b:c"));
    assert.notEqual(h.api.caseInFlightKey(ORDER_A, "appeal"), h.api.caseInFlightKey(ORDER_A, "appeal-withdrawal"));
    assert.notEqual(h.api.caseInFlightKey(ORDER_A, "appeal"), h.api.caseInFlightKey(ORDER_B, "appeal"));
  }

  // 1. 4c-i: Seller dual buttons (table row + detail) for same (order, entry) — both directions
  for (const firstIdx of [0, 1]) {
    const h = createHarness({sellerSide: true});
    h.setCasesBody(makeCasesPayload([{order: ORDER_A, status: "no appeal", entries: []}]));
    await h.api.loadCases();
    await flushMicrotasks();
    buttonsByText(h.byId.cases, "查看")[0].click();
    await flushMicrotasks();

    const dual = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal");
    assert.equal(dual.length, 2, "expected table row + detail buttons");
    const otherIdx = 1 - firstIdx;

    // Click first button -> both buttons immediately disabled; second click & direct enterCase blocked.
    const p1 = dual[firstIdx].click();
    await flushMicrotasks();
    assert.equal(h.asks.length, 1);
    assert.equal(dual[0].disabled, true);
    assert.equal(dual[1].disabled, true);

    dual[otherIdx].click();
    const directDuringAsk = await h.api.enterCase(ORDER_A, "appeal", {answer: true});
    assert.equal(directDuringAsk, false);
    assert.equal(h.asks.length, 1, "second dialog must not open while ask is in flight");
    assert.equal(h.posts.length, 0);

    // Confirm ask -> 1 POST sent; both buttons remain disabled; second click & direct enterCase blocked.
    h.asks[0].resolve({text: "reason-" + firstIdx, extra: false});
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    assert.equal(dual[0].disabled, true);
    assert.equal(dual[1].disabled, true);

    dual[otherIdx].click();
    const directDuringPost = await h.api.enterCase(ORDER_A, "appeal", {answer: true});
    assert.equal(directDuringPost, false);
    assert.equal(h.asks.length, 1);
    assert.equal(h.posts.length, 1, "second POST must not fire while POST is in flight");

    // Resolve POST -> guard cleared cleanly.
    h.setCasesBody(makeCasesPayload([{order: ORDER_A, status: "appealed", entries: [{entry: "appeal"}]}]));
    h.setView(ORDER_A, makeCaseView(ORDER_A, {side: "seller", ways: [{open: true, who: "seller", do: "appeal-withdrawal", until: 1767312000}]}));
    h.posts[0].resolve({status: 200, body: {already: false}});
    await p1;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(h.toasts[0].text, "已登记。正文只保存在本机。");
  }

  // 2. 4c-ii: Seller background loadCases() redraw during ask AND during POST
  {
    const h = createHarness({sellerSide: true});
    h.setCasesBody(makeCasesPayload([{order: ORDER_A, status: "no appeal", entries: []}]));
    await h.api.loadCases();
    await flushMicrotasks();
    buttonsByText(h.byId.cases, "查看")[0].click();
    await flushMicrotasks();

    const p1 = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    assert.equal(h.asks.length, 1);

    // Background redraw while ask dialog is open
    await h.api.loadCases();
    await flushMicrotasks();
    const redrawnDuringAsk = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal");
    assert.equal(redrawnDuringAsk.length, 2);
    assert.ok(redrawnDuringAsk.every(b => b.disabled), "redrawn buttons must be disabled during ask");
    redrawnDuringAsk[0].click();
    redrawnDuringAsk[1].click();
    assert.equal(h.asks.length, 1);

    // Confirm ask -> POST pending -> background redraw again
    h.asks[0].resolve({text: "seller-4c-ii", extra: true});
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    await h.api.loadCases();
    await flushMicrotasks();
    const redrawnDuringPost = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal");
    assert.equal(redrawnDuringPost.length, 2);
    assert.ok(redrawnDuringPost.every(b => b.disabled), "redrawn buttons must be disabled during POST");
    redrawnDuringPost[0].click();
    redrawnDuringPost[1].click();
    assert.equal(await h.api.enterCase(ORDER_A, "appeal", {answer: true}), false);
    assert.equal(h.asks.length, 1);
    assert.equal(h.posts.length, 1);

    // Resolve POST -> guard released and redrawn buttons reflect cleared state (if still same state)
    h.posts[0].resolve({status: 200, body: {already: true}});
    await p1;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(h.toasts[0].text, "之前已经登记过，没有重复登记。");
    assert.ok(buttonsForKey(h.byId.cases, h, ORDER_A, "appeal").every(b => !b.disabled));
  }

  // 3. 4c-iii: Buyer showCase() redraw during ask AND during POST
  {
    const h = createHarness({sellerSide: false});
    const box = new Element("div");
    box.id = "buyer-card-a";
    h.byId.orders.append(box);
    await h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();

    const p1 = buttonsForKey(box, h, ORDER_A, "answer")[0].click();
    await flushMicrotasks();
    assert.equal(h.asks.length, 1);

    // Redraw while ask is open
    await h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    const redrawnDuringAsk = buttonsForKey(box, h, ORDER_A, "answer");
    assert.equal(redrawnDuringAsk.length, 1);
    assert.equal(redrawnDuringAsk[0].disabled, true);
    redrawnDuringAsk[0].click();
    assert.equal(h.asks.length, 1);

    // Confirm ask -> redraw while POST is in flight
    h.asks[0].resolve({text: "buyer-4c-iii", extra: false});
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    await h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    const redrawnDuringPost = buttonsForKey(box, h, ORDER_A, "answer");
    assert.equal(redrawnDuringPost.length, 1);
    assert.equal(redrawnDuringPost[0].disabled, true);
    redrawnDuringPost[0].click();
    assert.equal(await h.api.enterCase(ORDER_A, "answer", {answer: true}), false);
    assert.equal(h.posts.length, 1);

    h.posts[0].resolve({status: 200, body: {already: false}});
    await p1;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(buttonsForKey(box, h, ORDER_A, "answer")[0].disabled, false);
  }

  // 4. Cancel, real Escape/close, ask rejection, HTTP error all release guard & allow retry
  {
    // 4a. Cancel via ask returning false
    const h = createHarness({sellerSide: true});
    await h.api.loadCases();
    await flushMicrotasks();
    const btn = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0];
    const pCancel = btn.click();
    await flushMicrotasks();
    h.asks[0].resolve(false);
    await pCancel;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(btn.disabled, false);
    assert.equal(h.posts.length, 0);

    // 4b. ask rejects
    const pAskErr = btn.click();
    await flushMicrotasks();
    h.asks[1].reject(new Error("dialog boom"));
    await pAskErr;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(btn.disabled, false);
    assert.equal(h.toasts.at(-1).bad, true);
    assert.match(h.toasts.at(-1).text, /dialog boom/);

    // 4c. HTTP 400 error from POST
    const pHttpErr = btn.click();
    await flushMicrotasks();
    h.asks[2].resolve({text: "try-bad", extra: false});
    await flushMicrotasks();
    h.posts[0].resolve({status: 400, body: {error: "bad", message: "拒绝请求"}});
    await pHttpErr;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(btn.disabled, false);
    assert.equal(h.api.doubts.size, 0);

    // 4d. Retry succeeds after all failures
    const pRetry = btn.click();
    await flushMicrotasks();
    h.asks[3].resolve({text: "try-ok", extra: false});
    await flushMicrotasks();
    assert.equal(h.posts.length, 2);
    h.posts[1].resolve({status: 200, body: {already: false}});
    await pRetry;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(h.toasts.at(-1).text, "已登记。正文只保存在本机。");
  }

  // 4e. Real ask() Escape/close path releases guard cleanly
  {
    const h = createHarness({sellerSide: true, useRealAsk: true});
    await h.api.loadCases();
    await flushMicrotasks();
    const btn = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0];
    const pEsc = btn.click();
    await flushMicrotasks();
    const dialog = h.docBody.querySelector("dialog");
    assert.ok(dialog);
    assert.equal(btn.disabled, true);
    assert.equal(h.api.caseInFlight.size, 1);
    dialog.close(); // Escape closes dialog without confirm
    await pEsc;
    await flushMicrotasks();
    assert.equal(h.api.caseInFlight.size, 0);
    assert.equal(btn.disabled, false);
    assert.equal(h.posts.length, 0);
  }

  // 5. offline & unsure release caseInFlight AND preserve doubts (去核实) reconciliation
  for (const mode of ["offline", "unsure"]) {
    const h = createHarness({sellerSide: true});
    await h.api.loadCases();
    await flushMicrotasks();
    const btn = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0];

    const p1 = btn.click();
    await flushMicrotasks();
    h.asks[0].resolve({text: "maybe-sent", extra: false});
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    if (mode === "offline") {
      h.posts[0].resolve({throwError: new TypeError("network down")});
    } else {
      h.posts[0].resolve({status: 502, body: {error: "uncertain", message: "状态未知", unsure: true}});
    }
    await p1;
    await flushMicrotasks();

    assert.equal(h.api.caseInFlight.size, 0, `${mode} must release caseInFlight`);
    assert.equal(btn.disabled, false, `${mode} must re-enable button`);
    assert.equal(h.api.doubts.has(ORDER_A + "appeal"), true, `${mode} must preserve exact about=order+entry doubt key`);

    // Trying again before 去核实 must be stopped by doubts (0 extra POSTs)
    const pBlocked = btn.click();
    await flushMicrotasks();
    h.asks[1].resolve({text: "second-attempt", extra: false});
    await pBlocked;
    await flushMicrotasks();
    assert.equal(h.posts.length, 1, `${mode} retry before reconciliation must not send second POST`);
    assert.match(h.toasts.at(-1).text, /去核实/);

    // Reconcile as NOT happened -> doubt cleared -> clean retry sends POST
    const verifyBtn = buttonsByText(h.main, "去核实")[0];
    assert.ok(verifyBtn);
    await verifyBtn.click();
    await flushMicrotasks();
    assert.equal(h.api.doubts.size, 0);
    assert.match(h.toasts.at(-1).text, /没有生效/);

    const pAfter = btn.click();
    await flushMicrotasks();
    h.asks[2].resolve({text: "retried-after-verify", extra: false});
    await flushMicrotasks();
    assert.equal(h.posts.length, 2);
    h.posts[1].resolve({status: 200, body: {already: false}});
    await pAfter;
    assert.equal(h.api.caseInFlight.size, 0);
  }

  // 5b. Reconciliation where entry DID happen on-chain clears doubt without duplicate POST
  {
    const h = createHarness({sellerSide: true});
    await h.api.loadCases();
    await flushMicrotasks();
    const btn = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0];
    const p1 = btn.click();
    await flushMicrotasks();
    h.asks[0].resolve({text: "already-landed", extra: false});
    await flushMicrotasks();
    h.posts[0].resolve({throwError: new TypeError("drop")});
    await p1;
    await flushMicrotasks();

    h.setView(ORDER_A, makeCaseView(ORDER_A, {side: "seller", timeline: [{what: "appeal"}]}));
    await buttonsByText(h.main, "去核实")[0].click();
    await flushMicrotasks();
    assert.equal(h.api.doubts.size, 0);
    assert.match(h.toasts.at(-1).text, /已经生效，没有重复操作/);
  }

  // 6. Different order and different entry on same order are NOT blocked
  {
    const h = createHarness({sellerSide: true});
    h.setView(ORDER_A, makeCaseView(ORDER_A, {
      side: "seller",
      ways: [
        {open: true, who: "seller", do: "appeal", until: 1767312000},
        {open: true, who: "seller", do: "appeal-withdrawal", until: 1767312000},
      ],
    }));
    await h.api.loadCases();
    await flushMicrotasks();
    buttonsByText(h.byId.cases, "查看")[0].click();
    await flushMicrotasks();

    const btnA1 = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0];
    const btnA2 = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal-withdrawal")[0];
    const btnB1 = buttonsForKey(h.byId.cases, h, ORDER_B, "appeal")[0];

    const pA1 = btnA1.click();
    await flushMicrotasks();
    assert.equal(btnA1.disabled, true);
    assert.equal(btnA2.disabled, false, "different entry on same order must stay enabled");
    assert.equal(btnB1.disabled, false, "different order must stay enabled");

    const pA2 = btnA2.click();
    const pB1 = btnB1.click();
    await flushMicrotasks();
    assert.equal(h.asks.length, 3);

    h.asks[0].resolve({text: "A-appeal", extra: false});
    h.asks[1].resolve({text: "A-withdraw", extra: false});
    h.asks[2].resolve({text: "B-appeal", extra: false});
    await flushMicrotasks();
    assert.equal(h.posts.length, 3);
    assert.deepEqual(
      h.posts.map(p => [p.body.order, p.body.entry, p.body.text]),
      [
        [ORDER_A, "appeal", "A-appeal"],
        [ORDER_A, "appeal-withdrawal", "A-withdraw"],
        [ORDER_B, "appeal", "B-appeal"],
      ],
    );
    for (const p of h.posts) p.resolve({status: 200, body: {already: false}});
    await Promise.all([pA1, pA2, pB1]);
    assert.equal(h.api.caseInFlight.size, 0);
  }

  // 7. Switching orders / closing modal while ask is open preserves exact order, text, evidence, target
  {
    // Seller switches shownCase from ORDER_A to ORDER_B + background redraw during ask
    const h = createHarness({sellerSide: true});
    await h.api.loadCases();
    await flushMicrotasks();
    buttonsByText(h.byId.cases, "查看")[0].click();
    await flushMicrotasks();

    const pSeller = buttonsForKey(h.byId.cases, h, ORDER_A, "appeal")[0].click();
    await flushMicrotasks();
    h.api.setShownCase(ORDER_B);
    await h.api.loadCases();
    await flushMicrotasks();
    assert.equal(h.api.getShownCase(), ORDER_B);

    h.asks[0].resolve({text: "pinned-seller-A", extra: true});
    await flushMicrotasks();
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].url, "/api/appeal");
    assert.deepEqual(h.posts[0].body, {
      order: ORDER_A,
      entry: "appeal",
      text: "pinned-seller-A",
      with_answer: true,
      agreed: true,
    });
    h.posts[0].resolve({status: 200, body: {already: false}});
    await pSeller;

    // Buyer closes ORDER_A card and opens ORDER_B while ask is open
    const hb = createHarness({sellerSide: false});
    const boxA = new Element("div");
    boxA.id = "buyer-box-a";
    const boxB = new Element("div");
    boxB.id = "buyer-box-b";
    hb.byId.orders.append(boxA, boxB);
    await hb.api.showCase({order: ORDER_A}, boxA);
    await flushMicrotasks();

    const pBuyer = buttonsForKey(boxA, hb, ORDER_A, "answer")[0].click();
    await flushMicrotasks();
    hb.openCases.delete(ORDER_A);
    boxA.replaceChildren();
    await hb.api.showCase({order: ORDER_B}, boxB);
    await flushMicrotasks();

    hb.asks[0].resolve({text: "pinned-buyer-A", extra: false});
    await flushMicrotasks();
    assert.equal(hb.posts.length, 1);
    assert.equal(hb.posts[0].url, `/api/orders/${ORDER_A}/dispute`);
    assert.deepEqual(hb.posts[0].body, {
      entry: "answer",
      text: "pinned-buyer-A",
      with_answer: false,
      agreed: true,
    });
    hb.posts[0].resolve({status: 200, body: {already: false}});
    await pBuyer;
  }

  console.log("ok: case.js inflight VM tests passed (4c-i, 4c-ii, 4c-iii, release/retry, Escape, doubts, isolation, payload pinning)");
}

run().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
