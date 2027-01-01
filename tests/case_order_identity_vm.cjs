// Browserless Node VM tests for case.js full order ID, safe export filenames, and focus preservation (AG106).
// Uses Node built-ins only (zero Playwright / Chromium dependency).
// Usage: node tests/case_order_identity_vm.cjs <web_dir>
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[2] || path.resolve(__dirname, "..", "src", "peercompute", "web");

const ORDER_A = "0x11112222" + "a".repeat(52) + "9999";
const ORDER_B = "0x11112222" + "b".repeat(52) + "9999";
assert.equal(ORDER_A.length, 66);
assert.equal(ORDER_B.length, 66);
assert.equal(ORDER_A.slice(0, 10), ORDER_B.slice(0, 10), "orders must share prefix to catch truncation collisions");
assert.equal(ORDER_A.slice(-4), ORDER_B.slice(-4), "orders must share suffix to catch brief() collisions");

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

function matchesSimple(node, sel) {
  if (!node || !node.tag || node.tag === "#text") return false;
  if (sel === "[id]") return Boolean(node.id);
  if (sel === "[aria-expanded]") return Object.prototype.hasOwnProperty.call(node.attrs, "aria-expanded");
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
  constructor(tag, docRef) {
    Object.assign(this, {
      tag: String(tag),
      tagName: String(tag).toUpperCase(),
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
      tabIndex: 0,
      download: "",
      href: "",
      _disconnected: false,
      _doc: docRef || null,
      _clicked: false,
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
        const textNode = new Element("#text", this._doc);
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
        const textNode = new Element("#text", this._doc);
        textNode.textContent = String(n);
        textNode.parent = this;
        items.push(textNode);
      }
    }
    this.children.unshift(...items);
  }
  replaceChildren(...nodes) {
    for (const c of this.children) {
      if (c && typeof c === "object") {
        if (this._doc && this._doc.activeElement && c.contains(this._doc.activeElement)) {
          this._doc.activeElement = this._doc.body;
        }
        c.parent = null;
      }
    }
    this.children = [];
    this.textContent = "";
    this.append(...nodes);
  }
  remove() {
    if (this._doc && this._doc.activeElement && this.contains(this._doc.activeElement)) {
      this._doc.activeElement = this._doc.body;
    }
    if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
    this.parent = null;
    this._disconnected = true;
  }
  contains(node) {
    let cur = node;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parent;
    }
    return false;
  }
  closest(sel) {
    let cur = this;
    while (cur && cur.tag !== "#text") {
      if (matchesSimple(cur, sel)) return cur;
      cur = cur.parent;
    }
    return null;
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(type, fn) { (this.handlers[type] ||= []).push(fn); }
  dispatch(type) {
    for (const fn of (this.handlers[type] || []).slice()) fn({target: this});
  }
  focus() {
    if (this._doc && !this.disabled) this._doc.activeElement = this;
  }
  click() {
    this._clicked = true;
    if (this._doc && this._doc._onClick) this._doc._onClick(this);
    this.dispatch("click");
  }
  showModal() {
    if (this._doc) this._doc._openDialog = this;
  }
  close() {
    if (this._doc && this._doc._openDialog === this) this._doc._openDialog = null;
    this.dispatch("close");
  }
  scrollIntoView() {}
  querySelectorAll(sel) {
    const out = [];
    const parts = sel.split(",").map(s => s.trim()).filter(Boolean);
    walkElements(this, node => {
      if (parts.some(p => matchesSimple(node, p))) out.push(node);
    });
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
}

function makeCaseView(order, {
  side = "buyer",
  action = side === "seller" ? "appeal" : "answer",
  status = "no appeal",
  timeline = [],
  sending = false,
} = {}) {
  return {
    order,
    side,
    state: "Rejected",
    question: "quality",
    status,
    kind: "fixed",
    amount: "1000000",
    clocks: [],
    final: {back: "500000", seller_net: "495000", fee: "5000", adds_up: true, failed_then: {}},
    stakes: null,
    findings: [{kind: "fact", code: "received", basis: "signature", characters: 111}],
    timeline,
    sending,
    ways: action ? [{open: true, who: side, do: action, until: 1767312000}] : [],
    holds: {files: true, answer: true},
    register: true,
  };
}

function makeHarness({sellerSide = false, withNode = true, deferredView = false} = {}) {
  const byId = {};
  const doc = {
    activeElement: null,
    body: null,
    _openDialog: null,
    _onClick: null,
  };
  const docBody = new Element("body", doc);
  docBody.id = "body";
  doc.body = docBody;
  doc.activeElement = docBody;

  const main = new Element("main", doc);
  main.id = "main";
  docBody.append(main);
  byId.main = main;

  const toast = new Element("div", doc);
  toast.id = "toast";
  docBody.append(toast);
  byId.toast = toast;

  const outsideBtn = new Element("button", doc);
  outsideBtn.id = "outside-control";
  outsideBtn.textContent = "外部按钮";
  docBody.append(outsideBtn);
  byId["outside-control"] = outsideBtn;

  if (sellerSide) {
    const cases = new Element("div", doc);
    cases.id = "cases";
    main.append(cases);
    byId.cases = cases;
  }

  doc.createElement = tag => new Element(tag, doc);
  doc.getElementById = id => byId[id] || null;
  doc.querySelector = sel => sel === "main" ? main : docBody.querySelector(sel);
  doc.querySelectorAll = sel => docBody.querySelectorAll(sel);
  doc.addEventListener = () => {};

  const downloads = [];
  doc._onClick = node => {
    if (node.tag.toLowerCase() === "a" && node.download) {
      downloads.push({download: node.download, href: node.href});
    }
  };

  const blobs = [];
  const viewCalls = [];
  const posts = [];
  const evidenceCalls = [];
  const openCases = sellerSide ? undefined : new Set();

  const views = new Map([
    [ORDER_A, makeCaseView(ORDER_A, {side: sellerSide ? "seller" : "buyer"})],
    [ORDER_B, makeCaseView(ORDER_B, {side: sellerSide ? "seller" : "buyer"})],
  ]);

  const casesBody = {
    running: [],
    orders: [
      {order: ORDER_A, amount: "1000000", status: "no appeal", entries: [], by_use: null},
      {order: ORDER_B, amount: "1000000", status: "no appeal", entries: [], by_use: null},
    ],
    total: 2,
  };

  let viewHook = null;

  const sandbox = {
    document: doc,
    location: {hash: "#key=local", pathname: "/", reload() {}},
    sessionStorage: {setItem() {}, getItem: () => "local"},
    history: {replaceState() {}},
    addEventListener() {},
    URLSearchParams,
    Blob: class FakeBlob {
      constructor(parts, opts) { this.parts = parts; this.opts = opts; blobs.push(this); }
    },
    URL: {
      createObjectURL: blob => {
        const idx = blobs.indexOf(blob);
        return "blob:test/" + idx;
      },
      revokeObjectURL() {},
    },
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
        const rec = Object.assign(deferred(), {order});
        viewCalls.push(rec);
        if (viewHook) return viewHook(rec, views.get(order));
        if (deferredView) {
          const data = await rec.promise;
          return {ok: true, json: async () => JSON.parse(JSON.stringify(data))};
        }
        return {ok: true, json: async () => JSON.parse(JSON.stringify(views.get(order)))};
      }
      const buyerView = url.match(/^\/api\/orders\/(0x[0-9a-fA-F]+)\/case$/);
      if (buyerView) {
        const order = buyerView[1];
        const rec = Object.assign(deferred(), {order});
        viewCalls.push(rec);
        if (viewHook) return viewHook(rec, views.get(order));
        if (deferredView) {
          const data = await rec.promise;
          return {ok: true, json: async () => JSON.parse(JSON.stringify(data))};
        }
        return {ok: true, json: async () => JSON.parse(JSON.stringify(views.get(order)))};
      }
      if (url === "/api/case-evidence" || url.match(/^\/api\/orders\/0x[0-9a-fA-F]+\/case\/evidence$/)) {
        const body = JSON.parse(options.body || "{}");
        const order = body.order || url.match(/^\/api\/orders\/(0x[0-9a-fA-F]+)\/case\/evidence$/)[1];
        evidenceCalls.push({url, order, body});
        return {ok: true, json: async () => ({order, files: [{order, kind: "receipt"}]})};
      }
      if (url === "/api/appeal" || url.match(/^\/api\/orders\/0x[0-9a-fA-F]+\/dispute$/)) {
        const body = JSON.parse(options.body || "{}");
        const req = Object.assign(deferred(), {url, body});
        posts.push(req);
        const res = await req.promise;
        return {ok: res.status >= 200 && res.status < 300, json: async () => res.body};
      }
      throw new Error("unexpected fetch: " + url);
    },
  };
  if (withNode) sandbox.Node = Element;
  if (!sellerSide) sandbox.openCases = openCases;
  sandbox.window = sandbox;

  for (const name of ["ui.js", "case.js"]) {
    vm.runInNewContext(fs.readFileSync(path.join(webDir, name), "utf8"), sandbox, {filename: name, timeout: 3000});
  }

  return {
    sandbox, doc, docBody, main, byId, outsideBtn,
    downloads, blobs, viewCalls, posts, evidenceCalls, views, openCases,
    setViewHook: fn => { viewHook = fn; },
    eval: code => vm.runInContext(code, vm.createContext ? sandbox : sandbox),
  };
}

