// Run: node tests/test_income_export.cjs src/peercompute/web
// Node built-ins only. Exhaustive unit test for readIncomeSummary, stale invalidation, and privacy allowlisting.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[2];

class Element {
  constructor(tag) {
    Object.assign(this, {
      tag, className: "", id: "", textContent: "", dataset: {}, children: [], handlers: {},
      parent: null, disabled: false, href: "", download: "", rel: "", type: "", checked: false,
      value: "", hidden: false, style: {},
    });
  }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get isConnected() { return true; }
  append(...nodes) { for (const n of nodes) if (n && typeof n === "object") { n.parent = this; this.children.push(n); } }
  prepend(...nodes) { for (const n of nodes) if (n && typeof n === "object") { n.parent = this; this.children.unshift(n); } }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); }
  setAttribute(k, v) { this[k] = v; }
  getAttribute(k) { return this[k]; }
  addEventListener(k, fn) { this.handlers[k] = fn; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  contains() { return false; }
  focus() {}
  click() { if (this.onClick) this.onClick(this); }
}

const byId = {};
const ids = ["live", "income", "price", "idle", "cap", "cap-now", "listings", "cases", "who", "toast"];
for (const id of ids) { const e = new Element("div"); e.id = id; byId[id] = e; }

const createdDownloads = [];
const revokedUrls = [];
const fetchCalls = [];
const createdElLog = [];

const sandbox = {
  document: {
    createElement: tag => {
      const e = new Element(tag);
      if (tag === "a") {
        e.onClick = node => createdDownloads.push({href: node.href, download: node.download, rel: node.rel});
      }
      createdElLog.push(e);
      return e;
    },
    getElementById: id => {
      if (byId[id]) return byId[id];
      for (const node of [...createdElLog].reverse()) if (node.id === id) return node;
      return null;
    },
    querySelector: () => new Element("main"),
    querySelectorAll: () => [],
    activeElement: null,
    addEventListener() {},
    body: new Element("body"),
  },
  location: {hash: "#key=local", pathname: "/"},
  sessionStorage: {setItem() {}, getItem: () => "local"},
  history: {replaceState() {}},
  addEventListener() {},
  URLSearchParams,
  Blob,
  URL: {
    createObjectURL: blob => {
      const id = "blob:test-" + createdDownloads.length + "-" + revokedUrls.length;
      sandbox._lastBlob = blob;
      return id;
    },
    revokeObjectURL: url => revokedUrls.push(url),
  },
  setTimeout: fn => { fn(); return 1; },
  clearTimeout() {},
  setInterval: () => 1,
  console,
  fetch: async (url, opts) => {
    fetchCalls.push({url, opts});
    return new Promise(() => {}); // prevent background refresh loop in unit tests
  },
};
sandbox.window = sandbox;

for (const name of ["ui.js", "case.js", "console.js"]) {
  vm.runInNewContext(fs.readFileSync(path.join(webDir, name), "utf8"), sandbox, {filename: name, timeout: 3000});
}
vm.runInNewContext(
  "this.__test = {readIncomeSummary, markIncomeStale, downloadIncomeSummary, showIncome, getState: () => ({incomeSummary, incomeStale})};",
  sandbox,
);
const api = sandbox.__test;

function validRaw() {
  return {
    block: 42,
    as_of: 1767225600,
    wallet: "0xdeadbeef00000000000000000000000000000042",
    order_id: "SECRET_ORDER",
    prompt: "SECRET_PROMPT",
    url: "https://private.invalid/x",
    token: "SECRET_TOKEN",
    earned: {
      orders: 5,
      rejected: 1,
      refunded: 0,
      net: "9007199254740993",
      last_day: "9007199254740995",
      fee: "90981810653949",
      kept: "12345678901234567891",
      extra: "SECRET_EARNED",
    },
    waiting: {
      orders: 2,
      net: "0",
      claim_from: null,
      extra: "SECRET_WAITING",
    },
    working: {
      orders: 1,
      at_most: "18446744073709551615",
      extra: "SECRET_WORKING",
    },
  };
}

