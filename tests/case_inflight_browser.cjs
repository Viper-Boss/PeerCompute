// Real loopback Chromium test for per-(order, entry) in-flight duplicate-POST guard in case.js (AG92).
// Zero real signing, zero external requests; all mutation POSTs are intercepted locally with fictional payloads.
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
const TEST_KEY = "test-case-inflight-key";

const ORDER_A = "0x" + "a".repeat(64);
const ORDER_B = "0x" + "b".repeat(64);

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

async function waitForCount(arr, target, label) {
  const deadline = Date.now() + 5000;
  while (arr.length < target) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${target} ${label} (got ${arr.length})`);
    await new Promise(r => setTimeout(r, 15));
  }
}

async function settle(route, status, body) {
  await route.fulfill({status, contentType: "application/json", body: JSON.stringify(body)});
}

async function fillAndConfirmDialog(page, text, {checkExtra = false} = {}) {
  const dialog = page.locator("dialog");
  await dialog.waitFor({state: "visible"});
  await dialog.locator("textarea").fill(text);
  const checks = dialog.locator('input[type="checkbox"]');
  const count = await checks.count();
  if (checkExtra && count === 2) await checks.nth(0).check();
  await checks.nth(count - 1).check();
  await dialog.locator("button.do, button.danger").click();
}

async function testSellerSide(browser, baseUrl, seen) {
  const context = await browser.newContext({
    viewport: {width: 1280, height: 900},
    locale: "zh-CN",
    reducedMotion: "reduce",
  });
  const page = await context.newPage();
  page.on("pageerror", e => seen.push("seller pageerror: " + e.message));
  page.on("console", m => {
    if (m.type() === "error" && !/502|503|Failed to load resource|ERR_FAILED/.test(m.text())) {
      seen.push("seller console: " + m.text());
    }
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
      seen.push("seller outside: " + r.url());
    }
  });

  let casesPayload = makeCasesPayload([
    {order: ORDER_A, status: "no appeal", entries: []},
    {order: ORDER_B, status: "appealed", entries: [{entry: "appeal"}]},
  ]);
  const views = new Map([
    [ORDER_A, makeCaseView(ORDER_A, {side: "seller", action: "appeal", status: "no appeal"})],
    [ORDER_B, makeCaseView(ORDER_B, {side: "seller", action: "appeal-withdrawal", status: "appealed"})],
  ]);
  const posts = [];

  await page.route("**/api/state", route => settle(route, 200, makeSellerState()));
  await page.route("**/api/cases", route => settle(route, 200, casesPayload));
  await page.route("**/api/case", route => {
    const body = JSON.parse(route.request().postData() || "{}");
    return settle(route, 200, views.get(body.order));
  });
  await page.route("**/api/appeal", route => {
    const body = JSON.parse(route.request().postData() || "{}");
    posts.push({route, url: route.request().url(), body});
  });

  await page.goto(`${baseUrl}/console#key=${TEST_KEY}`);
  await page.locator("#cases table").waitFor();

  // Open ORDER_A detail so both table row AND detail have "申诉" for (ORDER_A, "appeal").
  await page.locator("#cases tbody tr").nth(0).getByRole("button", {name: "查看"}).click();
  await page.locator(`#cases .case[data-order="${ORDER_A}"]`).waitFor();
  const keyA = JSON.stringify([ORDER_A, "appeal"]);
  const keyB = JSON.stringify([ORDER_B, "appeal-withdrawal"]);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).count(), 2);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyB}']`).count(), 1);

  // Cancel & Escape release guard cleanly.
  await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).click();
  await page.locator("dialog").waitFor({state: "visible"});
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).isDisabled(), true);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(1).isDisabled(), true);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyB}']`).nth(0).isDisabled(), false);
  await page.locator("dialog").getByRole("button", {name: "返回，不操作"}).click();
  await page.locator("dialog").waitFor({state: "detached"});
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).isDisabled(), false);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(1).isDisabled(), false);

  await page.locator(`#cases button[data-case-key='${keyA}']`).nth(1).click();
  await page.locator("dialog").waitFor({state: "visible"});
  await page.keyboard.press("Escape");
  await page.locator("dialog").waitFor({state: "detached"});
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).isDisabled(), false);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(1).isDisabled(), false);
  assert.equal(posts.length, 0);

  // 4c-i + 4c-ii + non-blocking different order + switch order while POST in flight
  await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).click();
  await fillAndConfirmDialog(page, "seller-appeal-A", {checkExtra: true});
  await waitForCount(posts, 1, "ORDER_A appeal POST");
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).isDisabled(), true);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(1).isDisabled(), true);

  // Try clicking detail button while POST is in flight (must stay blocked, no 2nd POST)
  await page.locator(`#cases button[data-case-key='${keyA}']`).nth(1).click({force: true});
  await page.waitForTimeout(50);
  assert.equal(posts.length, 1);

  // Trigger background loadCases() redraw while POST is in flight (4c-ii)
  await page.evaluate(() => loadCases());
  await page.waitForTimeout(80);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).count(), 2);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).isDisabled(), true);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(1).isDisabled(), true);

  // Switch detail view to ORDER_B while ORDER_A POST is in flight -> ORDER_B withdraw NOT blocked
  await page.locator("#cases tbody tr").nth(1).getByRole("button", {name: "查看"}).click();
  await page.locator(`#cases .case[data-order="${ORDER_B}"]`).waitFor();
  assert.equal(await page.locator(`#cases button[data-case-key='${keyB}']`).nth(0).isDisabled(), false);
  await page.locator(`#cases button[data-case-key='${keyB}']`).nth(0).click();
  await fillAndConfirmDialog(page, "seller-withdraw-B");
  await waitForCount(posts, 2, "ORDER_B appeal-withdrawal POST");

  // Verify payloads stay strictly pinned to each clicked order
  assert.deepEqual(posts[0].body, {
    order: ORDER_A,
    entry: "appeal",
    text: "seller-appeal-A",
    with_answer: true,
    agreed: true,
  });
  assert.deepEqual(posts[1].body, {
    order: ORDER_B,
    entry: "appeal-withdrawal",
    text: "seller-withdraw-B",
    with_answer: false,
    agreed: true,
  });

  // Resolve ORDER_B first, then test offline -> doubt (去核实) -> retry on ORDER_A
  await settle(posts[1].route, 200, {already: false});
  await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("已登记"));

  await posts[0].route.abort("failed");
  await page.locator(".doubt").waitFor();
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).isDisabled(), false);
  // Retrying before 去核实 must not send a duplicate POST
  await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).click();
  await fillAndConfirmDialog(page, "blocked-by-doubt");
  await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("去核实"));
  assert.equal(posts.length, 2);

  // Reconcile as not happened -> retry sends POST #3
  await page.locator(".doubt").getByRole("button", {name: "去核实"}).click();
  await page.locator(".doubt").waitFor({state: "detached"});
  await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).click();
  await fillAndConfirmDialog(page, "retry-after-doubt");
  await waitForCount(posts, 3, "retry POST after doubt reconciliation");
  casesPayload = makeCasesPayload([
    {order: ORDER_A, status: "appealed", entries: [{entry: "appeal"}]},
    {order: ORDER_B, status: "appeal withdrawn", entries: [{entry: "appeal"}, {entry: "appeal-withdrawal"}]},
  ]);
  views.set(ORDER_A, makeCaseView(ORDER_A, {side: "seller", action: "appeal-withdrawal", status: "appealed"}));
  await settle(posts[2].route, 200, {already: true});
  await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("没有重复登记"));

  // Narrow viewport usability (390x844)
  await page.setViewportSize({width: 390, height: 844});
  await page.waitForTimeout(80);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok(overflow <= 0, "seller narrow overflow: " + overflow + "px");
  const withdrawBtn = page.locator("#cases tbody tr").nth(0).getByRole("button", {name: "撤回申诉"});
  assert.equal(await withdrawBtn.isVisible(), true);
  await withdrawBtn.click();
  await page.locator("dialog").waitFor({state: "visible"});
  await page.locator("dialog").getByRole("button", {name: "返回，不操作"}).click();
  await page.locator("dialog").waitFor({state: "detached"});

  await context.close();
}