function runCode(h, code) {
  return vm.runInNewContext(code, h.sandbox, {timeout: 3000});
}

async function flush(n = 8) {
  for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r));
}

function getOrderCodes(container) {
  return container.querySelectorAll("code.case-order-id");
}

function findButton(container, label) {
  return container.querySelectorAll("button").find(b => b.textContent === label) || null;
}

async function testEvidenceFilename() {
  const h = makeHarness({sellerSide: false});
  const fn = name => runCode(h, `evidenceFilename(${JSON.stringify(name)})`);

  const fileA = fn(ORDER_A);
  const fileB = fn(ORDER_B);
  assert.equal(fileA, "case-" + ORDER_A.slice(2).toLowerCase() + ".json");
  assert.equal(fileB, "case-" + ORDER_B.slice(2).toLowerCase() + ".json");
  assert.notEqual(fileA, fileB, "colliding prefix+suffix orders must have distinct filenames");

  const upper = "0x" + "AB".repeat(32);
  assert.equal(fn(upper), "case-" + "ab".repeat(32) + ".json", "uppercase hex must normalize lowercase");

  const traversal = fn("../../etc/passwd");
  assert.ok(!traversal.includes("/") && !traversal.includes("\\") && !traversal.includes(".."), "no path traversal");
  assert.equal(traversal, "case-etcpasswd.json");

  const winTrav = fn("..\\..\\secret.json");
  assert.ok(!winTrav.includes("\\") && !winTrav.includes(".."));

  assert.equal(fn(""), "case-order.json");
  assert.equal(fn("///...\\\\\\"), "case-order.json");
  assert.equal(runCode(h, "evidenceFilename(null)"), "case-order.json");
  assert.equal(runCode(h, "evidenceFilename(undefined)"), "case-order.json");

  const longNonHex = "xyz!".repeat(40);
  const safeLong = fn(longNonHex);
  assert.match(safeLong, /^case-[0-9a-zA-Z_-]{1,64}\.json$/);
  assert.equal(safeLong.length, "case-".length + 64 + ".json".length);
}

