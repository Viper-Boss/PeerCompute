// Run: node tests/idle_market_visibility_vm.cjs src/peercompute/web
// Node built-ins only (zero Playwright). Verifies market listing state is derived
// exclusively from owner.market and owner.listings (never idle.listed_until or quotes.open),
// separated cleanly from direct-order readiness and accepting state.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag) {
    Object.assign(this, {
      tag,
      id: "",
      className: "",
      value: "",
      checked: false,
      disabled: false,
      hidden: false,
      href: "",
      type: "",
      placeholder: "",
      autocomplete: "",
      inputMode: "",
      children: [],
      handlers: {},
      dataset: {},
      attrs: {},
      own: "",
      isConnected: true,
      style: {},
    });
  }
  get textContent() {
    return this.own + this.children.map(c => c instanceof Element ? c.textContent : String(c ?? "")).join("");
  }
  set textContent(text) {
    this.own = text == null ? "" : String(text);
    this.children = [];
  }
  get childElementCount() {
    return this.children.filter(c => c instanceof Element).length;
  }
  get firstElementChild() {
    return this.children.find(c => c instanceof Element) || null;
  }
  get lastElementChild() {
    const els = this.children.filter(c => c instanceof Element);
    return els.length ? els[els.length - 1] : null;
  }
  get lastChild() {
    return this.children.length ? this.children[this.children.length - 1] : null;
  }
  get classList() {
    const self = this;
    return {contains: name => self.className.split(/\s+/).includes(name)};
  }
  append(...nodes) {
    this.children.push(...nodes);
  }
  prepend(...nodes) {
    this.children.unshift(...nodes);
  }
  replaceChildren(...nodes) {
    this.children = [...nodes];
    this.own = "";
  }
  remove() {
    this.isConnected = false;
  }
  setAttribute(name, value) {
    this.attrs[name] = String(value);
  }
  getAttribute(name) {
    return this.attrs[name] ?? null;
  }
  addEventListener(name, handler) {
    this.handlers[name] = handler;
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some(c => c instanceof Element && c.contains(node));
  }
  closest() {
    return null;
  }
  querySelectorAll() {
    return [];
  }
  querySelector() {
    return null;
  }
  focus() {}
  find(test) {
    return this.children.flatMap(c => c instanceof Element ? [...(test(c) ? [c] : []), ...c.find(test)] : []);
  }
}

const byId = new Map();
for (const id of ["who", "live", "income", "shield", "price", "idle", "cap", "listings", "cases", "toast"]) {
  const node = new Element("div");
  node.id = id;
  byId.set(id, node);
}

let statePayload = null;
const scheduled = [];
const page = {
  document: {
    createElement: tag => new Element(tag),
    getElementById: id => byId.get(id) || null,
    querySelectorAll: () => [],
    querySelector: () => new Element("main"),
    activeElement: null,
    body: new Element("body"),
  },
  location: {hash: "#key=test-key", pathname: "/", reload() {}},
  sessionStorage: {setItem() {}, getItem: () => "test-key"},
  history: {replaceState() {}},
  URLSearchParams,
  URL: {createObjectURL: () => "blob:test", revokeObjectURL() {}},
  Blob,
  Node: Element,
  console,
  setTimeout: (fn, ms) => {
    const id = scheduled.length + 1;
    scheduled.push({fn, ms, cancelled: false});
    return id;
  },
  clearTimeout: id => {
    if (id && scheduled[id - 1]) scheduled[id - 1].cancelled = true;
  },
  setInterval: () => 0,
  fetch: async url => {
    if (String(url).endsWith("/api/cases")) {
      return {ok: true, json: async () => ({orders: [], running: [], total: 0})};
    }
    if (String(url).endsWith("/api/state")) {
      return {ok: true, json: async () => JSON.parse(JSON.stringify(statePayload))};
    }
    throw new Error("unexpected fetch: " + url);
  },
};

