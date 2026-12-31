// Browserless Node VM regression tests for refresh() poll-order race and duplicate timer leak (AG81 / AG83).
// Uses Node built-ins only (zero Playwright / Chromium dependency).
// Usage: node tests/income_poll_order_vm.cjs <web_dir>
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[2] || path.resolve(__dirname, "..", "src", "peercompute", "web");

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
      href: "",
      download: "",
      rel: "",
      type: "",
      checked: false,
      value: "",
      placeholder: "",
      hidden: false,
      style: {},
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
  get isConnected() { return true; }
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
    this.children = [];
    this.textContent = "";
    this.append(...nodes);
  }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
    this.parent = null;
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
  click() {
    if (this.onClick) this.onClick(this);
    if (this.handlers.click) return this.handlers.click();
  }
}

function makeIncome(block, overrides = {}) {
  return {
    block,
    as_of: 1767225600 + block,
    earned: {orders: 1, rejected: 0, refunded: 0, net: String(block * 1000), last_day: String(block * 100), fee: "10", kept: "0"},
    waiting: {orders: 0, net: "0", claim_from: null},
    working: {orders: 0, at_most: "0"},
    ...overrides,
  };
}

function makeState({block = 100, version = 1, paused = false, hours = ["22:00-08:00"], price = "250000"} = {}) {
  return {
    status: {
      seller: "0x0000000000000000000000000000000000000042",
      balance: "50000000",
      paused,
      quotes: {open: !paused, reason: paused ? "paused" : "open"},
      recovery: {checked: true, waiting: {}},
      capacity: {inference: {used: 0, limit: 4, reserved: 0, free: 4}, open_orders: {used: 0, limit: 10}},
      fleet: null,
      idle: {open: !paused, reasons: paused ? ["paused by the owner, or the chain cannot be reached"] : []},
      price: {price, source: "own", status: "ok"},
      speed: {simulated: true, answers: 0, published: false},
      queue: null,
      announced: null,
      metered: null,
      staged: null,
    },
    owner: {
      version,
      market: true,
      price,
      pricing: null,
      idle: {
        enabled: true,
        allowed: true,
        min_idle_seconds: 60,
        settle_seconds: 10,
        min_vram_gb: 8,
        max_power_w: 150,
        max_temperature_c: 75,
        hours,
      },
      limits: {max_loss: null, now: {fixed: {seller: price, fits: true, smallest_fits: true}}},
      listings: [{name: "chat", state: "active", revision: 1, up_to_date: true, expires_at: 1767312000}],
      orders: [],
      income: makeIncome(block),
    },
  };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

async function flushMicrotasks(turns = 12) {
  for (let i = 0; i < turns; i++) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

function createHarness() {
  const byId = {};
  for (const id of ["live", "income", "price", "idle", "cap", "cap-now", "listings", "cases", "who", "toast"]) {
    const e = new Element("div");
    e.id = id;
    byId[id] = e;
  }

  let nextTimerId = 1;
  const pollTimers = new Map();
  const otherTimers = new Map();
  const stateQueue = [];
  const downloads = [];
  const toasts = [];
  let lastBlob = null;

  const sandbox = {
    Node: Element,
    document: {
      createElement: tag => {
        const e = new Element(tag);
        if (tag === "a") {
          e.onClick = node => downloads.push({download: node.download, blob: lastBlob});
        }
        return e;
      },
      getElementById: id => {
        if (byId[id]) return byId[id];
        for (const root of Object.values(byId)) {
          const found = root.querySelector("#" + id);
          if (found) return found;
        }
        return null;
      },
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
    URL: {
      createObjectURL: blob => { lastBlob = blob; return "blob:test-" + downloads.length; },
      revokeObjectURL() {},
    },
    setTimeout: (fn, delay) => {
      const id = nextTimerId++;
      if (String(fn).includes("refresh()")) {
        pollTimers.set(id, {id, fn, delay});
      } else {
        otherTimers.set(id, {id, fn, delay});
      }
      return id;
    },
    clearTimeout: id => {
      pollTimers.delete(id);
      otherTimers.delete(id);
    },
    setInterval: () => 1,
    console,
    fetch: async url => {
      if (url === "/api/cases") {
        return {ok: true, json: async () => ({running: [], orders: [], total: 0})};
      }
      if (url === "/api/state") {
        const req = deferred();
        stateQueue.push(req);
        const result = await req.promise;
        if (result.reject) throw result.reject;
        return {
          ok: result.status >= 200 && result.status < 300,
          json: async () => result.body,
        };
      }
      throw new Error("unexpected fetch: " + url);
    },
  };
  sandbox.window = sandbox;

  for (const name of ["ui.js", "case.js", "console.js"]) {
    vm.runInNewContext(fs.readFileSync(path.join(webDir, name), "utf8"), sandbox, {filename: name, timeout: 3000});
  }

  // Record every toast() call while keeping its DOM behavior.
  vm.runInNewContext(`
    const __origToast = toast;
    toast = function(text, bad) {
      globalThis.__toasts.push({text, bad: Boolean(bad)});
      return __origToast(text, bad);
    };
    this.__test = {
      refresh,
      downloadIncomeSummary,
      getState: () => ({version, shown, incomeStale, incomeSummary, incomeHasSnapshot, refreshSeq, pendingForms, timer}),
    };
  `, Object.assign(sandbox, {__toasts: toasts}));

  const api = sandbox.__test;

  function findIdleHoursInput() {
    const inputs = byId.idle.querySelectorAll("input");
    return inputs.find(i => i.placeholder === "22:00-08:00") || null;
  }

  function findPriceInput() {
    return byId.price.querySelector("input");
  }

  function resolveReq(req, state) {
    req.resolve({status: 200, body: state});
  }

  function fail503(req) {
    req.resolve({status: 503, body: {error: "provider_down", message: "offline"}});
  }

  async function exportJson() {
    const before = downloads.length;
    api.downloadIncomeSummary();
    if (downloads.length === before) return null;
    const text = await downloads[downloads.length - 1].blob.text();
    return {filename: downloads[downloads.length - 1].download, parsed: JSON.parse(text)};
  }

  return {
    byId,
    api,
    stateQueue,
    pollTimers,
    downloads,
    toasts,
    findIdleHoursInput,
    findPriceInput,
    resolveReq,
    fail503,
    exportJson,
  };
}

async function run() {
  // Case 0: Legitimate in-order chain rewind (105 -> 98) updates DOM + export JSON cleanly.
  {
    const h = createHarness();
    await flushMicrotasks();
    assert.equal(h.stateQueue.length, 1);
    h.resolveReq(h.stateQueue[0], makeState({block: 105, version: 1}));
    await flushMicrotasks();
    assert.match(h.byId.income.allText, /#105/);
    const first = await h.exportJson();
    assert.equal(first.parsed.snapshot.block, 105);
    assert.equal(h.pollTimers.size, 1);

    h.api.refresh();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[1], makeState({block: 98, version: 1}));
    await flushMicrotasks();
    assert.match(h.byId.income.allText, /#98/);
    assert.doesNotMatch(h.byId.income.allText, /#105/);
    const rewound = await h.exportJson();
    assert.equal(rewound.parsed.snapshot.block, 98);
    assert.equal(h.pollTimers.size, 1);
  }

  // Case 1: Out-of-order old success (100) after newer success (105) ignored.
  {
    const h = createHarness();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[0], makeState({block: 90, version: 1}));
    await flushMicrotasks();

    h.api.refresh(); // req1 (old, block 100)
    await flushMicrotasks();
    const oldReq = h.stateQueue[1];

    h.api.refresh(); // req2 (new, block 105, version 2)
    await flushMicrotasks();
    const newReq = h.stateQueue[2];

    h.resolveReq(newReq, makeState({block: 105, version: 2}));
    await flushMicrotasks();
    assert.match(h.byId.income.allText, /#105/);
    assert.equal(h.api.getState().shown, 2);
    assert.equal(h.pollTimers.size, 1);

    h.resolveReq(oldReq, makeState({block: 100, version: 1}));
    await flushMicrotasks();
    assert.match(h.byId.income.allText, /#105/);
    assert.equal(h.api.getState().shown, 2);
    assert.equal(h.api.getState().version, 1);
    const exp = await h.exportJson();
    assert.equal(exp.parsed.snapshot.block, 105);
    assert.equal(h.pollTimers.size, 1);
  }

  // Case 2: Out-of-order old 503 after newer success (105) ignored.
  {
    const h = createHarness();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[0], makeState({block: 90, version: 1}));
    await flushMicrotasks();

    h.api.refresh(); // old -> 503
    await flushMicrotasks();
    const oldReq = h.stateQueue[1];

    h.api.refresh(); // new -> block 105
    await flushMicrotasks();
    const newReq = h.stateQueue[2];

    h.resolveReq(newReq, makeState({block: 105, version: 1}));
    await flushMicrotasks();
    assert.equal(h.byId.income.querySelector("#income-stale-banner"), null);
    assert.equal(h.byId.income.querySelector("#export-income").disabled, false);
    assert.equal(h.pollTimers.size, 1);

    h.fail503(oldReq);
    await flushMicrotasks();
    assert.equal(h.byId.income.querySelector("#income-stale-banner"), null);
    assert.equal(h.byId.income.querySelector("#export-income").disabled, false);
    assert.equal(h.api.getState().incomeStale, false);
    const exp = await h.exportJson();
    assert.equal(exp.parsed.snapshot.block, 105);
    assert.equal(h.pollTimers.size, 1);
  }

  // Case 3: Out-of-order old success (100) after newer 503 ignored.
  {
    const h = createHarness();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[0], makeState({block: 95, version: 1}));
    await flushMicrotasks();

    h.api.refresh(); // old -> block 100
    await flushMicrotasks();
    const oldReq = h.stateQueue[1];

    h.api.refresh(); // new -> 503
    await flushMicrotasks();
    const newReq = h.stateQueue[2];

    h.fail503(newReq);
    await flushMicrotasks();
    assert.ok(h.byId.income.querySelector("#income-stale-banner"));
    assert.equal(h.byId.income.querySelector("#export-income").disabled, true);
    assert.equal(h.api.getState().incomeStale, true);
    assert.equal(await h.exportJson(), null);
    assert.equal(h.pollTimers.size, 1);

    h.resolveReq(oldReq, makeState({block: 100, version: 1}));
    await flushMicrotasks();
    assert.ok(h.byId.income.querySelector("#income-stale-banner"));
    assert.equal(h.byId.income.querySelector("#export-income").disabled, true);
    assert.equal(h.api.getState().incomeStale, true);
    assert.equal(await h.exportJson(), null);
    assert.equal(h.pollTimers.size, 1);
  }

  // Case 4a (AG83): refresh(true) superseded by concurrent refresh() preserves pendingForms intent.
  {
    const h = createHarness();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[0], makeState({block: 100, version: 1, price: "250000"}));
    await flushMicrotasks();
    assert.equal(h.api.getState().version, 1);
    assert.equal(h.api.getState().shown, 1);
    assert.equal(h.findPriceInput().value, "0.25");
    h.toasts.length = 0;

    h.api.refresh(true); // after saving v2
    await flushMicrotasks();
    const saveRefresh = h.stateQueue[1];
    assert.equal(h.api.getState().pendingForms, true);

    h.api.refresh(); // concurrent background poll supersedes saveRefresh
    await flushMicrotasks();
    const newerPoll = h.stateQueue[2];
    assert.equal(h.api.getState().pendingForms, true);

    h.resolveReq(newerPoll, makeState({block: 101, version: 2, price: "500000"}));
    await flushMicrotasks();
    assert.equal(h.api.getState().version, 2);
    assert.equal(h.api.getState().shown, 2);
    assert.equal(h.api.getState().pendingForms, false);
    assert.equal(h.findPriceInput().value, "0.5");
    assert.equal(h.toasts.some(t => t.text.includes("设置在别处改过")), false);
    assert.equal(h.pollTimers.size, 1);

    // Stalled saveRefresh resolving late does nothing.
    h.resolveReq(saveRefresh, makeState({block: 99, version: 1, price: "250000"}));
    await flushMicrotasks();
    assert.equal(h.api.getState().version, 2);
    assert.equal(h.api.getState().shown, 2);
    assert.equal(h.findPriceInput().value, "0.5");
    assert.equal(h.toasts.some(t => t.text.includes("设置在别处改过")), false);
    assert.equal(h.pollTimers.size, 1);
  }

  // Case 4b (AG83): refresh(true) failing as latest clears pendingForms so offline draft survives recovery.
  {
    const h = createHarness();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[0], makeState({block: 100, version: 1, hours: ["22:00-08:00"]}));
    await flushMicrotasks();
    h.findIdleHoursInput().value = "01:00-05:00";
    h.toasts.length = 0;

    h.api.refresh(true);
    await flushMicrotasks();
    h.fail503(h.stateQueue[1]);
    await flushMicrotasks();
    assert.equal(h.api.getState().pendingForms, false);
    assert.equal(h.findIdleHoursInput().value, "01:00-05:00");
    assert.equal(h.pollTimers.size, 1);

    // Later recovery sees version 2: must NOT wipe draft, MUST toast.
    h.api.refresh();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[2], makeState({block: 102, version: 2, hours: ["09:00-17:00"]}));
    await flushMicrotasks();
    assert.equal(h.findIdleHoursInput().value, "01:00-05:00");
    assert.equal(h.api.getState().shown, 2);
    assert.equal(h.api.getState().version, 1);
    assert.equal(h.toasts.some(t => t.text.includes("设置在别处改过")), true);
    assert.equal(h.pollTimers.size, 1);
  }

  // Case 5 (AG83): manual pause overlapping stalled earlier refresh preserves paused state and unsaved draft.
  {
    const h = createHarness();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[0], makeState({block: 100, version: 1, paused: false, hours: ["22:00-08:00"]}));
    await flushMicrotasks();
    h.findIdleHoursInput().value = "02:00-06:00";

    h.api.refresh(); // stalled earlier poll (paused: false)
    await flushMicrotasks();
    const stalledReq = h.stateQueue[1];

    h.api.refresh(); // post-pause refresh (paused: true)
    await flushMicrotasks();
    const pauseReq = h.stateQueue[2];

    h.resolveReq(pauseReq, makeState({block: 101, version: 1, paused: true, hours: ["22:00-08:00"]}));
    await flushMicrotasks();
    assert.match(h.byId.live.allText, /已暂停/);
    assert.equal(h.findIdleHoursInput().value, "02:00-06:00");
    assert.equal(h.pollTimers.size, 1);

    h.resolveReq(stalledReq, makeState({block: 100, version: 1, paused: false, hours: ["22:00-08:00"]}));
    await flushMicrotasks();
    assert.match(h.byId.live.allText, /已暂停/);
    assert.doesNotMatch(h.byId.live.allText, /正在接单/);
    assert.equal(h.findIdleHoursInput().value, "02:00-06:00");
    assert.equal(h.pollTimers.size, 1);
  }

  // Case 6 (AG83): late v1 response after v2 does NOT bounce shown or trigger spurious toast.
  {
    const h = createHarness();
    await flushMicrotasks();
    h.resolveReq(h.stateQueue[0], makeState({block: 100, version: 1}));
    await flushMicrotasks();
    h.toasts.length = 0;

    h.api.refresh(); // stalled v1
    await flushMicrotasks();
    const lateV1 = h.stateQueue[1];

    h.api.refresh(); // v2 arrives first
    await flushMicrotasks();
    const fastV2 = h.stateQueue[2];

    h.resolveReq(fastV2, makeState({block: 102, version: 2}));
    await flushMicrotasks();
    assert.equal(h.api.getState().shown, 2);
    const toastCountAfterV2 = h.toasts.filter(t => t.text.includes("设置在别处改过")).length;
    assert.equal(toastCountAfterV2, 1);

    h.resolveReq(lateV1, makeState({block: 100, version: 1}));
    await flushMicrotasks();
    assert.equal(h.api.getState().shown, 2);
    assert.equal(h.toasts.filter(t => t.text.includes("设置在别处改过")).length, 1);
    assert.equal(h.pollTimers.size, 1);
  }

  console.log("ok: 7 cases (0, 1, 2, 3, 4a, 4b, 5, 6)");
}

run().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