async function testFullOrderNodeFallback() {
  const hNoNode = makeHarness({sellerSide: false, withNode: false});
  const val = runCode(hNoNode, `fullOrderNode(${JSON.stringify(ORDER_A)})`);
  assert.equal(val, ORDER_A, "without Node global, fullOrderNode falls back to plain string");

  const hNode = makeHarness({sellerSide: false, withNode: true});
  const node = runCode(hNode, `fullOrderNode(${JSON.stringify(ORDER_A)})`);
  assert.equal(node.tagName, "CODE");
  assert.equal(node.className, "case-order-id");
  assert.equal(node.textContent, ORDER_A);
  assert.equal(node.style.overflowWrap, "anywhere");
  assert.equal(node.style.wordBreak, "break-all");
  assert.equal(node.style.whiteSpace, "normal");
}

async function testFullOrderInAllThreePlaces() {
  for (const sellerSide of [false, true]) {
    const h = makeHarness({sellerSide});
    const box = new Element("div", h.doc);
    box.id = "case-box";
    h.main.append(box);
    if (sellerSide) runCode(h, `shownCase = ${JSON.stringify(ORDER_A)};`);

    // 1. Detail panel shows full 66-char order ID
    h.byId["case-box"] = box;
    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    const detailCodes = getOrderCodes(box);
    assert.equal(detailCodes.length, 1, `${sellerSide ? "seller" : "buyer"} detail panel must contain 1 full order code`);
    const idNode = detailCodes[0];
    assert.equal(idNode.textContent, ORDER_A);
    assert.equal(idNode.style.overflowWrap, "anywhere");
    assert.equal(idNode.style.wordBreak, "break-all");
    assert.equal(idNode.style.whiteSpace, "normal");
    assert.ok(!box.allText.includes(ORDER_A.slice(0, 6) + "…" + ORDER_A.slice(-4)), "detail panel must not truncate order id");

    // 2. Confirmation modal (enterCase) shows full 66-char order ID
    const action = sellerSide ? "appeal" : "answer";
    const enterPromise = runCode(h, `enterCase(${JSON.stringify(ORDER_A)}, ${JSON.stringify(action)}, {answer: true})`);
    await flush();
    const enterDialog = h.doc._openDialog;
    assert.ok(enterDialog, "enterCase must open dialog");
    const enterCodes = getOrderCodes(enterDialog);
    assert.equal(enterCodes.length, 1);
    assert.equal(enterCodes[0].textContent, ORDER_A);
    assert.ok(!enterDialog.allText.includes("…"), "enterCase dialog must not truncate order id");
    // Cancel releases cleanly
    findButton(enterDialog, "返回，不操作").click();
    assert.equal(await enterPromise, false);

    // 3. Export modal (saveFiles) shows full 66-char order ID and downloads full-ID filename
    const savePromise = runCode(h, `saveFiles(${JSON.stringify(ORDER_A)})`);
    await flush();
    const saveDialog = h.doc._openDialog;
    assert.ok(saveDialog, "saveFiles must open dialog");
    const saveCodes = getOrderCodes(saveDialog);
    assert.equal(saveCodes.length, 1);
    assert.equal(saveCodes[0].textContent, ORDER_A);
    const saveCheck = saveDialog.querySelector("input");
    saveCheck.checked = true;
    saveCheck.dispatch("change");
    const saveBtn = findButton(saveDialog, "保存文件");
    assert.equal(saveBtn.disabled, false);
    saveBtn.click();
    await savePromise;
    assert.equal(h.downloads.length, 1);
    assert.equal(h.downloads[0].download, "case-" + ORDER_A.slice(2).toLowerCase() + ".json");

    // Export colliding ORDER_B must produce a distinct filename
    const saveB = runCode(h, `saveFiles(${JSON.stringify(ORDER_B)})`);
    await flush();
    const dlgB = h.doc._openDialog;
    assert.equal(getOrderCodes(dlgB)[0].textContent, ORDER_B);
    const chkB = dlgB.querySelector("input");
    chkB.checked = true;
    chkB.dispatch("change");
    findButton(dlgB, "保存文件").click();
    await saveB;
    assert.equal(h.downloads.length, 2);
    assert.equal(h.downloads[1].download, "case-" + ORDER_B.slice(2).toLowerCase() + ".json");
    assert.notEqual(h.downloads[0].download, h.downloads[1].download);

    // A response for a different order, even one with the same abbreviated id, must never be shown or saved.
    h.views.set(ORDER_A, makeCaseView(ORDER_B, {side: sellerSide ? "seller" : "buyer"}));
    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    assert.match(box.allText, /与本单不符/);
    assert.ok(!box.allText.includes(ORDER_B));
    for (const payload of [{order: ORDER_B, files: [{order: ORDER_B}]}, {order: ORDER_A, files: [{order: ORDER_B}]}]) {
      runCode(h, `caseApi.files = async () => (${JSON.stringify(payload)})`);
      const saving = runCode(h, `saveFiles(${JSON.stringify(ORDER_A)})`);
      await flush();
      const dialog = h.doc._openDialog, tick = dialog.querySelector("input");
      tick.checked = true;
      tick.dispatch("change");
      findButton(dialog, "保存文件").click();
      await assert.rejects(saving, /与本单不符/);
      assert.equal(h.downloads.length, 2);
    }
  }
}