(async () => {
  // 1. Valid snapshot with > 2^53 strings, claim_from: null, and privacy sentinels stripped.
  const ok = api.readIncomeSummary(validRaw());
  assert.ok(ok, "valid raw must parse");
  assert.equal(ok.format, "peercompute.seller_income_summary");
  assert.equal(ok.format_version, 1);
  assert.equal(ok.asset.name, "模拟 USDC");
  assert.equal(ok.asset.decimals, 6);
  assert.equal(ok.earned.net_micro, "9007199254740993");
  assert.equal(ok.earned.kept_owed_micro, "12345678901234567891");
  assert.equal(ok.working.at_most_micro, "18446744073709551615");
  assert.equal(ok.waiting.claim_from_unix, null);
  assert.equal(ok.waiting.claim_from_iso, null);
  assert.equal(ok.accounting_notes.kept_owed_excluded_from_net, true);
  assert.equal(ok.accounting_notes.waiting_and_working_excluded_from_earned, true);
  const serialized = JSON.stringify(ok);
  for (const s of ["0xdeadbeef", "SECRET_ORDER", "SECRET_PROMPT", "private.invalid", "SECRET_TOKEN", "SECRET_EARNED", "SECRET_WAITING", "SECRET_WORKING"]) {
    assert.ok(!serialized.includes(s), "leaked sentinel: " + s);
  }

  // 2. Non-null claim_from converts cleanly to ISO.
  const withClaim = validRaw();
  withClaim.waiting.claim_from = 1767312000;
  const parsedClaim = api.readIncomeSummary(withClaim);
  assert.equal(parsedClaim.waiting.claim_from_iso, "2026-01-02T00:00:00.000Z");

  // 3. Reject non-objects, arrays, missing keys, prototype-inherited keys.
  assert.equal(api.readIncomeSummary(null), null);
  assert.equal(api.readIncomeSummary(undefined), null);
  assert.equal(api.readIncomeSummary([]), null);
  assert.equal(api.readIncomeSummary("text"), null);
  assert.equal(api.readIncomeSummary(123), null);

  const proto = Object.create(validRaw());
  assert.equal(api.readIncomeSummary(proto), null, "prototype-inherited keys must be rejected");
  const protoEarned = validRaw();
  protoEarned.earned = Object.create(protoEarned.earned);
  assert.equal(api.readIncomeSummary(protoEarned), null, "prototype-inherited earned keys must be rejected");

  // 4. Reject invalid block / as_of / claim_from / counts.
  const badScalars = [
    ["block", -1], ["block", 1.5], ["block", "1"], ["block", Number.MAX_SAFE_INTEGER + 1], ["block", NaN], ["block", Infinity],
    ["as_of", -1], ["as_of", 1.5], ["as_of", "1767225600"], ["as_of", 8640000000001], ["as_of", null],
  ];
  for (const [k, v] of badScalars) {
    const r = validRaw();
    r[k] = v;
    assert.equal(api.readIncomeSummary(r), null, k + "=" + String(v) + " must fail");
  }

  for (const [section, field] of [
    ["earned", "orders"], ["earned", "rejected"], ["earned", "refunded"],
    ["waiting", "orders"], ["working", "orders"],
  ]) {
    for (const bad of [-1, 1.5, "1", true, false, null, undefined, NaN, Infinity, Number.MAX_SAFE_INTEGER + 1]) {
      const r = validRaw();
      r[section][field] = bad;
      assert.equal(api.readIncomeSummary(r), null, section + "." + field + "=" + String(bad) + " must fail");
    }
  }

  for (const bad of [-1, 1.5, "1767312000", 8640000000001, true, undefined, NaN]) {
    const r = validRaw();
    r.waiting.claim_from = bad;
    assert.equal(api.readIncomeSummary(r), null, "waiting.claim_from=" + String(bad) + " must fail");
  }

  // 5. Reject malformed micro-unit strings.
  const badAmounts = ["", " ", "01", "00", "1.25", "1e6", "-1", "+1", " 1", "1 ", "1_000", 0, 100, null, undefined, true, NaN, Infinity, {}];
  for (const [section, field] of [
    ["earned", "net"], ["earned", "last_day"], ["earned", "fee"], ["earned", "kept"],
    ["waiting", "net"], ["working", "at_most"],
  ]) {
    for (const bad of badAmounts) {
      const r = validRaw();
      r[section][field] = bad;
      assert.equal(api.readIncomeSummary(r), null, section + "." + field + "=" + JSON.stringify(bad) + " must fail");
    }
    const missing = validRaw();
    delete missing[section][field];
    assert.equal(api.readIncomeSummary(missing), null, "missing " + section + "." + field + " must fail");
  }

  for (const section of ["earned", "waiting", "working"]) {
    const missing = validRaw();
    delete missing[section];
    assert.equal(api.readIncomeSummary(missing), null, "missing " + section + " must fail");
    const arr = validRaw();
    arr[section] = [];
    assert.equal(api.readIncomeSummary(arr), null, "array " + section + " must fail");
  }

  // 6. Local download works without fetch, and markIncomeStale blocks download completely.
  await new Promise(resolve => setImmediate(resolve));  // allow the console's initial read to start
  const callsBefore = fetchCalls.length;
  assert.deepEqual(fetchCalls.map(c => [c.url, c.opts.method || "GET"]), [["/api/state", "GET"]]);
  api.showIncome({quotes: {open: true}, staged: null, metered: null}, {income: validRaw(), orders: [], listings: []});
  assert.equal(api.getState().incomeStale, false);
  assert.ok(api.getState().incomeSummary);
  api.downloadIncomeSummary();
  assert.equal(createdDownloads.length, 1);
  assert.equal(revokedUrls.length, 1);
  assert.equal(createdDownloads[0].download, "peercompute-income-summary-b42-20260101T000000Z.json");
  assert.equal(createdDownloads[0].rel, "noopener");
  assert.equal(fetchCalls.length, callsBefore, "download must not invoke fetch");

  const downloadedText = await sandbox._lastBlob.text();
  assert.equal(fetchCalls.length, callsBefore, "reading the summary must also stay local");
  const downloaded = JSON.parse(downloadedText);
  assert.equal(downloaded.earned.net_micro, "9007199254740993");
  assert.ok(!downloadedText.includes("SECRET_"));

  api.markIncomeStale();
  assert.equal(api.getState().incomeStale, true);
  assert.equal(api.getState().incomeSummary, null);
  api.downloadIncomeSummary();
  assert.equal(createdDownloads.length, 1, "stale disconnect must block download");

  console.log("ok");
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
