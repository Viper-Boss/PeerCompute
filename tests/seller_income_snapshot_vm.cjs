// Browserless Node VM regression test for the seller income snapshot UI and CSS wrapping rules.
// Uses Node built-ins only (zero Playwright / Chromium dependency).
// Usage: node tests/seller_income_snapshot_vm.cjs <web_dir>
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[2];
if (!webDir) {
  throw new Error("usage: node tests/seller_income_snapshot_vm.cjs <web_dir>");
}

const SENTINELS = [
  "0xdeadbeef00000000000000000000000000000042",
  "0xfeedface00000000000000000000000000000099",
  "SENTINEL_NODE_ID_101",
  "SENTINEL_ORDER_ID_202",
  "SENTINEL_PROMPT_SECRET_303",
  "https://sentinel.example.invalid/private",
  "SENTINEL_LOCAL_PATH_MARKER",
  "SENTINEL_TOKEN_404",
  "SENTINEL_EARNED_EXTRA",
  "SENTINEL_WAITING_EXTRA",
  "SENTINEL_WORKING_EXTRA",
  "SENTINEL_BUYER_PREFIX",
];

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
      hidden: false,
      style: {},
    });
  }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get isConnected() { return true; }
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
  querySelector() { return null; }
  querySelectorAll(sel) {
    const found = [];
    const walk = node => {
      for (const child of node.children) {
        if (matchesSimpleSelector(child, sel)) found.push(child);
        walk(child);
      }
    };
    walk(this);
    return found;
  }
  closest() { return null; }
  contains() { return false; }
  focus() {}
  click() { if (this.onClick) this.onClick(this); }
}

function matchesSimpleSelector(node, sel) {
  if (!node || typeof node !== "object") return false;
  if (sel.startsWith(".")) {
    const cls = sel.slice(1);
    return String(node.className || "").split(/\s+/).includes(cls);
  }
  if (sel.startsWith("#")) return node.id === sel.slice(1);
  if (sel === "[role='status']" || sel === '[role="status"]') return node.getAttribute("role") === "status";
  return node.tag === sel;
}

function getAllText(node) {
  if (!node) return "";
  let out = node.textContent || "";
  for (const child of node.children) out += getAllText(child);
  return out;
}

function findByIdInTree(node, id) {
  if (!node) return null;
  if (node.id === id) return node;
  for (const child of node.children) {
    const hit = findByIdInTree(child, id);
    if (hit) return hit;
  }
  return null;
}

function createHarness() {
  const byId = {};
  for (const id of ["live", "income", "shield", "price", "idle", "cap", "cap-now", "listings", "cases", "who", "toast"]) {
    const e = new Element("div");
    e.id = id;
    byId[id] = e;
  }
  const coinStrip = new Element("span");
  coinStrip.className = "coin";

  const createdDownloads = [];
  const revokedUrls = [];
  const fetchCalls = [];
  let nextBlob = null;
  let fetchImpl = async () => new Promise(() => {});

  const sandbox = {
    Node: Element,
    document: {
      createElement: tag => {
        const e = new Element(tag);
        if (tag === "a") {
          e.onClick = node => createdDownloads.push({
            href: node.href,
            download: node.download,
            rel: node.rel,
            blob: nextBlob,
          });
        }
        return e;
      },
      getElementById: id => {
        if (byId[id]) {
          if (id === "income" || id === "live") return byId[id];
          return byId[id];
        }
        for (const root of Object.values(byId)) {
          const hit = findByIdInTree(root, id);
          if (hit) return hit;
        }
        return null;
      },
      querySelector: () => new Element("main"),
      querySelectorAll: sel => (sel === ".coin" ? [coinStrip] : []),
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
        nextBlob = blob;
        return "blob:test-" + createdDownloads.length + "-" + revokedUrls.length;
      },
      revokeObjectURL: url => revokedUrls.push(url),
    },
    setTimeout: (fn, ms) => { if (ms === 1000) fn(); return 1; },
    clearTimeout() {},
    setInterval: () => 1,
    console,
    fetch: async (url, opts) => {
      fetchCalls.push({url, opts});
      return fetchImpl(url, opts);
    },
  };
  sandbox.window = sandbox;

  for (const name of ["ui.js", "case.js", "console.js"]) {
    vm.runInNewContext(fs.readFileSync(path.join(webDir, name), "utf8"), sandbox, {filename: name, timeout: 3000});
  }
  vm.runInNewContext(
    "this.__test = {readIncomeSummary, markIncomeStale, downloadIncomeSummary, showIncome, refresh, " +
      "getState: () => ({incomeSummary, incomeStale, incomeHasSnapshot})};",
    sandbox,
  );

  return {
    api: sandbox.__test,
    byId,
    coinStrip,
    createdDownloads,
    revokedUrls,
    fetchCalls,
    setFetchImpl: fn => { fetchImpl = fn; },
    resetTimers: () => {
      sandbox.setTimeout = (fn, ms) => { if (ms === 1000) fn(); return 1; };
    },
  };
}