async function testBuyerFocusPreservation() {
  // Case 1: Real button() click -> confirm dialog -> action disappears -> focus moves to h3 (tabIndex=-1)
  {
    const h = makeHarness({sellerSide: false});
    const box = new Element("div", h.doc);
    box.id = "case-box";
    h.main.append(box);
    h.byId["case-box"] = box;

    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    const actBtn = findButton(box, "登记我的说明");
    assert.ok(actBtn, "buyer action button should exist");
    actBtn.focus();
    assert.equal(h.doc.activeElement, actBtn);

    // Click triggers enterCase(), sets pressed = actBtn, disables actBtn
    actBtn.click();
    // Simulate browser dropping focus from disabled button / closing dialog to body
    h.doc.activeElement = h.doc.body;
    await flush();

    const dlg = h.doc._openDialog;
    assert.ok(dlg, "dialog must be open");
    const textarea = dlg.querySelector("textarea");
    textarea.value = "my fictional statement";
    textarea.dispatch("input");
    const checks = dlg.querySelectorAll("input");
    // Extra checkbox unchecked, agree checkbox checked
    checks[checks.length - 1].checked = true;
    checks[checks.length - 1].dispatch("change");
    // Update mock view so post-confirm showCase removes the "answer" button
    h.views.set(ORDER_A, makeCaseView(ORDER_A, {side: "buyer", action: null, status: "answered"}));
    findButton(dlg, "登记说明").click();
    await flush();

    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, false, "with_answer must match unchecked extra box");
    h.posts[0].resolve({status: 200, body: {already: false}});
    await flush(12);

    const heading = box.querySelector("h3");
    assert.ok(heading, "h3 must exist after redraw");
    assert.equal(heading.tabIndex, -1, "h3 must get tabIndex=-1 when receiving fallback focus");
    assert.equal(h.doc.activeElement, heading, "focus must land on h3, not document.body");
  }

  // Case 2: activeElement inside root when button disappears -> focuses h3
  {
    const h = makeHarness({sellerSide: false});
    const box = new Element("div", h.doc);
    box.id = "case-box";
    h.main.append(box);
    h.byId["case-box"] = box;

    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    const actBtn = findButton(box, "登记我的说明");
    actBtn.focus();
    assert.equal(h.doc.activeElement, actBtn);

    h.views.set(ORDER_A, makeCaseView(ORDER_A, {side: "buyer", action: null, status: "answered"}));
    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    const heading = box.querySelector("h3");
    assert.equal(heading.tabIndex, -1);
    assert.equal(h.doc.activeElement, heading);
  }

  // Case 3: pressed inside root with activeElement === body AND button stays -> keeps matched button focused
  {
    const h = makeHarness({sellerSide: false});
    const box = new Element("div", h.doc);
    box.id = "case-box";
    h.main.append(box);
    h.byId["case-box"] = box;

    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    const exportBtn = findButton(box, "导出证据文件");
    assert.ok(exportBtn);
    h.doc.activeElement = h.doc.body;
    h.sandbox.__mockPressed = exportBtn;
    runCode(h, "pressed = globalThis.__mockPressed;");

    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    const newExportBtn = findButton(box, "导出证据文件");
    assert.ok(newExportBtn);
    assert.notEqual(newExportBtn, exportBtn, "DOM was rebuilt");
    assert.equal(h.doc.activeElement, newExportBtn, "redraw() must keep matched button focused");
  }

  // Case 4: Non-stealing — focus moves outside root while showCase awaits caseApi.view -> must NOT steal focus
  {
    const h = makeHarness({sellerSide: false, deferredView: true});
    const box = new Element("div", h.doc);
    box.id = "case-box";
    h.main.append(box);
    h.byId["case-box"] = box;

    const first = runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    await flush();
    h.viewCalls[0].resolve(makeCaseView(ORDER_A, {side: "buyer", action: "answer"}));
    await first;

    const actBtn = findButton(box, "登记我的说明");
    h.sandbox.__mockPressed = actBtn;
    runCode(h, "pressed = globalThis.__mockPressed;");
    h.doc.activeElement = h.doc.body;

    const refresh = runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    await flush();
    // User moves focus to outside control BEFORE async view resolves
    h.outsideBtn.focus();
    assert.equal(h.doc.activeElement, h.outsideBtn);

    h.viewCalls[1].resolve(makeCaseView(ORDER_A, {side: "buyer", action: null, status: "answered"}));
    await refresh;
    assert.equal(h.doc.activeElement, h.outsideBtn, "showCase must NOT steal focus moved outside root");
  }
}

