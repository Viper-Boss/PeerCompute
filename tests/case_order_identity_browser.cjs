// Real loopback Chromium test for case.js full order ID wrapping, full-ID export filenames,
// and buyer post-confirm focus preservation (AG106).
// Zero real signing, zero external requests; all API routes are intercepted locally with fictional payloads.
// Exit code 78 with exact stderr line OPTIONAL_DEP_MISSING:playwright|chromium signals optional dep absence only.
"use strict";

function isPlaywrightMissing(err) {
  if (!err || err.code !== "MODULE_NOT_FOUND") return false;
  const msg = String(err.message || "");
  return /^Cannot find module ['"]playwright['"](?:\r?\n|$)/.test(msg);
}

function isChromiumMissing(err) {
  const msg = String((err && err.message) || "");
  return /Executable doesn't exist/i.test(msg);
}

let playwright;
try {
  playwright = require("playwright");
} catch (err) {
  if (isPlaywrightMissing(err)) {
    process.stderr.write("OPTIONAL_DEP_MISSING:playwright\n");
    process.exit(78);
  }
  throw err;
}

const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

const {chromium} = playwright;
const WEB_DIR = process.argv[2] || path.resolve(__dirname, "..", "src", "peercompute", "web");
const TEST_KEY = "test-case-order-identity-key";

const ORDER_A = "0x11112222" + "a".repeat(52) + "9999";
const ORDER_B = "0x11112222" + "b".repeat(52) + "9999";
assert.equal(ORDER_A.length, 66);
assert.equal(ORDER_B.length, 66);
assert.equal(ORDER_A.slice(0, 10), ORDER_B.slice(0, 10));
assert.equal(ORDER_A.slice(-4), ORDER_B.slice(-4));

const EXPECTED_FILE_A = "case-" + ORDER_A.slice(2).toLowerCase() + ".json";
const EXPECTED_FILE_B = "case-" + ORDER_B.slice(2).toLowerCase() + ".json";

const SECURITY_HEADERS = {
  "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; " +
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
  "x-content-type-options": "nosniff",
  "x-frame-options": "DENY",
  "referrer-policy": "no-referrer",
  "cache-control": "no-store",
  "cross-origin-resource-policy": "same-origin",
};

const STATIC_FILES = {
  "/console": ["console.html", "text/html; charset=utf-8"],
  "/hall": ["hall.html", "text/html; charset=utf-8"],
  "/static/ui.css": ["ui.css", "text/css; charset=utf-8"],
  "/static/ui.js": ["ui.js", "text/javascript; charset=utf-8"],
  "/static/case.js": ["case.js", "text/javascript; charset=utf-8"],
  "/static/console.js": ["console.js", "text/javascript; charset=utf-8"],
  "/static/fees.js": ["fees.js", "text/javascript; charset=utf-8"],
  "/static/checks.js": ["checks.js", "text/javascript; charset=utf-8"],
  "/static/limit.js": ["limit.js", "text/javascript; charset=utf-8"],
  "/static/payment.js": ["payment.js", "text/javascript; charset=utf-8"],
  "/static/stream.js": ["stream.js", "text/javascript; charset=utf-8"],
  "/static/orders.js": ["orders.js", "text/javascript; charset=utf-8"],
  "/static/market.js": ["market.js", "text/javascript; charset=utf-8"],
  "/static/hall.js": ["hall.js", "text/javascript; charset=utf-8"],
  "/static/wallet.js": ["wallet.js", "text/javascript; charset=utf-8"],
};

function makeSellerState() {
  return {
    status: {
      seller: "0x0000000000000000000000000000000000000042",
      balance: "50000000",
      paused: false,
      quotes: {open: true, reason: "open"},
      recovery: {checked: true, waiting: {}},
      capacity: {inference: {used: 0, limit: 4, reserved: 0, free: 4}, open_orders: {used: 0, limit: 10}},
      fleet: null,
      idle: {open: true, reasons: []},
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
      idle: {
        enabled: true,
        allowed: true,
        min_idle_seconds: 60,
        settle_seconds: 10,
        min_vram_gb: 8,
        max_power_w: 150,
        max_temperature_c: 75,
        hours: ["22:00-08:00"],
      },
      limits: {max_loss: null, now: {fixed: {seller: "250000", fits: true, smallest_fits: true}}},
      listings: [{name: "chat", state: "active", revision: 1, up_to_date: true, expires_at: 1767312000}],
      orders: [],
      income: {
        block: 100,
        as_of: 1767225700,
        earned: {orders: 1, rejected: 0, refunded: 0, net: "100000", last_day: "10000", fee: "1000", kept: "0"},
        waiting: {orders: 0, net: "0", claim_from: null},
        working: {orders: 0, at_most: "0"},
      },
    },
  };
}

function makeCaseView(order, {
  side = "seller",
  action = side === "seller" ? "appeal" : "answer",
  status = "no appeal",
  timeline = [],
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
    sending: false,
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

function makeBuyerOrder(order, model) {
  return {
    order,
    model,
    seller: "0x0000000000000000000000000000000000000042",
    amount: "1000000",
    state: "Rejected",
    phase: null,
    answer: null,
    actions: [],
    times: {locked: 1767225500, delivered: 1767225550, review_by: 1767229150, closed: 1767225600},
    outcomes: {
      confirm: {back: "0", seller: "990000", fee: "10000"},
      reject: {back: "500000", seller: "495000", fee: "5000"},
      refund: {back: "1000000", seller: "0", fee: "0"},
    },
    payment: null,
    deliver_in: 0,
    review_in: 0,
  };
}

async function startServer() {
  const server = http.createServer((req, res) => {
    const reqUrl = new URL(req.url, "http://127.0.0.1");
    if (Object.prototype.hasOwnProperty.call(STATIC_FILES, reqUrl.pathname)) {
      const [file, contentType] = STATIC_FILES[reqUrl.pathname];
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": contentType});
      res.end(fs.readFileSync(path.join(WEB_DIR, file)));
      return;
    }
    if (req.headers["x-peercompute-key"] !== TEST_KEY) {
      res.writeHead(401, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({error: "unauthorized", message: "missing key"}));
      return;
    }
    res.writeHead(404, {...SECURITY_HEADERS, "content-type": "application/json"});
    res.end(JSON.stringify({error: "not_found", message: reqUrl.pathname}));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const {port} = server.address();
  return {
    baseUrl: `http://127.0.0.1:${port}`,
    close: () => new Promise(resolve => server.close(resolve)),
  };
}

async function settle(route, status, body) {
  await route.fulfill({status, contentType: "application/json", body: JSON.stringify(body)});
}

async function measureNoOverflow(page, label, {inDialog = false} = {}) {
  const metrics = await page.evaluate(isDialog => {
    const vw = window.innerWidth;
    const docScrollW = document.documentElement.scrollWidth;
    const target = isDialog ? document.querySelector("dialog") : document.querySelector(".case");
    const tRect = target.getBoundingClientRect();
    const code = target.querySelector("code.case-order-id");
    const cRect = code.getBoundingClientRect();
    const btns = [...target.querySelectorAll("button")].map(b => {
      const r = b.getBoundingClientRect();
      return {text: b.textContent, left: r.left, right: r.right, width: r.width, height: r.height};
    });
    return {
      vw,
      docScrollW,
      targetScrollW: target.scrollWidth,
      targetClientW: target.clientWidth,
      targetRight: tRect.right,
      codeText: code.textContent,
      codeRight: cRect.right,
      codeLeft: cRect.left,
      btns,
    };
  }, inDialog);

  assert.ok(
    metrics.docScrollW <= metrics.vw,
    `${label}: document overflow scrollWidth=${metrics.docScrollW} > innerWidth=${metrics.vw}`
  );
  assert.ok(
    metrics.targetScrollW <= metrics.targetClientW,
    `${label}: container overflow scrollWidth=${metrics.targetScrollW} > clientWidth=${metrics.targetClientW}`
  );
  assert.ok(
    metrics.codeRight <= metrics.targetRight + 1,
    `${label}: code overflows container codeRight=${metrics.codeRight} > targetRight=${metrics.targetRight}`
  );
  assert.ok(
    metrics.codeRight <= metrics.vw + 1,
    `${label}: code overflows viewport codeRight=${metrics.codeRight} > vw=${metrics.vw}`
  );
  for (const b of metrics.btns) {
    assert.ok(b.width > 0 && b.height > 0, `${label}: button "${b.text}" not visible`);
    assert.ok(b.left >= -1 && b.right <= metrics.vw + 1, `${label}: button "${b.text}" clipped horizontally`);
  }
  return {
    vw: metrics.vw,
    docScrollW: metrics.docScrollW,
    targetScrollW: metrics.targetScrollW,
    targetClientW: metrics.targetClientW,
  };
}

async function readDownloadJson(download) {
  const filePath = await download.path();
  return JSON.parse(fs.readFileSync(filePath, "utf8"));
}

async function runSellerViewport(browser, baseUrl, viewport, seen, report) {
  const label = `seller-${viewport.width}x${viewport.height}`;
  const context = await browser.newContext({
    viewport,
    locale: "zh-CN",
    reducedMotion: "reduce",
    acceptDownloads: true,
  });
  const page = await context.newPage();
  page.on("pageerror", e => seen.push(`${label} pageerror: ${e.message}`));
  page.on("console", m => {
    if (m.type() === "error" && !/502|503|Failed to load resource|ERR_FAILED/.test(m.text())) {
      seen.push(`${label} console: ${m.text()}`);
    }
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
      seen.push(`${label} outside: ${r.url()}`);
    }
  });

  const casesPayload = makeCasesPayload([
    {order: ORDER_A, status: "no appeal", entries: []},
    {order: ORDER_B, status: "no appeal", entries: []},
  ]);
  const views = new Map([
    [ORDER_A, makeCaseView(ORDER_A, {side: "seller", action: "appeal", status: "no appeal"})],
    [ORDER_B, makeCaseView(ORDER_B, {side: "seller", action: "appeal", status: "no appeal"})],
  ]);
  const appealPosts = [];

  await page.route("**/api/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const p = url.pathname;
    if (p === "/api/status") return settle(route, 200, makeSellerState().status);
    if (p === "/api/owner") return settle(route, 200, makeSellerState().owner);
    if (p === "/api/cases") return settle(route, 200, casesPayload);
    if (p === "/api/case") {
      const {order} = JSON.parse(req.postData() || "{}");
      return settle(route, 200, views.get(order));
    }
    if (p === "/api/case-evidence") {
      const body = JSON.parse(req.postData() || "{}");
      return settle(route, 200, {files: [{order: body.order, file: "receipt", with_answer: body.with_answer}]});
    }
    if (p === "/api/appeal") {
      const body = JSON.parse(req.postData() || "{}");
      appealPosts.push(body);
      return settle(route, 200, {already: false});
    }
    return settle(route, 404, {error: "not_found", message: p});
  });

  await page.goto(`${baseUrl}/console#key=${TEST_KEY}`);
  const casesSection = page.locator("#cases");
  await casesSection.locator("table tbody tr").first().waitFor({state: "visible"});

  // Open ORDER_A
  await casesSection.locator("table tbody tr").nth(0).getByRole("button", {name: "查看"}).click();
  await page.locator(".case code.case-order-id").waitFor({state: "visible"});
  assert.equal(await page.locator(".case code.case-order-id").textContent(), ORDER_A);
  report[`${label}-detail`] = await measureNoOverflow(page, `${label} detail A`);

  // Open confirmation modal, verify full ID + no overflow, cancel by button, reopen, cancel by Escape
  await page.locator(".case").getByRole("button", {name: "申诉"}).click();
  await page.locator("dialog code.case-order-id").waitFor({state: "visible"});
  assert.equal(await page.locator("dialog code.case-order-id").textContent(), ORDER_A);
  report[`${label}-confirm-dialog`] = await measureNoOverflow(page, `${label} confirm dialog A`, {inDialog: true});
  await page.locator("dialog").getByRole("button", {name: "返回，不操作"}).click();
  await page.locator("dialog").waitFor({state: "detached"});

  await page.locator(".case").getByRole("button", {name: "申诉"}).click();
  await page.locator("dialog").waitFor({state: "visible"});
  await page.keyboard.press("Escape");
  await page.locator("dialog").waitFor({state: "detached"});
  assert.equal(appealPosts.length, 0);

  // Export ORDER_A -> verify dialog full ID + no overflow + full-ID filename + payload
  await page.locator(".case").getByRole("button", {name: "导出证据文件"}).click();
  await page.locator("dialog code.case-order-id").waitFor({state: "visible"});
  assert.equal(await page.locator("dialog code.case-order-id").textContent(), ORDER_A);
  report[`${label}-export-dialog`] = await measureNoOverflow(page, `${label} export dialog A`, {inDialog: true});
  await page.locator("dialog input[type='checkbox']").check();
  const [dlA] = await Promise.all([
    page.waitForEvent("download"),
    page.locator("dialog").getByRole("button", {name: "保存文件"}).click(),
  ]);
  assert.equal(dlA.suggestedFilename(), EXPECTED_FILE_A);
  const payloadA = await readDownloadJson(dlA);
  assert.equal(payloadA[0].order, ORDER_A);

  // Switch to ORDER_B -> verify exact ID swap + distinct export filename & payload
  await casesSection.locator("table tbody tr").nth(1).getByRole("button", {name: "查看"}).click();
  await page.waitForFunction(expected => {
    const c = document.querySelector(".case code.case-order-id");
    return c && c.textContent === expected;
  }, ORDER_B);
  await page.locator(".case").getByRole("button", {name: "导出证据文件"}).click();
  await page.locator("dialog code.case-order-id").waitFor({state: "visible"});
  assert.equal(await page.locator("dialog code.case-order-id").textContent(), ORDER_B);
  await page.locator("dialog input[type='checkbox']").check();
  const [dlB] = await Promise.all([
    page.waitForEvent("download"),
    page.locator("dialog").getByRole("button", {name: "保存文件"}).click(),
  ]);
  assert.equal(dlB.suggestedFilename(), EXPECTED_FILE_B);
  assert.notEqual(dlA.suggestedFilename(), dlB.suggestedFilename());
  const payloadB = await readDownloadJson(dlB);
  assert.equal(payloadB[0].order, ORDER_B);

  await context.close();
}

async function runBuyerViewport(browser, baseUrl, viewport, seen, report) {
  const label = `buyer-${viewport.width}x${viewport.height}`;
  const context = await browser.newContext({
    viewport,
    locale: "zh-CN",
    reducedMotion: "reduce",
    acceptDownloads: true,
  });
  const page = await context.newPage();
  page.on("pageerror", e => seen.push(`${label} pageerror: ${e.message}`));
  page.on("console", m => {
    if (m.type() === "error" && !/502|503|Failed to load resource|ERR_FAILED/.test(m.text())) {
      seen.push(`${label} console: ${m.text()}`);
    }
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
      seen.push(`${label} outside: ${r.url()}`);
    }
  });

  const views = new Map([
    [ORDER_A, makeCaseView(ORDER_A, {side: "buyer", action: "answer", status: "appealed"})],
    [ORDER_B, makeCaseView(ORDER_B, {side: "buyer", action: "answer", status: "appealed"})],
  ]);
  const disputePosts = [];
  let delayNextView = false;
  let releaseDelayedView = null;
  let delayedViewStarted = null;

  await page.route("**/api/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const p = url.pathname;
    if (p === "/api/state") {
      return settle(route, 200, {
        wallet: "0x0000000000000000000000000000000000000001",
        balance: "10000000",
        eth: "1000000000000000000",
        allowance: "0",
        chain: 31337,
        ready: true,
        local_demo: true,
      });
    }
    if (p === "/api/orders") {
      return settle(route, 200, {
        orders: [
          makeBuyerOrder(ORDER_A, "model-a"),
          makeBuyerOrder(ORDER_B, "model-b"),
        ],
        total: 2,
        allowances: [],
      });
    }
    if (p === "/api/streams") return settle(route, 200, {streams: [], used: {held: "0", spent: "0"}});
    const caseMatch = p.match(/^\/api\/orders\/(0x[0-9a-fA-F]+)\/case$/);
    if (caseMatch) {
      if (delayNextView) {
        delayNextView = false;
        if (delayedViewStarted) delayedViewStarted();
        await new Promise(resolve => { releaseDelayedView = resolve; });
      }
      return settle(route, 200, views.get(caseMatch[1]));
    }
    const evMatch = p.match(/^\/api\/orders\/(0x[0-9a-fA-F]+)\/case\/evidence$/);
    if (evMatch) {
      const body = JSON.parse(req.postData() || "{}");
      return settle(route, 200, {files: [{order: evMatch[1], file: "confirmation", with_answer: body.with_answer}]});
    }
    const dispMatch = p.match(/^\/api\/orders\/(0x[0-9a-fA-F]+)\/dispute$/);
    if (dispMatch) {
      const body = JSON.parse(req.postData() || "{}");
      disputePosts.push({order: dispMatch[1], body});
      views.set(dispMatch[1], makeCaseView(dispMatch[1], {side: "buyer", action: null, status: "answered"}));
      return settle(route, 200, {already: false});
    }
    return settle(route, 404, {error: "not_found", message: p});
  });

  await page.goto(`${baseUrl}/hall#key=${TEST_KEY}`);
  await page.getByRole("tab", {name: "我的订单"}).click();

  const cardA = page.locator(`#order-${ORDER_A}`);
  const cardB = page.locator(`#order-${ORDER_B}`);
  await cardA.waitFor({state: "visible"});
  // Expand ORDER_B if collapsed (closed orders beyond the first start folded)
  const expandB = cardB.getByRole("button", {name: /^展开/});
  if (await expandB.count()) await expandB.click();

  // Open case panels for A and B
  await cardA.getByRole("button", {name: "争议中心"}).click();
  await cardA.locator(".case code.case-order-id").waitFor({state: "visible"});
  assert.equal(await cardA.locator(".case code.case-order-id").textContent(), ORDER_A);
  report[`${label}-detail`] = await measureNoOverflow(page, `${label} detail A`);

  await cardB.getByRole("button", {name: "争议中心"}).click();
  await cardB.locator(".case code.case-order-id").waitFor({state: "visible"});
  assert.equal(await cardB.locator(".case code.case-order-id").textContent(), ORDER_B);

  // Verify export modal & distinct full-ID downloads for A and B
  await cardA.locator(".case").getByRole("button", {name: "导出证据文件"}).click();
  await page.locator("dialog code.case-order-id").waitFor({state: "visible"});
  assert.equal(await page.locator("dialog code.case-order-id").textContent(), ORDER_A);
  report[`${label}-export-dialog`] = await measureNoOverflow(page, `${label} export dialog A`, {inDialog: true});
  await page.locator("dialog input[type='checkbox']").check();
  const [dlA] = await Promise.all([
    page.waitForEvent("download"),
    page.locator("dialog").getByRole("button", {name: "保存文件"}).click(),
  ]);
  assert.equal(dlA.suggestedFilename(), EXPECTED_FILE_A);
  assert.equal((await readDownloadJson(dlA))[0].order, ORDER_A);

  await cardB.locator(".case").getByRole("button", {name: "导出证据文件"}).click();
  await page.locator("dialog code.case-order-id").waitFor({state: "visible"});
  assert.equal(await page.locator("dialog code.case-order-id").textContent(), ORDER_B);
  await page.locator("dialog input[type='checkbox']").check();
  const [dlB] = await Promise.all([
    page.waitForEvent("download"),
    page.locator("dialog").getByRole("button", {name: "保存文件"}).click(),
  ]);
  assert.equal(dlB.suggestedFilename(), EXPECTED_FILE_B);
  assert.notEqual(dlA.suggestedFilename(), dlB.suggestedFilename());
  assert.equal((await readDownloadJson(dlB))[0].order, ORDER_B);

  // Verify confirm dialog overflow + keyboard confirm focus preservation (NOT dropped to BODY)
  const answerBtnA = cardA.locator(".case").getByRole("button", {name: "登记我的说明"});
  await answerBtnA.focus();
  await page.keyboard.press("Enter");
  await page.locator("dialog code.case-order-id").waitFor({state: "visible"});
  assert.equal(await page.locator("dialog code.case-order-id").textContent(), ORDER_A);
  report[`${label}-confirm-dialog`] = await measureNoOverflow(page, `${label} confirm dialog A`, {inDialog: true});

  await page.locator("dialog textarea").fill("buyer statement A");
  const checksA = page.locator("dialog input[type='checkbox']");
  // Check extra box (with_answer=true) and agree box
  await checksA.nth(0).check();
  await checksA.nth(1).check();
  await page.locator("dialog").getByRole("button", {name: "登记说明"}).focus();
  await page.keyboard.press("Enter");
  await page.locator("dialog").waitFor({state: "detached"});

  // Wait for post-confirm showCase redraw to remove "登记我的说明"
  await cardA.locator(".case").getByRole("button", {name: "登记我的说明"}).waitFor({state: "detached"});
  const focusAfterConfirm = await page.evaluate(orderId => {
    const active = document.activeElement;
    const box = document.querySelector("#order-" + orderId + " .case");
    return {
      tag: active ? active.tagName : null,
      insideCase: Boolean(box && active && box.contains(active)),
      isBody: active === document.body,
      tabIndex: active ? active.tabIndex : null,
    };
  }, ORDER_A);
  assert.equal(focusAfterConfirm.isBody, false, `${label}: focus dropped to BODY after buyer confirm`);
  assert.equal(focusAfterConfirm.insideCase, true, `${label}: focus must remain inside .case after buyer confirm`);
  report[`${label}-focus-after-confirm`] = focusAfterConfirm;
  assert.equal(disputePosts.length, 1);
  assert.equal(disputePosts[0].order, ORDER_A);
  assert.equal(disputePosts[0].body.with_answer, true);

  // Verify non-stealing when focus moves outside .case while delayed GET is in flight on ORDER_B
  const viewStartedPromise = new Promise(resolve => { delayedViewStarted = resolve; });
  delayNextView = true;
  const answerBtnB = cardB.locator(".case").getByRole("button", {name: "登记我的说明"});
  await answerBtnB.focus();
  await page.keyboard.press("Enter");
  await page.locator("dialog").waitFor({state: "visible"});
  await page.locator("dialog textarea").fill("buyer statement B");
  const checksB = page.locator("dialog input[type='checkbox']");
  // Leave extra unchecked (with_answer=false), check agree
  await checksB.nth(1).check();
  await page.locator("dialog").getByRole("button", {name: "登记说明"}).click();
  await viewStartedPromise;

  // Move focus outside ORDER_B's .case while showCase's GET is still pending
  const outsideTab = page.locator("#tab-orders");
  await outsideTab.focus();
  assert.equal(await page.evaluate(() => document.activeElement && document.activeElement.id), "tab-orders");
  releaseDelayedView();
  await cardB.locator(".case").getByRole("button", {name: "登记我的说明"}).waitFor({state: "detached"});
  const focusAfterDelayed = await page.evaluate(() => document.activeElement && document.activeElement.id);
  assert.equal(focusAfterDelayed, "tab-orders", `${label}: delayed showCase must NOT steal external focus`);
  report[`${label}-external-focus-kept`] = focusAfterDelayed;
  assert.equal(disputePosts.length, 2);
  assert.equal(disputePosts[1].order, ORDER_B);
  assert.equal(disputePosts[1].body.with_answer, false);

  await context.close();
}

async function main() {
  let browser;
  try {
    browser = await chromium.launch({headless: true});
  } catch (err) {
    if (isChromiumMissing(err)) {
      process.stderr.write("OPTIONAL_DEP_MISSING:chromium\n");
      process.exit(78);
    }
    throw err;
  }

  const server = await startServer();
  const seen = [];
  const report = {};
  try {
    for (const vp of [{width: 390, height: 844}, {width: 1280, height: 900}]) {
      await runSellerViewport(browser, server.baseUrl, vp, seen, report);
      await runBuyerViewport(browser, server.baseUrl, vp, seen, report);
    }
  } finally {
    await browser.close();
    await server.close();
  }
  assert.deepEqual(seen, [], "unexpected browser errors or external requests:\n" + seen.join("\n"));
  console.log("case_order_identity_browser: PASS " + JSON.stringify(report));
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