function makeIncome(overrides = {}) {
  return {
    block: 1024,
    as_of: 1767225600,
    wallet: SENTINELS[0],
    node_id: SENTINELS[2],
    order_id: SENTINELS[3],
    prompt: SENTINELS[4],
    url: SENTINELS[5],
    local_path: SENTINELS[6],
    token: SENTINELS[7],
    earned: {
      orders: 12,
      rejected: 1,
      refunded: 2,
      net: "9007199254740993123456",
      last_day: "9007199254740995654321",
      fee: "90981810653949987654",
      kept: "0",
      extra_secret: SENTINELS[8],
    },
    waiting: {
      orders: 3,
      net: "9007199254740999000001",
      claim_from: 1767312000,
      extra_secret: SENTINELS[9],
    },
    working: {
      orders: 2,
      at_most: "18446744073709551615000000",
      extra_secret: SENTINELS[10],
    },
    ...overrides,
  };
}

function makeEmptyIncome(block = 2050, asOf = 1767240000) {
  return {
    block,
    as_of: asOf,
    wallet: SENTINELS[0],
    order_id: SENTINELS[3],
    prompt: SENTINELS[4],
    earned: {orders: 0, rejected: 0, refunded: 0, net: "0", last_day: "0", fee: "0", kept: "0"},
    waiting: {orders: 0, net: "0", claim_from: null},
    working: {orders: 0, at_most: "0"},
  };
}

function makeState({income = makeIncome(), orders = null} = {}) {
  return {
    status: {
      seller: SENTINELS[0],
      balance: "50000000",
      paused: false,
      quotes: {open: true, reason: "open"},
      recovery: {checked: true, waiting: {}},
      capacity: {inference: {used: 1, limit: 4, reserved: 1, free: 2}, open_orders: {used: 2, limit: 10}},
      fleet: null,
      idle: null,
      price: {price: "250000", source: "own", status: "ok"},
      speed: {simulated: true, answers: 0, published: false},
      queue: null,
      announced: null,
      metered: null,
      staged: null,
    },
    owner: {
      version: 1,
      market: true,
      price: "250000",
      pricing: null,
      idle: null,
      limits: {max_loss: null, now: {fixed: {seller: "250000", fits: true, smallest_fits: true}}},
      listings: [{name: "chat", state: "active", revision: 1, up_to_date: true, expires_at: 1767312000}],
      orders: orders ?? [{
        order: SENTINELS[1],
        state: "running",
        buyer: SENTINELS[11],
        amount: "250000",
        fee: "2500",
        net: "247500",
        until: 1767229200,
        prompt: SENTINELS[4],
      }],
      income,
    },
  };
}

function assertExactKeys(obj, expected, label) {
  assert.deepEqual(Object.keys(obj).sort(), [...expected].sort(), label + " keys mismatch");
}