async function testInvariantsPreserved() {
  // caseInFlight blocks duplicate POSTs, cancel releases guard, with_answer=true maps accurately
  {
    const h = makeHarness({sellerSide: false});
    const box = new Element("div", h.doc);
    box.id = "case-box";
    h.main.append(box);
    h.byId["case-box"] = box;
    await runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);

    const p1 = runCode(h, `enterCase(${JSON.stringify(ORDER_A)}, "answer", {answer: true})`);
    const p2 = runCode(h, `enterCase(${JSON.stringify(ORDER_A)}, "answer", {answer: true})`);
    assert.equal(await p2, false, "duplicate in-flight enterCase must return false immediately");
    await flush();

    const dlg = h.doc._openDialog;
    dlg.querySelector("textarea").value = "with answer text";
    dlg.querySelector("textarea").dispatch("input");
    const checks = dlg.querySelectorAll("input");
    checks[0].checked = true; // extra (with_answer)
    checks[0].dispatch("change");
    checks[1].checked = true; // agree
    checks[1].dispatch("change");
    findButton(dlg, "登记说明").click();
    await flush();
    assert.equal(h.posts.length, 1);
    assert.equal(h.posts[0].body.with_answer, true, "with_answer must match checked extra box");
    h.posts[0].resolve({status: 200, body: {already: false}});
    assert.equal(await p1, true);
  }

  // caseViewSeq drops stale out-of-order responses when switching A -> B
  {
    const h = makeHarness({sellerSide: false, deferredView: true});
    const box = new Element("div", h.doc);
    box.id = "case-box";
    h.main.append(box);
    h.byId["case-box"] = box;

    const pA = runCode(h, `showCase({order: ${JSON.stringify(ORDER_A)}}, document.getElementById("case-box"))`);
    const pB = runCode(h, `showCase({order: ${JSON.stringify(ORDER_B)}}, document.getElementById("case-box"))`);
    await flush();
    assert.equal(h.viewCalls.length, 2);

    // Resolve B first, then stale A
    h.viewCalls[1].resolve(makeCaseView(ORDER_B, {side: "buyer", action: "answer"}));
    await pB;
    assert.equal(getOrderCodes(box)[0].textContent, ORDER_B);

    h.viewCalls[0].resolve(makeCaseView(ORDER_A, {side: "buyer", action: "answer"}));
    await pA;
    assert.equal(getOrderCodes(box)[0].textContent, ORDER_B, "stale A response must not overwrite B");
  }
}

async function main() {
  await testEvidenceFilename();
  await testFullOrderNodeFallback();
  await testFullOrderInAllThreePlaces();
  await testBuyerFocusPreservation();
  await testInvariantsPreserved();
  console.log("case_order_identity_vm: PASS");
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
