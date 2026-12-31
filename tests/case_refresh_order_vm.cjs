// Browserless Node VM regression tests for case.js async display races (AG85 A-D2, AG88).
// Uses Node built-ins only (zero Playwright / Chromium dependency).
// Usage: node tests/case_refresh_order_vm.cjs <web_dir>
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
  click() {
    if (this.handlers.click) return this.handlers.click();
  }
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
  action = "appeal",
  characters = 111,
  state = "Rejected",
  status = "no appeal",
} = {}) {
  return {
    order,
    side,
    state,
    question: "quality",
    status,
    kind: "fixed",
    amount: "1000000",
    clocks: [],
    final: {back: "500000", seller_net: "495000", fee: "5000", adds_up: true, failed_then: {}},
    stakes: null,
    findings: [{kind: "fact", code: "received", basis: "signature", characters}],
    timeline: [{at: 1767225600, by: "buyer", what: "rejected", block: 100, index: 0, digest: "0x1234567890abcdef"}],
    ways: action ? [{open: true, who: side, do: action, until: 1767312000}] : [],
    holds: {files: true, answer: true},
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

function createHarness({sellerSide = true} = {}) {
  const byId = {};
  const ids = sellerSide ? ["cases", "who", "toast"] : ["orders", "who", "toast"];
  for (const id of ids) {
    const e = new Element("div");
    e.id = id;
    byId[id] = e;
  }

  const casesQueue = [];
  const viewQueue = [];
  const checkQueue = [];
  const toasts = [];
  const openCases = sellerSide ? undefined : new Set();

  const sandbox = {
    Node: Element,
    document: {
      createElement: tag => new Element(tag),
      getElementById: id => byId[id] || null,
      querySelector: () => new Element("main"),
      querySelectorAll: () => [],
      activeElement: null,
      addEventListener() {},
      body: new Element("body"),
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
        const req = deferred();
        casesQueue.push(req);
        const res = await req.promise;
        if (res.reject) throw res.reject;
        return {ok: res.status >= 200 && res.status < 300, json: async () => res.body};
      }
      if (url === "/api/case") {
        const payload = JSON.parse(options.body || "{}");
        const req = Object.assign(deferred(), {order: payload.order});
        viewQueue.push(req);
        const res = await req.promise;
        if (res.reject) throw res.reject;
        return {ok: res.status >= 200 && res.status < 300, json: async () => res.body};
      }
      if (url === "/api/case-check") {
        const payload = JSON.parse(options.body || "{}");
        const req = Object.assign(deferred(), {order: payload.order, files: payload.files});
        checkQueue.push(req);
        const res = await req.promise;
        if (res.reject) throw res.reject;
        return {ok: res.status >= 200 && res.status < 300, json: async () => res.body};
      }
      const buyerCase = url.match(/^\/api\/orders\/(0x[0-9a-f]+)\/case$/);
      if (buyerCase) {
        const req = Object.assign(deferred(), {order: buyerCase[1]});
        viewQueue.push(req);
        const res = await req.promise;
        if (res.reject) throw res.reject;
        return {ok: res.status >= 200 && res.status < 300, json: async () => res.body};
      }
      const buyerCheck = url.match(/^\/api\/orders\/(0x[0-9a-f]+)\/case\/check$/);
      if (buyerCheck) {
        const payload = JSON.parse(options.body || "{}");
        const req = Object.assign(deferred(), {order: buyerCheck[1], files: payload.files});
        checkQueue.push(req);
        const res = await req.promise;
        if (res.reject) throw res.reject;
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
    this.__test = {
      SELLER_SIDE,
      loadCases,
      showCase,
      checker,
      setShownCase: v => { shownCase = v; },
      getShownCase: () => shownCase,
    };
  `, Object.assign(sandbox, {__toasts: toasts}));

  return {
    byId,
    api: sandbox.__test,
    casesQueue,
    viewQueue,
    checkQueue,
    toasts,
    openCases,
  };
}

function makeConnectedBox(parent, id) {
  const box = new Element("div");
  box.id = id;
  parent.append(box);
  return box;
}

function buttonTexts(root) {
  return root.querySelectorAll("button").map(b => b.allText);
}

function countOccurrences(haystack, needle) {
  return haystack.split(needle).length - 1;
}

async function run() {
  // Case A (seller): stale-control clearing on A -> B switch, late A success ignored, late A error ignored.
  {
    const h = createHarness({sellerSide: true});
    const place = makeConnectedBox(h.byId.cases, "case-place");

    h.api.setShownCase(ORDER_A);
    const pA1 = h.api.showCase({order: ORDER_A}, place);
    await flushMicrotasks();
    assert.equal(h.viewQueue.length, 1);
    h.viewQueue[0].resolve({
      status: 200,
      body: makeCaseView(ORDER_A, {side: "seller", action: "appeal", characters: 111}),
    });
    await pA1;
    assert.equal(place.dataset.order, ORDER_A);
    assert.ok(buttonTexts(place).includes("申诉"));
    assert.match(place.allText, /111 字符/);

    // Switch to ORDER_B while ORDER_A is triggered again (slow) and ORDER_B loads.
    h.api.setShownCase(ORDER_A);
    const pASlow = h.api.showCase({order: ORDER_A}, place);
    await flushMicrotasks();
    const slowA = h.viewQueue[1];

    h.api.setShownCase(ORDER_B);
    const pB = h.api.showCase({order: ORDER_B}, place);
    // Immediately (before B resolves): A's stale button must already be gone and loading note visible.
    assert.equal(place.dataset.order, ORDER_B);
    assert.equal(buttonTexts(place).includes("申诉"), false, "stale A button must be cleared immediately");
    assert.match(place.allText, /正在加载争议详情/);

    await flushMicrotasks();
    const reqB = h.viewQueue[2];
    reqB.resolve({
      status: 200,
      body: makeCaseView(ORDER_B, {side: "seller", action: "appeal-withdrawal", characters: 222}),
    });
    await pB;
    assert.equal(place.dataset.order, ORDER_B);
    assert.ok(buttonTexts(place).includes("撤回申诉"));
    assert.match(place.allText, /222 字符/);

    // Late ORDER_A success must be ignored completely.
    slowA.resolve({
      status: 200,
      body: makeCaseView(ORDER_A, {side: "seller", action: "appeal", characters: 999}),
    });
    await pASlow;
    assert.equal(place.dataset.order, ORDER_B);
    assert.ok(buttonTexts(place).includes("撤回申诉"));
    assert.equal(buttonTexts(place).includes("申诉"), false);
    assert.doesNotMatch(place.allText, /999 字符/);
    assert.match(place.allText, /222 字符/);

    // Late ORDER_A rejection must also be ignored silently.
    h.api.setShownCase(ORDER_A);
    const pAFail = h.api.showCase({order: ORDER_A}, place);
    await flushMicrotasks();
    const failA = h.viewQueue[3];
    h.api.setShownCase(ORDER_B);
    const pB2 = h.api.showCase({order: ORDER_B}, place);
    await flushMicrotasks();
    h.viewQueue[4].resolve({
      status: 200,
      body: makeCaseView(ORDER_B, {side: "seller", action: "appeal-withdrawal", characters: 333}),
    });
    await pB2;
    assert.match(place.allText, /333 字符/);

    let rejected = false;
    failA.resolve({status: 503, body: {error: "down", message: "stale A error"}});
    await pAFail.catch(() => { rejected = true; });
    assert.equal(rejected, false, "stale A rejection must be swallowed");
    assert.equal(h.toasts.length, 0);
    assert.equal(place.dataset.order, ORDER_B);
    assert.match(place.allText, /333 字符/);
  }

  // Case B (seller): overlapping loadCases() where stale list resolves after newer list.
  {
    const h = createHarness({sellerSide: true});
    const p1 = h.api.loadCases();
    await flushMicrotasks();
    const oldList = h.casesQueue[0];

    const p2 = h.api.loadCases();
    await flushMicrotasks();
    const newList = h.casesQueue[1];

    newList.resolve({
      status: 200,
      body: makeCasesPayload([{order: ORDER_B, amount: "2000000", status: "appealed", entries: [{entry: "appeal"}]}]),
    });
    await p2;
    assert.match(h.byId.cases.allText, /2\s*模拟 USDC|2/);
    assert.match(h.byId.cases.allText, /0xbbbb/);
    assert.doesNotMatch(h.byId.cases.allText, /0xaaaa/);

    oldList.resolve({
      status: 200,
      body: makeCasesPayload([{order: ORDER_A, amount: "1000000", status: "no appeal", entries: []}]),
    });
    await p1;
    assert.match(h.byId.cases.allText, /0xbbbb/);
    assert.doesNotMatch(h.byId.cases.allText, /0xaaaa/);
  }

  // Case C1 (seller): late 503 from older loadCases() cannot overlay healthy list.
  {
    const h = createHarness({sellerSide: true});
    const pOld = h.api.loadCases();
    await flushMicrotasks();
    const pNew = h.api.loadCases();
    await flushMicrotasks();

    h.casesQueue[1].resolve({
      status: 200,
      body: makeCasesPayload([{order: ORDER_B, amount: "2000000", status: "no appeal"}]),
    });
    await pNew;
    assert.equal(h.byId.cases.querySelector(".failed"), null);
    assert.match(h.byId.cases.allText, /0xbbbb/);

    h.casesQueue[0].resolve({status: 503, body: {error: "offline", message: "stale 503"}});
    await pOld;
    assert.equal(h.byId.cases.querySelector(".failed"), null);
    assert.match(h.byId.cases.allText, /0xbbbb/);
  }

  // Case C2 (seller): late success from older loadCases() cannot clear newer 503 banner.
  {
    const h = createHarness({sellerSide: true});
    const pOld = h.api.loadCases();
    await flushMicrotasks();
    const pNew = h.api.loadCases();
    await flushMicrotasks();

    h.casesQueue[1].resolve({status: 503, body: {error: "offline", message: "newer 503"}});
    await pNew;
    const banner = h.byId.cases.querySelector(".failed");
    assert.ok(banner);
    assert.match(banner.allText, /newer 503/);

    h.casesQueue[0].resolve({
      status: 200,
      body: makeCasesPayload([{order: ORDER_A, amount: "1000000", status: "no appeal"}]),
    });
    await pOld;
    const bannerAfter = h.byId.cases.querySelector(".failed");
    assert.ok(bannerAfter);
    assert.match(bannerAfter.allText, /newer 503/);
    assert.doesNotMatch(h.byId.cases.allText, /0xaaaa/);
  }

  // Case D1: checker() overlapping checks render ONLY latest, single heading, stale error ignored.
  {
    const h = createHarness({sellerSide: true});
    const root = makeConnectedBox(h.byId.cases, "checker-box");
    h.api.checker(root, ORDER_A);
    const input = root.querySelector("input");
    assert.ok(input);

    const file1Text = deferred();
    const file2Text = deferred();

    input.value = "old.json";
    input.files = [{text: () => file1Text.promise}];
    const ev1 = input.handlers.change();
    await flushMicrotasks();

    input.value = "new.json";
    input.files = [{text: () => file2Text.promise}];
    const ev2 = input.handlers.change();
    await flushMicrotasks();

    file2Text.resolve(JSON.stringify([{kind: "receipt", tag: "new"}]));
    await flushMicrotasks();
    assert.equal(h.checkQueue.length, 1);
    const check2 = h.checkQueue[0];

    file1Text.resolve(JSON.stringify([{kind: "receipt", tag: "old"}]));
    await flushMicrotasks();
    // Stale file1 must not even send a check API call after seq advanced.
    assert.equal(h.checkQueue.length, 1);

    check2.resolve({
      status: 200,
      body: {
        files: [{file: "receipt", fits: true, why: null, text: "LATEST-CHECK"}],
        findings: [{kind: "fact", code: "as_delivered", basis: "chain"}],
      },
    });
    await Promise.all([ev1, ev2]);
    assert.equal(countOccurrences(root.allText, "这些文件能证明"), 1);
    assert.match(root.allText, /LATEST-CHECK/);
    assert.equal(input.value, "");

    // Second overlap: both reach caseApi.check(), old one rejects after new one renders.
    input.value = "slow-err.json";
    input.files = [{text: async () => JSON.stringify([{kind: "receipt", tag: "err"}])}];
    const ev3 = input.handlers.change();
    await flushMicrotasks();
    const checkSlowErr = h.checkQueue[1];

    input.value = "fast-ok.json";
    input.files = [{text: async () => JSON.stringify([{kind: "receipt", tag: "ok"}])}];
    const ev4 = input.handlers.change();
    await flushMicrotasks();
    const checkFastOk = h.checkQueue[2];

    checkFastOk.resolve({
      status: 200,
      body: {
        files: [{file: "confirmation", fits: true, why: null, text: "FRESH-OK"}],
        findings: [{kind: "fact", code: "received", basis: "signature", characters: 42}],
      },
    });
    await ev4;
    assert.equal(countOccurrences(root.allText, "这些文件能证明"), 1);
    assert.match(root.allText, /FRESH-OK/);

    checkSlowErr.resolve({status: 503, body: {error: "down", message: "stale check error"}});
    await ev3;
    assert.equal(h.toasts.length, 0, "stale check error must not toast");
    assert.equal(countOccurrences(root.allText, "这些文件能证明"), 1);
    assert.match(root.allText, /FRESH-OK/);

    // Third overlap: stale check succeeds AFTER newer check finished -> must not duplicate heading.
    input.value = "slow-ok.json";
    input.files = [{text: async () => JSON.stringify([{kind: "receipt", tag: "slow"}])}];
    const ev5 = input.handlers.change();
    await flushMicrotasks();
    const checkSlowOk = h.checkQueue[3];

    input.value = "fast-final.json";
    input.files = [{text: async () => JSON.stringify([{kind: "receipt", tag: "final"}])}];
    const ev6 = input.handlers.change();
    await flushMicrotasks();
    const checkFastFinal = h.checkQueue[4];

    checkFastFinal.resolve({
      status: 200,
      body: {
        files: [{file: "receipt", fits: true, why: null, text: "FINAL-WINNER"}],
        findings: [{kind: "fact", code: "as_delivered", basis: "chain"}],
      },
    });
    await ev6;
    checkSlowOk.resolve({
      status: 200,
      body: {
        files: [{file: "receipt", fits: true, why: null, text: "STALE-LOSER"}],
        findings: [{kind: "fact", code: "as_delivered", basis: "chain"}],
      },
    });
    await ev5;
    assert.equal(countOccurrences(root.allText, "这些文件能证明"), 1);
    assert.match(root.allText, /FINAL-WINNER/);
    assert.doesNotMatch(root.allText, /STALE-LOSER/);
  }

  // Case D2 (buyer): close while showCase in flight -> card stays closed/empty.
  {
    const h = createHarness({sellerSide: false});
    const box = makeConnectedBox(h.byId.orders, "buyer-box-d2");

    const pOpen = h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    assert.equal(h.openCases.has(ORDER_A), true);

    // User closes card before response returns.
    h.openCases.delete(ORDER_A);
    box.className = "";
    box.replaceChildren();

    h.viewQueue[0].resolve({
      status: 200,
      body: makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 77}),
    });
    await pOpen;
    assert.equal(h.openCases.has(ORDER_A), false);
    assert.equal(box.children.length, 0);
    assert.equal(box.className, "");
  }

  // Buyer close-then-reopen on SAME card: seq 1 -> close -> seq 2 -> late seq 1 ignored (success & error).
  {
    const h = createHarness({sellerSide: false});
    const box = makeConnectedBox(h.byId.orders, "buyer-box-reopen");

    const p1 = h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    const req1 = h.viewQueue[0];

    // Close
    h.openCases.delete(ORDER_A);
    box.className = "";
    box.replaceChildren();

    // Reopen same order on same box
    const p2 = h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    const req2 = h.viewQueue[1];

    req2.resolve({
      status: 200,
      body: makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 555}),
    });
    await p2;
    assert.match(box.allText, /555 字符/);

    // Late seq 1 success must be discarded
    req1.resolve({
      status: 200,
      body: makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 111}),
    });
    await p1;
    assert.match(box.allText, /555 字符/);
    assert.doesNotMatch(box.allText, /111 字符/);

    // Same test for late seq 1 error after reopen
    const p3 = h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    const req3 = h.viewQueue[2];
    h.openCases.delete(ORDER_A);
    box.className = "";
    box.replaceChildren();
    const p4 = h.api.showCase({order: ORDER_A}, box);
    await flushMicrotasks();
    const req4 = h.viewQueue[3];
    req4.resolve({
      status: 200,
      body: makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 666}),
    });
    await p4;
    let errThrown = false;
    req3.resolve({status: 503, body: {error: "down", message: "stale close-reopen error"}});
    await p3.catch(() => { errThrown = true; });
    assert.equal(errThrown, false);
    assert.match(box.allText, /666 字符/);
  }

  // Two independent buyer cards (boxA, boxB) loading concurrently -> both render with zero interference.
  {
    const h = createHarness({sellerSide: false});
    const boxA = makeConnectedBox(h.byId.orders, "buyer-box-a");
    const boxB = makeConnectedBox(h.byId.orders, "buyer-box-b");

    const pA = h.api.showCase({order: ORDER_A}, boxA);
    const pB = h.api.showCase({order: ORDER_B}, boxB);
    await flushMicrotasks();
    assert.equal(h.viewQueue.length, 2);

    // Resolve B first, then A.
    h.viewQueue[1].resolve({
      status: 200,
      body: makeCaseView(ORDER_B, {side: "buyer", action: "answer", characters: 202}),
    });
    await pB;
    h.viewQueue[0].resolve({
      status: 200,
      body: makeCaseView(ORDER_A, {side: "buyer", action: "rejection-withdrawal", characters: 101}),
    });
    await pA;

    assert.equal(boxA.dataset.order, ORDER_A);
    assert.equal(boxB.dataset.order, ORDER_B);
    assert.match(boxA.allText, /101 字符/);
    assert.match(boxB.allText, /202 字符/);
    assert.ok(buttonTexts(boxA).includes("更正：我拒收错了"));
    assert.ok(buttonTexts(boxB).includes("登记我的说明"));
  }

  console.log("ok: case.js VM cases passed (A, B, C1, C2, D1, D2, buyer close-reopen, independent cards)");
}

run().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