function assertAllowlistedExport(parsed, rawText, filename) {
  assert.match(filename, /^peercompute-income-summary-b\d+-\d{8}T\d{6}Z\.json$/);
  assertExactKeys(parsed, [
    "format", "format_version", "asset", "snapshot", "earned", "waiting", "working", "accounting_notes",
  ], "root");
  assert.equal(parsed.format, "peercompute.seller_income_summary");
  assert.equal(parsed.format_version, 1);
  assertExactKeys(parsed.asset, ["name", "simulated", "decimals", "amount_unit", "amount_encoding"], "asset");
  assert.equal(parsed.asset.name, "模拟 USDC");
  assert.equal(parsed.asset.simulated, true);
  assert.equal(parsed.asset.decimals, 6);
  assertExactKeys(parsed.snapshot, ["as_of_unix", "as_of_iso", "block"], "snapshot");
  assertExactKeys(parsed.earned, [
    "net_micro", "last_day_micro", "fee_micro", "kept_owed_micro",
    "settled_orders", "rejected_orders", "refunded_orders",
  ], "earned");
  assertExactKeys(parsed.waiting, ["net_micro", "orders", "claim_from_unix", "claim_from_iso"], "waiting");
  assertExactKeys(parsed.working, ["at_most_micro", "orders"], "working");
  assertExactKeys(parsed.accounting_notes, [
    "kept_owed_excluded_from_net", "waiting_and_working_excluded_from_earned",
  ], "accounting_notes");
  for (const [k, v] of [
    ["net_micro", parsed.earned.net_micro],
    ["last_day_micro", parsed.earned.last_day_micro],
    ["fee_micro", parsed.earned.fee_micro],
    ["kept_owed_micro", parsed.earned.kept_owed_micro],
    ["net_micro", parsed.waiting.net_micro],
    ["at_most_micro", parsed.working.at_most_micro],
  ]) {
    assert.equal(typeof v, "string", k + " must be string");
    assert.match(v, /^(0|[1-9]\d*)$/, k + " must be base-10 integer string");
    assert.ok(rawText.includes('"' + k + '": "' + v + '"'), k + " must be serialized as quoted string");
  }
  for (const s of SENTINELS) {
    assert.ok(!rawText.includes(s), "sentinel leaked into export JSON: " + s);
    assert.ok(!filename.includes(s), "sentinel leaked into export filename: " + s);
  }
}

function assertUnavailable(incomeRoot, label) {
  const text = getAllText(incomeRoot);
  assert.match(text, /收益与待结算 · Earnings & Pending/, label + " heading missing");
  assert.match(text, /收益快照暂不可用（离线或加载失败），未知不以零替代/, label + " zh unavailable notice missing");
  assert.match(text, /Income snapshot unavailable \(offline or load failed\); unknown is not shown as 0\./, label + " en unavailable notice missing");
  assert.equal(incomeRoot.querySelectorAll(".tile").length, 0, label + " must render zero .tile elements");
  assert.ok(incomeRoot.querySelectorAll("[role='status']").length >= 1, label + " must expose role=status");
  const btn = findByIdInTree(incomeRoot, "export-income");
  assert.ok(btn, label + " export button missing");
  assert.equal(btn.disabled, true, label + " export button must be disabled");
}