const webDir = process.argv[2];
const read = name => fs.readFileSync(path.join(webDir, name), "utf8");

const FUTURE_UNTIL = 1893456000;

function makeListing(name, state, revision = 1) {
  return {
    name,
    state,
    revision,
    up_to_date: true,
    expires_at: FUTURE_UNTIL,
  };
}

function makeOrder(id = "0x" + "ab".repeat(32)) {
  return {
    order: id,
    state: "running",
    buyer: "0x222222",
    amount: "100000",
    fee: "5000",
    net: "95000",
    until: FUTURE_UNTIL,
  };
}

function makeState({
  paused = false,
  quotesOpen = false,
  quotesReason = "paused",
  idleOverrides = {},
  market = true,
  listings = [],
  orders = [],
  fleet = null,
} = {}) {
  const owner = {
    version: 1,
    price: "100000",
    pricing: null,
    market,
    orders,
    limits: null,
    income: {
      as_of: 1700000000,
      block: 1,
      earned: {net: "0", fee: "0", last_day: "0", orders: 0, rejected: 0, refunded: 0, kept: "0"},
      waiting: {net: "0", orders: 0, claim_from: null},
      working: {at_most: "0", orders: 0},
    },
    idle: {
      enabled: true,
      allowed: true,
      listing: "chat",
      min_idle_seconds: 60,
      settle_seconds: 10,
      min_vram_gb: 8,
      max_power_w: 150,
      max_temperature_c: 75,
      hours: ["22:00-07:00"],
    },
  };
  if (listings !== "__OMIT__") owner.listings = listings;
  return {
    status: {
      paused,
      seller: "0x1111111111111111111111111111111111111111",
      balance: "1000000",
      quotes: {open: quotesOpen, reason: quotesOpen ? null : quotesReason, explanation: null},
      recovery: {checked: true, waiting: {}},
      capacity: {
        open_orders: {used: orders.length, limit: 4, free: 4 - orders.length},
        inference: {used: 0, reserved: 0, limit: 2, free: 2, pending_releases: 0},
      },
      price: {price: "100000", source: "fixed", status: "ok"},
      speed: {simulated: true, answers: 0, published: false},
      queue: null,
      announced: null,
      fleet,
      metered: null,
      staged: null,
      idle: {
        open: quotesOpen,
        reasons: [],
        simulated_signals: true,
        releasing: false,
        handoff_complete: !quotesOpen,
        listed_until: null,
        listing_changes_today: 0,
        listing_changes_limit: 3,
        listing_budget_exhausted: false,
        status_reasons: [],
        ...idleOverrides,
      },
    },
    owner,
  };
}

function pillsOf(root) {
  return root.find(n => n.tag === "span" && n.className.split(/\s+/).includes("pill")).map(n => ({
    text: n.textContent,
    cls: n.className,
  }));
}

function pairValue(root, label) {
  const dls = root.find(n => n.tag === "dl");
  for (const dl of dls) {
    for (let i = 0; i + 1 < dl.children.length; i += 2) {
      if (dl.children[i].textContent === label) return dl.children[i + 1].textContent;
    }
  }
  return null;
}

function notesOf(root) {
  return root.find(n => n.tag === "p" && n.className.includes("note")).map(n => n.textContent);
}

function emptyOf(root) {
  const nodes = root.find(n => n.tag === "p" && n.className.split(/\s+/).includes("empty"));
  return nodes.length ? nodes[0].textContent : null;
}

function flush() {
  return new Promise(resolve => setImmediate(resolve));
}