async function testBuyerSide(browser, baseUrl, seen) {
  const context = await browser.newContext({
    viewport: {width: 1280, height: 900},
    locale: "zh-CN",
    reducedMotion: "reduce",
  });
  const page = await context.newPage();
  page.on("pageerror", e => seen.push("buyer pageerror: " + e.message));
  page.on("console", m => {
    if (m.type() === "error" && !/502|503|Failed to load resource/.test(m.text())) {
      seen.push("buyer console: " + m.text());
    }
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
      seen.push("buyer outside: " + r.url());
    }
  });

  const posts = [];
  await page.route("**/api/state", route => settle(route, 200, {
    balance: "50000000",
    address: "0x0000000000000000000000000000000000000099",
    drafts: [],
  }));
  await page.route("**/api/own", route => settle(route, 200, {records: [], notes: []}));
  await page.route("**/api/pick", route => settle(route, 200, {rows: [], excluded: [], segments: [], as_of: 1767225600}));
  await page.route("**/api/streams", route => settle(route, 200, {streams: [], used: {held: "0", spent: "0"}}));
  await page.route("**/api/orders", route => settle(route, 200, {
    orders: [makeBuyerOrder(ORDER_A, "model-a"), makeBuyerOrder(ORDER_B, "model-b")],
    total: 2,
    allowances: [],
  }));
  await page.route("**/api/orders/*/case", route => {
    const match = route.request().url().match(/\/api\/orders\/(0x[0-9a-f]+)\/case$/);
    const order = match[1];
    return settle(route, 200, makeCaseView(order, {
      side: "buyer",
      action: order === ORDER_A ? "answer" : "rejection-withdrawal",
    }));
  });
  await page.route("**/api/orders/*/dispute", route => {
    const body = JSON.parse(route.request().postData() || "{}");
    posts.push({route, url: route.request().url(), body});
  });

  await page.goto(`${baseUrl}/hall#key=${TEST_KEY}`);
  await page.locator("#tab-orders").click();
  await page.locator(`#order-${ORDER_A}`).waitFor();
  await page.locator(`#order-${ORDER_B}`).getByRole("button", {name: /展开/}).click();
  await page.locator(`#order-${ORDER_A}`).getByRole("button", {name: "争议中心"}).click();
  await page.locator(`#order-${ORDER_B}`).getByRole("button", {name: "争议中心"}).click();
  await page.locator(`#order-${ORDER_A} .case`).waitFor();
  await page.locator(`#order-${ORDER_B} .case`).waitFor();

  const keyA = JSON.stringify([ORDER_A, "answer"]);
  const keyB = JSON.stringify([ORDER_B, "rejection-withdrawal"]);

  // Cancel & Escape release buyer guard
  await page.locator(`button[data-case-key='${keyA}']`).click();
  await page.locator("dialog").waitFor({state: "visible"});
  assert.equal(await page.locator(`button[data-case-key='${keyA}']`).isDisabled(), true);
  assert.equal(await page.locator(`button[data-case-key='${keyB}']`).isDisabled(), false);
  await page.keyboard.press("Escape");
  await page.locator("dialog").waitFor({state: "detached"});
  assert.equal(await page.locator(`button[data-case-key='${keyA}']`).isDisabled(), false);

  // 4c-iii: submit buyer answer on ORDER_A -> trigger loadOrders(true) redraw while POST in flight
  await page.locator(`button[data-case-key='${keyA}']`).click();
  await fillAndConfirmDialog(page, "buyer-answer-A", {checkExtra: false});
  await waitForCount(posts, 1, "buyer ORDER_A dispute POST");

  await page.evaluate(() => loadOrders(true));
  await page.waitForTimeout(100);
  assert.equal(await page.locator(`button[data-case-key='${keyA}']`).count(), 1);
  assert.equal(await page.locator(`button[data-case-key='${keyA}']`).isDisabled(), true);
  assert.equal(await page.locator(`button[data-case-key='${keyB}']`).isDisabled(), false);
  await page.locator(`button[data-case-key='${keyA}']`).click({force: true});
  await page.waitForTimeout(50);
  assert.equal(posts.length, 1);

  // Close ORDER_A card while POST is in flight -> payload remains pinned to ORDER_A
  await page.locator(`#order-${ORDER_A}`).getByRole("button", {name: "争议中心"}).click();
  assert.equal(new URL(posts[0].url).pathname, `/api/orders/${ORDER_A}/dispute`);
  assert.deepEqual(posts[0].body, {
    entry: "answer",
    text: "buyer-answer-A",
    with_answer: false,
    agreed: true,
  });
  await settle(posts[0].route, 200, {already: false});
  await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("已登记"));

  // Narrow viewport usability (390x844)
  await page.setViewportSize({width: 390, height: 844});
  await page.waitForTimeout(80);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok(overflow <= 0, "buyer narrow overflow: " + overflow + "px");
  assert.equal(await page.locator(`button[data-case-key='${keyB}']`).isVisible(), true);

  await context.close();
}

async function main() {
  let browser;
  try {
    browser = await chromium.launch();
  } catch (err) {
    if (isChromiumMissing(err)) {
      process.stderr.write("OPTIONAL_DEP_MISSING:chromium\n");
      process.exit(78);
    }
    throw err;
  }

  const server = await startServer();
  const seen = [];
  try {
    await testSellerSide(browser, server.baseUrl, seen);
    await testBuyerSide(browser, server.baseUrl, seen);
    assert.deepEqual(seen, [], "unexpected browser errors or requests: " + seen.join(" | "));
    console.log("ok: browser case.js inflight tests passed (4c-i, 4c-ii, 4c-iii, cancel/Escape, doubts, isolation, payload pinning, narrow)");
  } finally {
    await browser.close();
    await server.close();
  }
}

main().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