function testCssWrappingRules() {
  const css = fs.readFileSync(path.join(webDir, "ui.css"), "utf8");
  const checks = [
    ["stamp wrap", /#income\s+\.row\.spread\s*>\s*span\.small\.dim\s*\{[^}]*max-width:\s*100%[^}]*overflow-wrap:\s*anywhere/s],
    ["tile min-width", /#income\s+\.tiles\s+\.tile\s*\{[^}]*min-width:\s*0/s],
    ["tile big wrap", /#income\s+\.tile\s+\.big\s*\{[^}]*overflow-wrap:\s*anywhere/s],
    ["tile small wrap", /#income\s+\.tile\s+small\s*\{[^}]*overflow-wrap:\s*anywhere/s],
    ["export button wrap", /#income\s+#export-income\s*\{[^}]*max-width:\s*100%[^}]*white-space:\s*normal/s],
    ["stale banner wrap", /#income\s+#income-stale-banner\s*\{[^}]*overflow-wrap:\s*anywhere/s],
    ["narrow font size", /@media\s*\(max-width:\s*480px\)\s*\{[^}]*#income\s+\.tile\s+\.big\s*\{[^}]*font-size:/s],
  ];
  for (const [label, pattern] of checks) {
    assert.match(css, pattern, "ui.css missing #income rule: " + label);
  }
}

async function main() {
  // 1. Cold-start unavailable (markIncomeStale() called before first valid load)
  {
    const h = createHarness();
    assert.match(h.coinStrip.textContent, /模拟 USDC，没有真实价值，不是真的 USDC。/, "top strip must keep simulated USDC notice");
    h.api.markIncomeStale();
    assert.equal(h.api.getState().incomeStale, true);
    assert.equal(h.api.getState().incomeHasSnapshot, false);
    assertUnavailable(h.byId.income, "cold-start");
    h.api.downloadIncomeSummary();
    assert.equal(h.createdDownloads.length, 0, "cold-start must block download");
  }

  // 2. Valid long-amount snapshot, stale banner + duplicate guard, recovery via refresh(), empty, null, malformed
  {
    const h = createHarness();
    h.resetTimers();

    const validState = makeState();
    h.api.showIncome(validState.status, validState.owner);
    const validText = getAllText(h.byId.income);
    assert.match(validText, /收益与待结算 · Earnings & Pending/);
    assert.match(validText, /截至区块 #1024 · .* \/ As of block #1024/);
    assert.match(validText, /累计净收益 · Cumulative net/);
    assert.match(validText, /最近 24 小时净收益 · Last 24h net/);
    assert.match(validText, /待结算 · Pending/);
    assert.match(validText, /处理中，最多可得 · In progress \(max\)/);
    assert.match(validText, /模拟 USDC/);
    assert.match(validText, /市场单按 1% 向下取整扣维护费，直连免费 \/ Market 1% fee \(floored per order\), Direct 0% fee/);
    assert.match(validText, /9007199254740993\.123456/, "cumulative net >2^53 exact digits");
    assert.match(validText, /9007199254740995\.654321/, "last 24h net >2^53 exact digits");
    assert.match(validText, /90981810653949\.987654/, "fee >2^53 exact digits");
    assert.match(validText, /9007199254740999\.000001/, "waiting >2^53 exact digits");
    assert.match(validText, /18446744073709551615/, "working >2^53 exact digits");
    assert.equal(h.byId.income.querySelectorAll(".tile").length, 4);

    const exportBtn = findByIdInTree(h.byId.income, "export-income");
    assert.equal(exportBtn.disabled, false);

    // Export allowlist + exact quoted integer strings + zero fetch + privacy sentinels
    const fetchesBefore = h.fetchCalls.length;
    h.api.downloadIncomeSummary();
    assert.equal(h.fetchCalls.length, fetchesBefore, "export must not call fetch");
    assert.equal(h.createdDownloads.length, 1);
    assert.equal(h.revokedUrls.length, 1);
    const dl1 = h.createdDownloads[0];
    const raw1 = await dl1.blob.text();
    const parsed1 = JSON.parse(raw1);
    assertAllowlistedExport(parsed1, raw1, dl1.download);
    assert.equal(parsed1.snapshot.block, 1024);
    assert.equal(parsed1.earned.net_micro, "9007199254740993123456");
    assert.equal(parsed1.earned.last_day_micro, "9007199254740995654321");
    assert.equal(parsed1.earned.fee_micro, "90981810653949987654");
    assert.equal(parsed1.waiting.net_micro, "9007199254740999000001");
    assert.equal(parsed1.working.at_most_micro, "18446744073709551615000000");

    // Stale snapshot after prior valid load: banner shown, prior data retained, export blocked, no duplicate banner
    h.api.markIncomeStale();
    h.api.markIncomeStale();
    assert.equal(h.byId.income.querySelectorAll("#income-stale-banner").length, 1, "stale banner must not duplicate");
    const staleBanner = findByIdInTree(h.byId.income, "income-stale-banner");
    assert.equal(staleBanner.getAttribute("role"), "status");
    assert.match(staleBanner.textContent, /旧快照（离线或刷新失败）：当前数据可能已过期，已停用下载/);
    assert.match(staleBanner.textContent, /Stale snapshot \(offline or refresh failed\): data may be outdated; export disabled\./);
    assert.equal(findByIdInTree(h.byId.income, "export-income").disabled, true);
    assert.match(findByIdInTree(h.byId.income, "export-income-note").textContent, /旧快照/);
    assert.match(getAllText(h.byId.income), /9007199254740993\.123456/, "prior snapshot preserved while stale");
    h.api.downloadIncomeSummary();
    assert.equal(h.createdDownloads.length, 1, "stale snapshot must block download");

    // Clean recovery via refresh()
    const recoveredState = makeState({income: makeIncome({block: 2048, as_of: 1767236400})});
    h.setFetchImpl(async url => ({
      ok: true,
      status: 200,
      json: async () => (url.endsWith("/api/cases") ? {running: [], orders: [], total: 0} : recoveredState),
      text: async () => JSON.stringify(url.endsWith("/api/cases") ? {running: [], orders: [], total: 0} : recoveredState),
    }));
    await h.api.refresh();
    assert.equal(h.api.getState().incomeStale, false);
    assert.equal(findByIdInTree(h.byId.income, "income-stale-banner"), null, "recovery must clear stale banner");
    assert.equal(findByIdInTree(h.byId.income, "export-income").disabled, false, "recovery must re-enable export");
    assert.match(getAllText(h.byId.income), /截至区块 #2048 · .* \/ As of block #2048/);

    // Valid empty snapshot (0 orders, "0" amounts)
    const emptyState = makeState({income: makeEmptyIncome(2050, 1767240000), orders: []});
    h.api.showIncome(emptyState.status, emptyState.owner);
    const emptyText = getAllText(h.byId.income);
    assert.match(emptyText, /暂无已结算收益记录 \/ No settled earnings yet/);
    assert.match(emptyText, /截至区块 #2050 · .* \/ As of block #2050/);
    assert.doesNotMatch(emptyText, /Income snapshot unavailable/);
    assert.equal(findByIdInTree(h.byId.income, "export-income").disabled, false);
    h.api.downloadIncomeSummary();
    assert.equal(h.createdDownloads.length, 2);
    const dlEmpty = h.createdDownloads[1];
    const rawEmpty = await dlEmpty.blob.text();
    const parsedEmpty = JSON.parse(rawEmpty);
    assertAllowlistedExport(parsedEmpty, rawEmpty, dlEmpty.download);
    assert.equal(parsedEmpty.snapshot.block, 2050);
    assert.equal(parsedEmpty.earned.net_micro, "0");
    assert.equal(parsedEmpty.earned.settled_orders, 0);

    // income: null
    const nullState = makeState({income: null});
    h.api.showIncome(nullState.status, nullState.owner);
    assertUnavailable(h.byId.income, "income-null");
    assert.match(getAllText(h.byId.income), /暂时读不到/);
    h.api.downloadIncomeSummary();
    assert.equal(h.createdDownloads.length, 2, "income: null must block download");

    // malformed snapshot
    const badIncome = makeIncome();
    badIncome.earned.net = "1.25";
    const badState = makeState({income: badIncome});
    h.api.showIncome(badState.status, badState.owner);
    assertUnavailable(h.byId.income, "malformed");
    assert.match(getAllText(h.byId.income), /字段异常/);
    h.api.downloadIncomeSummary();
    assert.equal(h.createdDownloads.length, 2, "malformed snapshot must block download");
  }

  // 3. #income-scoped CSS wrapping rules
  testCssWrappingRules();

  console.log("ok");
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
