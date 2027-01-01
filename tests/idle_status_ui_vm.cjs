// Run: node tests/idle_status_ui_vm.cjs src/peercompute/web
// Node built-ins only (zero Playwright). Verifies idle status_reasons, handoff progress,
// daily listing budget, legacy compatibility, unknown-code privacy, and refresh() polling.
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

function makeState(idleOverrides = {}, {inferenceOverrides = {}, ownerVersion = 1} = {}) {
  return {
    status: {
      paused: false,
      seller: "0x1111111111111111111111111111111111111111",
      balance: "1000000",
      quotes: {open: Boolean(idleOverrides.open), reason: idleOverrides.open ? null : "paused", explanation: null},
      recovery: {checked: true, waiting: {}},
      capacity: {
        open_orders: {used: 0, limit: 4, free: 4},
        inference: {used: 0, reserved: 0, limit: 2, free: 2, pending_releases: 0, ...inferenceOverrides},
      },
      price: {price: "100000", source: "fixed", status: "ok"},
      speed: {simulated: true, answers: 0, published: false},
      queue: null,
      announced: null,
      fleet: null,
      metered: null,
      staged: null,
      idle: {
        open: false,
        reasons: ["outside the hours"],
        simulated_signals: true,
        releasing: false,
        handoff_complete: true,
        listed_until: null,
        listing_changes_today: 0,
        listing_changes_limit: 4,
        listing_budget_exhausted: false,
        status_reasons: ["outside_hours"],
        ...idleOverrides,
      },
    },
    owner: {
      version: ownerVersion,
      price: "100000",
      pricing: null,
      market: true,
      listings: [],
      orders: [],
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
    },
  };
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

function flush() {
  return new Promise(resolve => setImmediate(resolve));
}

(async () => {
  statePayload = makeState();
  vm.runInNewContext(
    read("ui.js") + "\n" + read("case.js") + "\n" + read("console.js") +
      "\nObject.assign(this, {refresh, showLive, showState, showIdle, STATUS_REASONS, REASONS, idleReasonLabels, idleHandoffText, idleBudgetText});",
    page,
    {timeout: 5000}
  );
  await flush();
  await flush();

  const live = byId.get("live");
  const idlePanel = byId.get("idle");
  const incomePanel = byId.get("income");

  // 1. Every single status_reason code emitted by #81 idle.py maps to a distinct label.
  const expectedCodes = [
    "not_allowed",
    "manual_pause",
    "chain_unreachable",
    "owner_unreachable",
    "shared_pool_unavailable",
    "releasing",
    "shared_hardware_in_use",
    "outside_hours",
    "listing_budget_exhausted",
    "no_fresh_signal",
    "owner_active",
    "not_idle_long_enough",
    "other_work",
    "low_vram",
    "high_power",
    "high_temperature",
    "settling",
  ];
  assert.deepEqual(Object.keys(page.STATUS_REASONS).sort(), [...expectedCodes].sort());
  const distinctLabels = new Set(expectedCodes.map(c => page.STATUS_REASONS[c]));
  assert.equal(distinctLabels.size, expectedCodes.length, "every status_reasons code must have a distinct label");

  // Verify rendering of each blocking code individually.
  for (const code of expectedCodes.filter(c => c !== "listing_budget_exhausted")) {
    statePayload = makeState({
      open: false,
      reasons: [],
      status_reasons: [code],
      releasing: code === "releasing",
      handoff_complete: code !== "releasing",
    });
    await page.refresh();
    const notes = notesOf(live);
    assert.ok(notes.some(t => t.includes("闲时出售暂未开放：") && t.includes(page.STATUS_REASONS[code])), `missing label for ${code}: ${notes.join(" | ")}`);
  }

  // 2. listing_budget_exhausted while open: amber notice, NOT blocked.
  statePayload = makeState({
    open: true,
    reasons: [],
    status_reasons: ["listing_budget_exhausted"],
    releasing: false,
    handoff_complete: false, // normal while open (paused is false)
    listing_changes_today: 2,
    listing_changes_limit: 2,
    listing_budget_exhausted: true,
  });
  await page.refresh();
  let notes = notesOf(live);
  assert.ok(!notes.some(t => t.includes("闲时出售暂未开放")), "open + budget exhausted must not claim closed");
  assert.ok(notes.some(t => t.includes("自动接单已开放") && t.includes("自动挂牌/下架") && t.includes("不影响继续接单")), notes.join(" | "));
  assert.equal(pairValue(live, "交还进度"), "空闲开放中");
  assert.equal(pairValue(live, "今日自动挂牌"), "2 / 2 次（已达上限，仅影响自动挂牌/下架）");

  // 3. listing_budget_exhausted while closed WITH blocking reasons: separated cleanly.
  statePayload = makeState({
    open: false,
    reasons: ["paused by the owner"],
    status_reasons: ["manual_pause", "outside_hours", "listing_budget_exhausted"],
    releasing: false,
    handoff_complete: true,
    listing_changes_today: 3,
    listing_changes_limit: 3,
    listing_budget_exhausted: true,
  });
  await page.refresh();
  notes = notesOf(live);
  assert.equal(notes.length, 2, "blocking note and budget note should be separate");
  assert.ok(notes[0].includes("闲时出售暂未开放：") && notes[0].includes("你已手动暂停") && notes[0].includes("不在允许的时段") && !notes[0].includes("已达上限"), notes[0]);
  assert.ok(notes[1].includes("仅影响自动挂牌/下架") && notes[1].includes("不决定是否暂停接单"), notes[1]);
  assert.equal(pairValue(live, "交还进度"), "已停止接单，预约已释放。已付款的任务可能仍在运行。");
  assert.equal(pairValue(live, "今日自动挂牌"), "3 / 3 次（已达上限，仅影响自动挂牌/下架）");

  // 4. listing_budget_exhausted alone while closed: does not blame budget for blocking orders.
  statePayload = makeState({
    open: false,
    reasons: ["paused by the owner"],
    status_reasons: ["listing_budget_exhausted"],
    listing_changes_today: 2,
    listing_changes_limit: 2,
    listing_budget_exhausted: true,
  });
  await page.refresh();
  notes = notesOf(live);
  assert.ok(notes[0].includes("闲时出售暂未开放：你已手动暂停。"), notes[0]);
  assert.ok(notes[1].includes("不决定是否暂停接单"), notes[1]);

  // 5. Coexistence: releasing + shared_hardware_in_use vs releasing + shared_pool_unavailable.
  statePayload = makeState(
    {open: false, releasing: true, handoff_complete: false, status_reasons: ["releasing", "shared_hardware_in_use", "manual_pause"]},
    {inferenceOverrides: {pending_releases: 2}}
  );
  await page.refresh();
  assert.ok(notesOf(live)[0].includes("正在释放此前的预留") && notesOf(live)[0].includes("共用的硬件正忙") && notesOf(live)[0].includes("你已手动暂停"));
  assert.equal(pairValue(live, "交还进度"), "释放中（待释放 2 笔，尚未交还完成）");

  statePayload = makeState(
    {open: false, releasing: true, handoff_complete: false, status_reasons: ["releasing", "shared_pool_unavailable"]},
    {inferenceOverrides: {pending_releases: 0}}
  );
  await page.refresh();
  assert.ok(notesOf(live)[0].includes("共享硬件状态不可读取") && !notesOf(live)[0].includes("共用的硬件正忙"));
  assert.equal(pairValue(live, "交还进度"), "释放中（尚未交还完成）");

  // 6. Handoff progress edge cases.
  statePayload = makeState(
    {open: false, releasing: false, handoff_complete: true, status_reasons: ["outside_hours"]},
    {inferenceOverrides: {pending_releases: 3}}
  );
  await page.refresh();
  assert.equal(pairValue(live, "交还进度"), "释放中（待释放 3 笔，尚未交还完成）");

  statePayload = makeState(
    {open: false, releasing: false, handoff_complete: false, status_reasons: ["outside_hours"]},
    {inferenceOverrides: {pending_releases: 0}}
  );
  await page.refresh();
  assert.equal(pairValue(live, "交还进度"), "交还未完成");

  // 7. Daily listing count edge cases: with limit, zero limit, without limit, missing count.
  statePayload = makeState({listing_changes_today: 1, listing_changes_limit: 4, listing_budget_exhausted: false});
  await page.refresh();
  assert.equal(pairValue(live, "今日自动挂牌"), "1 / 4 次（仅用于自动挂牌/下架）");

  statePayload = makeState({listing_changes_today: 0, listing_changes_limit: 0, listing_budget_exhausted: true});
  await page.refresh();
  assert.equal(pairValue(live, "今日自动挂牌"), "0 / 0 次（已达上限，仅影响自动挂牌/下架）");

  statePayload = makeState({listing_changes_today: 2, listing_changes_limit: undefined, listing_budget_exhausted: false});
  await page.refresh();
  assert.equal(pairValue(live, "今日自动挂牌"), "2 次（仅用于自动挂牌/下架）");

  // 8. Legacy backend missing all new fields.
  statePayload = makeState({
    open: false,
    reasons: ["owner is active", "SECRET_LEGACY_UNKNOWN_73"],
    status_reasons: undefined,
    releasing: undefined,
    handoff_complete: undefined,
    listing_changes_today: undefined,
    listing_changes_limit: undefined,
    listing_budget_exhausted: undefined,
    listed_until: undefined,
  }, {inferenceOverrides: {pending_releases: undefined}});
  await page.refresh();
  assert.ok(notesOf(live)[0].includes("你正在使用电脑") && notesOf(live)[0].includes("条件不满足"));
  assert.ok(!live.textContent.includes("SECRET_LEGACY_UNKNOWN_73"), "legacy unknown reason must never be echoed");
  assert.equal(pairValue(live, "交还进度"), "未知（旧版卖家程序）");
  assert.equal(pairValue(live, "今日自动挂牌"), "未知（旧版卖家程序）");

  // Legacy #81 string fallback without status_reasons.
  statePayload = makeState({
    open: false,
    reasons: ["releasing previous reservations", "paused by the owner", "the chain cannot be reached", "the admin port has ended"],
    status_reasons: undefined,
  });
  await page.refresh();
  for (const label of ["正在释放此前的预留", "你已手动暂停", "测试链连不上", "管理端口已断开"]) {
    assert.ok(notesOf(live)[0].includes(label), `legacy fallback missing ${label}`);
  }

  // 9. Unknown codes, non-strings, and prototype keys never echoed into DOM.
  statePayload = makeState({
    open: false,
    reasons: [],
    status_reasons: ["SECRET_UNKNOWN_CODE_73", "__proto__", "constructor", "toString", 123, null, {}],
  });
  await page.refresh();
  assert.equal(notesOf(live)[0], "闲时出售暂未开放：其他未识别条件。");
  for (const leaked of ["SECRET_UNKNOWN_CODE_73", "__proto__", "constructor", "toString", "function"]) {
    assert.ok(!live.textContent.includes(leaked), `must not echo ${leaked}`);
  }

  // 10. Real refresh() polling updates #live on every new liveText field WITHOUT clobbering #idle draft.
  const hoursInput = idlePanel.find(n => n.tag === "input" && n.placeholder === "22:00-08:00")[0];
  assert.ok(hoursInput, "hours input must exist in #idle");
  hoursInput.value = "01:00-05:00"; // unsaved user draft

  const baseIdle = {
    open: false,
    reasons: ["outside the hours"],
    status_reasons: ["outside_hours"],
    releasing: false,
    handoff_complete: true,
    listing_changes_today: 0,
    listing_changes_limit: 5,
    listing_budget_exhausted: false,
    listed_until: 1700001000,
  };
  statePayload = makeState(baseIdle);
  await page.refresh();
  assert.ok(notesOf(live)[0].includes("不在允许的时段"));

  // Change status_reasons only (keep open & reasons identical).
  statePayload = makeState({...baseIdle, status_reasons: ["chain_unreachable"]});
  await page.refresh();
  assert.ok(notesOf(live)[0].includes("测试链连不上"), "status_reasons change must refresh #live");
  assert.equal(hoursInput.value, "01:00-05:00");

  // Change releasing only.
  statePayload = makeState({...baseIdle, status_reasons: ["chain_unreachable"], releasing: true});
  await page.refresh();
  assert.equal(pairValue(live, "交还进度"), "释放中（尚未交还完成）");
  assert.equal(hoursInput.value, "01:00-05:00");

  // Change handoff_complete only.
  statePayload = makeState({...baseIdle, status_reasons: ["chain_unreachable"], releasing: false, handoff_complete: false});
  await page.refresh();
  assert.equal(pairValue(live, "交还进度"), "交还未完成");
  assert.equal(hoursInput.value, "01:00-05:00");

  // Change listing_changes_today only.
  statePayload = makeState({...baseIdle, status_reasons: ["chain_unreachable"], releasing: false, handoff_complete: false, listing_changes_today: 2});
  await page.refresh();
  assert.equal(pairValue(live, "今日自动挂牌"), "2 / 5 次（仅用于自动挂牌/下架）");
  assert.equal(hoursInput.value, "01:00-05:00");

  // Change listing_changes_limit only.
  statePayload = makeState({...baseIdle, status_reasons: ["chain_unreachable"], releasing: false, handoff_complete: false, listing_changes_today: 2, listing_changes_limit: 2});
  await page.refresh();
  assert.equal(pairValue(live, "今日自动挂牌"), "2 / 2 次（已达上限，仅影响自动挂牌/下架）");
  assert.equal(hoursInput.value, "01:00-05:00");

  // Change listing_budget_exhausted only.
  statePayload = makeState({...baseIdle, status_reasons: ["chain_unreachable"], releasing: false, handoff_complete: false, listing_changes_today: 1, listing_changes_limit: 5, listing_budget_exhausted: true});
  await page.refresh();
  assert.ok(notesOf(live).some(t => t.includes("不决定是否暂停接单")));
  assert.equal(hoursInput.value, "01:00-05:00");

  // Change listed_until only (verifies it's part of liveText key without breaking draft).
  statePayload = makeState({...baseIdle, status_reasons: ["chain_unreachable"], releasing: false, handoff_complete: false, listing_changes_today: 1, listing_changes_limit: 5, listing_budget_exhausted: true, listed_until: 1700009999});
  await page.refresh();
  assert.equal(hoursInput.value, "01:00-05:00");

  // Verify #income panel remains untouched / intact.
  assert.ok(incomePanel.textContent.includes("收益与待结算"));

  console.log("ok");
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
