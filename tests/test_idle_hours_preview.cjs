// Run: node tests/test_idle_hours_preview.cjs src/peercompute/web [--eval]
// Node built-ins only. Tests parseIdleHours, formatters, and showIdle preview rendering without network access.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[2];
const evalMode = process.argv.includes("--eval");

class Element {
  constructor(tag) {
    Object.assign(this, {
      tag, className: "", id: "", textContent: "", dataset: {}, children: [], handlers: {},
      parent: null, disabled: false, type: "", checked: false, value: "", hidden: false,
      placeholder: "", autocomplete: "", attrs: {},
    });
  }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get isConnected() { return true; }
  get allText() { return [this.textContent, ...this.children.map(c => c.allText)].join(" "); }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === "string") {
        const t = new Element("#text");
        t.textContent = n;
        t.parent = this;
        this.children.push(t);
      } else if (n && typeof n === "object") {
        n.parent = this;
        this.children.push(n);
      }
    }
  }
  prepend(...nodes) {
    for (const n of [...nodes].reverse()) if (n && typeof n === "object") { n.parent = this; this.children.unshift(n); }
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(k, fn) { this.handlers[k] = fn; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  contains() { return false; }
  focus() {}
}

function findById(node, id) {
  if (!node) return null;
  if (node.id === id) return node;
  for (const child of node.children) {
    const found = findById(child, id);
    if (found) return found;
  }
  return null;
}

const byId = {};
for (const id of ["live", "income", "price", "idle", "cap", "cap-now", "listings", "cases", "who", "toast"]) {
  const e = new Element("div");
  e.id = id;
  byId[id] = e;
}

const fetchCalls = [];
const sandbox = {
  document: {
    createElement: tag => new Element(tag),
    getElementById: id => byId[id] || findById(byId.idle, id),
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
  setTimeout: () => 1,
  clearTimeout() {},
  setInterval: () => 1,
  console,
  fetch: async url => {
    fetchCalls.push(url);
    return new Promise(() => {});
  },
};
sandbox.window = sandbox;

for (const name of ["ui.js", "case.js", "console.js"]) {
  vm.runInNewContext(fs.readFileSync(path.join(webDir, name), "utf8"), sandbox, {filename: name, timeout: 3000});
}
vm.runInNewContext("this.__idleTest = {parseIdleHours, formatIdleClock, formatIdleDuration, showIdle};", sandbox);
const api = sandbox.__idleTest;

if (evalMode) {
  const inputs = JSON.parse(fs.readFileSync(0, "utf8"));
  const results = inputs.map(text => api.parseIdleHours(text));
  process.stdout.write(JSON.stringify(results));
  process.exit(0);
}

// Self-tests
assert.equal(api.formatIdleClock(0), "00:00");
assert.equal(api.formatIdleClock(59), "00:59");
assert.equal(api.formatIdleClock(1439), "23:59");
assert.equal(api.formatIdleClock(1440), "24:00");
assert.equal(api.formatIdleDuration(0), "0 小时 0 分钟");
assert.equal(api.formatIdleDuration(90), "1 小时 30 分钟");
assert.equal(api.formatIdleDuration(1440), "24 小时 0 分钟");

const plain = value => JSON.parse(JSON.stringify(value));

const empty = api.parseIdleHours("   ");
assert.equal(empty.ok, true);
assert.deepEqual(plain(empty.spans), []);
assert.deepEqual(plain(empty.segments), [[0, 1440]]);
assert.equal(empty.totalMinutes, 1440);
assert.equal(empty.allDay, true);
assert.equal(empty.emptyDefault, true);

const overnight = api.parseIdleHours("22:00-08:00");
assert.equal(overnight.ok, true);
assert.deepEqual(plain(overnight.segments), [[0, 480], [1320, 1440]]);
assert.equal(overnight.totalMinutes, 600);
assert.equal(overnight.allDay, false);

const merged = api.parseIdleHours("08:00-12:00, 12:00-14:00，10:00-15:30");
assert.equal(merged.ok, true);
assert.deepEqual(plain(merged.segments), [[480, 930]]);
assert.equal(merged.totalMinutes, 450);
assert.equal(merged.merged, true);

const same = api.parseIdleHours("08:00-08:00");
assert.equal(same.ok, true);
assert.deepEqual(plain(same.segments), [[0, 1440]]);
assert.equal(same.sameStartEnd, true);
assert.equal(same.allDay, true);

for (const bad of [",", "，", "22:00-08:00,", ",22:00-08:00", "24:00-01:00", "22:00-24:00", "8:00-12:00", "12:00-12:60", "bad"]) {
  const res = api.parseIdleHours(bad);
  assert.equal(res.ok, false, bad + " must fail");
  assert.equal(res.allDay, undefined, bad + " must not look like allDay");
}

// showIdle interactive DOM checks: no network requests while editing.
const callsBefore = fetchCalls.length;
api.showIdle({
  idle: {
    enabled: true,
    allowed: false,
    min_idle_seconds: 600,
    settle_seconds: 60,
    min_vram_gb: 8,
    max_power_w: 200,
    max_temperature_c: 70,
    hours: ["22:00-08:00"],
  },
}, {price: {price: "250000"}});

const input = findById(byId.idle, "idle-hours");
const preview = findById(byId.idle, "idle-hours-preview");
const saveBtn = findById(byId.idle, "idle-save");
assert.ok(input && preview && saveBtn);
assert.equal(input.getAttribute("aria-describedby"), "idle-hours-preview");
assert.equal(input.getAttribute("aria-invalid"), "false");
assert.equal(saveBtn.disabled, false);
assert.match(preview.allText, /已保存规则预览/);
assert.match(preview.allText, /00:00–08:00/);
assert.match(preview.allText, /22:00–24:00/);
assert.match(preview.allText, /10 小时 0 分钟/);
assert.match(preview.allText, /卖家机器本地钟表时间/);
assert.match(preview.allText, /授权/);

// Draft change
input.value = "09:00-12:30, 12:30-15:00";
input.handlers.input();
assert.equal(saveBtn.disabled, false);
assert.equal(input.getAttribute("aria-invalid"), "false");
assert.match(preview.allText, /草稿预览（未保存）/);
assert.match(preview.allText, /09:00–15:00/);
assert.match(preview.allText, /6 小时 0 分钟/);
assert.match(preview.allText, /合并/);

// Invalid draft must block saving and must NOT be treated as all day.
input.value = ",";
input.handlers.input();
assert.equal(saveBtn.disabled, true);
assert.equal(input.getAttribute("aria-invalid"), "true");
assert.match(preview.allText, /草稿输入无效（无法保存）/);
assert.match(preview.allText, /不会按全天处理/);
assert.ok(!/每日合计/.test(preview.allText));

// Recovery to valid blank = all day draft.
input.value = "";
input.handlers.input();
assert.equal(saveBtn.disabled, false);
assert.equal(input.getAttribute("aria-invalid"), "false");
assert.match(preview.allText, /24 小时 0 分钟（全天）/);
assert.equal(fetchCalls.length, callsBefore, "editing preview must not send requests");

console.log("ok");