(async () => {
  statePayload = makeState();
  vm.runInNewContext(
    read("ui.js") + "\n" + read("case.js") + "\n" + read("console.js") +
      "\nObject.assign(this, {refresh, showLive, showState, showIncome, marketListingState});",
    page,
    {timeout: 5000}
  );
  await flush();
  await flush();

  const live = byId.get("live");
  const income = byId.get("income");

  // Direct unit checks on marketListingState helper
  assert.equal(page.marketListingState({market: false, listings: [makeListing("chat", "active")]}, true).kind, "direct");
  assert.equal(page.marketListingState({market: true, listings: null}, true).kind, "unknown");
  assert.equal(page.marketListingState({market: true}, false).kind, "unknown");
  assert.equal(page.marketListingState({market: true, listings: "invalid"}, true).kind, "unknown");
  assert.equal(page.marketListingState({market: true, listings: [makeListing("a", "active"), makeListing("b", "active")]}, true).count, 2);
  assert.equal(page.marketListingState({market: true, listings: [makeListing("a", "expired"), makeListing("b", "invalid")]}, true).kind, "unlisted");
  assert.equal(page.marketListingState({market: true, listings: []}, false).kind, "unlisted");

  // Case B6: withdrawn + stale future idle.listed_until + open=true + budget 3/3
  statePayload = makeState({
    paused: false,
    quotesOpen: true,
    listings: [makeListing("chat", "withdrawn", 4)],
    idleOverrides: {
      open: true,
      listed_until: FUTURE_UNTIL,
      handoff_complete: false,
      status_reasons: ["listing_budget_exhausted"],
      listing_changes_today: 3,
      listing_changes_limit: 3,
      listing_budget_exhausted: true,
    },
  });
  await page.refresh();
  let pills = pillsOf(live);
  assert.ok(pills.some(p => p.text === "正在接单" && p.cls.includes("green")), JSON.stringify(pills));
  assert.ok(pills.some(p => p.text === "未在市场挂牌" && p.cls.includes("amber")), JSON.stringify(pills));
  assert.ok(!live.textContent.includes("已在市场挂牌"), "must never show 已在市场挂牌 when withdrawn");
  assert.equal(pairValue(live, "市场挂牌"), "当前未在市场挂牌（市场列表不可见；已知直连地址仍可下单）");
  assert.equal(pairValue(live, "今日自动挂牌"), "3 / 3 次（已达上限，仅影响自动挂牌/下架）");
  assert.ok(notesOf(live).some(t => t.includes("自动接单已开放") && t.includes("不影响继续接单")), notesOf(live).join(" | "));
  assert.equal(emptyOf(income), "没有在途订单。当前未在市场挂牌，市场列表看不到你；但本机仍在接单，已知直连地址的买家仍可下单。");

  // Case B1: withdrawn + stale future idle.listed_until + manual pause + budget 3/3
  statePayload = makeState({
    paused: true,
    quotesOpen: false,
    quotesReason: "paused",
    listings: [makeListing("chat", "withdrawn", 5)],
    idleOverrides: {
      open: false,
      listed_until: FUTURE_UNTIL,
      handoff_complete: true,
      status_reasons: ["manual_pause", "listing_budget_exhausted"],
      listing_changes_today: 3,
      listing_changes_limit: 3,
      listing_budget_exhausted: true,
    },
  });
  await page.refresh();
  pills = pillsOf(live);
  assert.ok(pills.some(p => p.text === "已暂停"), JSON.stringify(pills));
  assert.ok(pills.some(p => p.text === "未在市场挂牌" && !p.cls.includes("amber") && !p.cls.includes("green")), JSON.stringify(pills));
  assert.equal(pairValue(live, "市场挂牌"), "当前未在市场挂牌（当前暂不接单）");
  assert.ok(notesOf(live).some(t => t.includes("你已手动暂停")), notesOf(live).join(" | "));
  assert.ok(notesOf(live).some(t => t.includes("不决定是否暂停接单")), notesOf(live).join(" | "));
  assert.equal(pairValue(live, "今日自动挂牌"), "3 / 3 次（已达上限，仅影响自动挂牌/下架）");
  assert.equal(emptyOf(income), "没有在途订单。当前未在市场挂牌，且暂不接新单。");

  // Case A: active + idle.listed_until=null + manual pause
  statePayload = makeState({
    paused: true,
    quotesOpen: false,
    quotesReason: "paused",
    listings: [makeListing("chat", "active", 6)],
    idleOverrides: {
      open: false,
      listed_until: null,
      handoff_complete: true,
      status_reasons: ["manual_pause"],
    },
  });
  await page.refresh();
  pills = pillsOf(live);
  assert.ok(pills.some(p => p.text === "已暂停"), JSON.stringify(pills));
  assert.ok(pills.some(p => p.text === "已在市场挂牌" && p.cls.includes("green")), JSON.stringify(pills));
  assert.equal(pairValue(live, "市场挂牌"), "有效挂牌 1 项（当前暂不接单）");
  assert.equal(emptyOf(income), "没有在途订单。当前暂不接新单。");

  // Case C: active + idle.listed_until=null + open=true
  statePayload = makeState({
    paused: false,
    quotesOpen: true,
    listings: [makeListing("chat", "active", 6), makeListing("code", "active", 2)],
    idleOverrides: {
      open: true,
      listed_until: null,
      handoff_complete: false,
      status_reasons: [],
    },
  });
  await page.refresh();
  pills = pillsOf(live);
  assert.ok(pills.some(p => p.text === "正在接单" && p.cls.includes("green")), JSON.stringify(pills));
  assert.ok(pills.some(p => p.text === "已在市场挂牌" && p.cls.includes("green")), JSON.stringify(pills));
  assert.equal(pairValue(live, "市场挂牌"), "有效挂牌 2 项（市场可发现，也支持直连）");
  assert.equal(emptyOf(income), "没有在途订单。有买家付款后会出现在这里。");

  // Unknown: o.listings=null with stale future idle.listed_until and open=true
  statePayload = makeState({
    paused: false,
    quotesOpen: true,
    listings: null,
    idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
  });
  await page.refresh();
  pills = pillsOf(live);
  assert.ok(pills.some(p => p.text === "正在接单"), JSON.stringify(pills));
  assert.ok(pills.some(p => p.text === "市场挂牌未知" && p.cls.includes("amber")), JSON.stringify(pills));
  assert.equal(pairValue(live, "市场挂牌"), "暂无法核实市场挂牌状态；当前仍在接单，已知直连地址仍可下单");
  assert.equal(emptyOf(income), "没有在途订单。当前无法核实市场挂牌状态；本机仍在接单，已知直连地址的买家仍可下单。");

  // Unknown: o.listings omitted with stale future idle.listed_until and open=true
  statePayload = makeState({
    paused: false,
    quotesOpen: true,
    listings: "__OMIT__",
    idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
  });
  await page.refresh();
  assert.ok(pillsOf(live).some(p => p.text === "市场挂牌未知" && p.cls.includes("amber")));
  assert.equal(emptyOf(income), "没有在途订单。当前无法核实市场挂牌状态；本机仍在接单，已知直连地址的买家仍可下单。");

  // Unknown with open=false
  statePayload = makeState({
    paused: true,
    quotesOpen: false,
    listings: null,
    idleOverrides: {open: false, listed_until: FUTURE_UNTIL, handoff_complete: true, status_reasons: ["manual_pause"]},
  });
  await page.refresh();
  assert.ok(pillsOf(live).some(p => p.text === "市场挂牌未知" && p.cls.includes("amber")));
  assert.equal(pairValue(live, "市场挂牌"), "暂无法核实市场挂牌状态；当前暂不接单");
  assert.equal(emptyOf(income), "没有在途订单。当前无法核实市场挂牌状态，且暂不接新单。");

  // Direct mode: o.market=false with open=true and open=false
  statePayload = makeState({
    paused: false,
    quotesOpen: true,
    market: false,
    listings: null,
    idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
  });
  await page.refresh();
  pills = pillsOf(live);
  assert.ok(pills.some(p => p.text === "直连模式"), JSON.stringify(pills));
  assert.equal(pairValue(live, "市场挂牌"), "直连模式，无市场挂牌（可直连下单）");
  assert.equal(emptyOf(income), "没有在途订单。直连模式无市场挂牌，有买家通过直连付款后会出现在这里。");

  statePayload = makeState({
    paused: true,
    quotesOpen: false,
    market: false,
    listings: null,
    idleOverrides: {open: false, handoff_complete: true, status_reasons: ["manual_pause"]},
  });
  await page.refresh();
  assert.ok(pillsOf(live).some(p => p.text === "直连模式"));
  assert.equal(pairValue(live, "市场挂牌"), "直连模式，无市场挂牌（暂不接单）");
  assert.equal(emptyOf(income), "没有在途订单。直连模式无市场挂牌，当前暂不接新单。");

  // Alone (fleet unconfirmed) treats open as false even when quotes.open=true
  statePayload = makeState({
    paused: false,
    quotesOpen: true,
    listings: [makeListing("chat", "withdrawn", 1)],
    fleet: {as_of: 1700000000, machines: 3, answering: 1, confirmed: false, seats: 2, used: 0, reserved: 0, free: 2},
    idleOverrides: {open: true, handoff_complete: false, status_reasons: []},
  });
  await page.refresh();
  assert.ok(pillsOf(live).some(p => p.text === "断网，暂不接新单"));
  assert.equal(pairValue(live, "市场挂牌"), "当前未在市场挂牌（当前暂不接单）");
  assert.equal(emptyOf(income), "没有在途订单。当前未在市场挂牌，且暂不接新单。");

  // Listings-only dynamic refresh: IDENTICAL s and o.orders=[], mutating ONLY o.listings:
  // active -> withdrawn -> null -> active
  const baseDynamic = makeState({
    paused: false,
    quotesOpen: true,
    orders: [],
    idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
  });
  const transitions = [
    {
      listings: [makeListing("chat", "active", 1)],
      pill: "已在市场挂牌",
      income: "没有在途订单。有买家付款后会出现在这里。",
    },
    {
      listings: [makeListing("chat", "withdrawn", 2)],
      pill: "未在市场挂牌",
      income: "没有在途订单。当前未在市场挂牌，市场列表看不到你；但本机仍在接单，已知直连地址的买家仍可下单。",
    },
    {
      listings: null,
      pill: "市场挂牌未知",
      income: "没有在途订单。当前无法核实市场挂牌状态；本机仍在接单，已知直连地址的买家仍可下单。",
    },
    {
      listings: [makeListing("chat", "active", 3)],
      pill: "已在市场挂牌",
      income: "没有在途订单。有买家付款后会出现在这里。",
    },
  ];
  for (const step of transitions) {
    statePayload = {
      status: JSON.parse(JSON.stringify(baseDynamic.status)),
      owner: {...JSON.parse(JSON.stringify(baseDynamic.owner)), listings: step.listings},
    };
    await page.refresh();
    assert.ok(pillsOf(live).some(p => p.text === step.pill), `expected pill ${step.pill}, got ${JSON.stringify(pillsOf(live))}`);
    assert.equal(emptyOf(income), step.income);
  }

  // With non-empty o.orders: #live still explicitly displays "未在市场挂牌" when withdrawn + open=true
  statePayload = makeState({
    paused: false,
    quotesOpen: true,
    listings: [makeListing("chat", "withdrawn", 4)],
    orders: [makeOrder()],
    idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
  });
  await page.refresh();
  assert.ok(pillsOf(live).some(p => p.text === "未在市场挂牌" && p.cls.includes("amber")), JSON.stringify(pillsOf(live)));
  assert.equal(pairValue(live, "市场挂牌"), "当前未在市场挂牌（市场列表不可见；已知直连地址仍可下单）");
  assert.equal(emptyOf(income), null, "non-empty orders should render table, not empty text");

  console.log("ok");
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
