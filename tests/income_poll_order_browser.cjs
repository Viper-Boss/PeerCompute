// Real loopback Chromium test for refresh() overlapping poll-order race and duplicate timer leak (AG81 / AG83).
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
const os = require("node:os");
const path = require("node:path");

const {chromium} = playwright;
const WEB_DIR = process.argv[2] || path.resolve(__dirname, "..", "src", "peercompute", "web");
const TEST_KEY = "test-console-key-poll-order";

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
  "/": ["console.html", "text/html; charset=utf-8"],
  "/static/ui.css": ["ui.css", "text/css; charset=utf-8"],
  "/static/ui.js": ["ui.js", "text/javascript; charset=utf-8"],
  "/static/case.js": ["case.js", "text/javascript; charset=utf-8"],
  "/static/console.js": ["console.js", "text/javascript; charset=utf-8"],
};

function makeIncome(block) {
  return {
    block,
    as_of: 1767225600 + block,
    earned: {orders: 1, rejected: 0, refunded: 0, net: String(block * 1000), last_day: String(block * 100), fee: "10", kept: "0"},
    waiting: {orders: 0, net: "0", claim_from: null},
    working: {orders: 0, at_most: "0"},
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
    if (reqUrl.pathname === "/api/cases") {
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({running: [], orders: [], total: 0}));
      return;
    }
    if (reqUrl.pathname === "/api/pause" && req.method === "POST") {
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({paused: true}));
      return;
    }
    if (reqUrl.pathname === "/api/price" && req.method === "POST") {
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({listings: [{name: "chat", updated: true}]}));
      return;
    }
    res.writeHead(404, {...SECURITY_HEADERS, "content-type": "application/json"});
    res.end(JSON.stringify({error: "not_found", message: "not found"}));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const {port} = server.address();
  return {
    url: `http://127.0.0.1:${port}/#key=${TEST_KEY}`,
    close: () => new Promise(resolve => server.close(resolve)),
  };
}

async function readDownload(download, dlDir) {
  const suggested = download.suggestedFilename();
  assert.match(suggested, /^peercompute-income-summary-b\d+-\d{8}T\d{6}Z\.json$/);
  const target = path.join(dlDir, suggested);
  await download.saveAs(target);
  return JSON.parse(fs.readFileSync(target, "utf8"));
}

async function activePollTimers(page) {
  return page.evaluate(() => window.__pollTimers.size);
}

async function waitForRouteCount(pending, target) {
  const deadline = Date.now() + 5000;
  while (pending.length < target) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${target} /api/state routes (got ${pending.length})`);
    await new Promise(r => setTimeout(r, 15));
  }
}

async function settle(route, status, body) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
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

  const dlDir = fs.mkdtempSync(path.join(os.tmpdir(), "pc-poll-order-"));
  const server = await startServer();
  const seen = [];
  const pendingRoutes = [];

  try {
    const context = await browser.newContext({
      viewport: {width: 1280, height: 900},
      locale: "zh-CN",
      acceptDownloads: true,
      reducedMotion: "reduce",
    });
    const page = await context.newPage();

    // Track active refresh() poll timers without interfering with real behavior.
    await page.addInitScript(() => {
      const origSet = window.setTimeout.bind(window);
      const origClear = window.clearTimeout.bind(window);
      const polls = new Set();
      window.__pollTimers = polls;
      window.setTimeout = (fn, delay, ...args) => {
        const isPoll = typeof fn === "function" && String(fn).includes("refresh()");
        const id = origSet((...cbArgs) => {
          polls.delete(id);
          return fn(...cbArgs);
        }, delay, ...args);
        if (isPoll) polls.add(id);
        return id;
      };
      window.clearTimeout = id => {
        polls.delete(id);
        return origClear(id);
      };
    });

    page.on("pageerror", e => seen.push("pageerror: " + e.message));
    page.on("console", m => {
      if (m.type() === "error" && !/503|Failed to load resource/.test(m.text())) seen.push("console: " + m.text());
    });
    page.on("request", r => {
      if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
        seen.push("outside request: " + r.url());
      }
    });

    await page.route("**/api/state", route => {
      pendingRoutes.push(route);
    });

    await page.goto(server.url);
    await waitForRouteCount(pendingRoutes, 1);
    await settle(pendingRoutes[0], 200, makeState({block: 105, version: 1}));
    await page.locator("#export-income").waitFor();
    assert.match(await page.locator("#income").textContent(), /#105/);
    assert.equal(await activePollTimers(page), 1);

    // Case 0: legitimate in-order chain rewind (105 -> 98)
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 2);
    await settle(pendingRoutes[1], 200, makeState({block: 98, version: 1}));
    await page.waitForFunction(() => document.querySelector("#income").textContent.includes("#98"));
    const [dl0] = await Promise.all([page.waitForEvent("download"), page.locator("#export-income").click()]);
    const parsed0 = await readDownload(dl0, dlDir);
    assert.equal(parsed0.snapshot.block, 98);
    assert.equal(await activePollTimers(page), 1);

    // Case 1: out-of-order old success (100) after newer success (105) ignored
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 3);
    const oldRoute1 = pendingRoutes[2];
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 4);
    const newRoute1 = pendingRoutes[3];

    await settle(newRoute1, 200, makeState({block: 105, version: 1}));
    await page.waitForFunction(() => document.querySelector("#income").textContent.includes("#105"));
    await settle(oldRoute1, 200, makeState({block: 100, version: 1}));
    await page.waitForTimeout(120);
    assert.match(await page.locator("#income").textContent(), /#105/);
    const [dl1] = await Promise.all([page.waitForEvent("download"), page.locator("#export-income").click()]);
    assert.equal((await readDownload(dl1, dlDir)).snapshot.block, 105);
    assert.equal(await activePollTimers(page), 1);

    // Case 2: out-of-order old 503 after newer success (106) ignored
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 5);
    const oldErrRoute = pendingRoutes[4];
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 6);
    const newOkRoute = pendingRoutes[5];

    await settle(newOkRoute, 200, makeState({block: 106, version: 1}));
    await page.waitForFunction(() => document.querySelector("#income").textContent.includes("#106"));
    await settle(oldErrRoute, 503, {error: "provider_down", message: "offline"});
    await page.waitForTimeout(120);
    assert.equal(await page.locator("#income-stale-banner").count(), 0);
    assert.equal(await page.locator("#export-income").isEnabled(), true);
    const [dl2] = await Promise.all([page.waitForEvent("download"), page.locator("#export-income").click()]);
    assert.equal((await readDownload(dl2, dlDir)).snapshot.block, 106);
    assert.equal(await activePollTimers(page), 1);

    // Case 3: out-of-order old success (100) after newer 503 ignored
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 7);
    const oldOkRoute = pendingRoutes[6];
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 8);
    const newErrRoute = pendingRoutes[7];

    await settle(newErrRoute, 503, {error: "provider_down", message: "offline"});
    await page.waitForFunction(() => document.querySelector("#export-income").disabled === true);
    assert.equal(await page.locator("#income-stale-banner").count(), 1);
    await settle(oldOkRoute, 200, makeState({block: 100, version: 1}));
    await page.waitForTimeout(120);
    assert.equal(await page.locator("#income-stale-banner").count(), 1);
    assert.equal(await page.locator("#export-income").isEnabled(), false);
    let dlAttempt = false;
    const onDl = () => { dlAttempt = true; };
    page.on("download", onDl);
    await page.evaluate(() => { downloadIncomeSummary(); });
    await page.waitForTimeout(120);
    page.off("download", onDl);
    assert.equal(dlAttempt, false, "stale snapshot must not download");
    assert.equal(await activePollTimers(page), 1);

    // Recover using real retry button
    await page.locator("#live .failed").getByRole("button", {name: "再试一次"}).click();
    await waitForRouteCount(pendingRoutes, 9);
    await settle(pendingRoutes[8], 200, makeState({block: 110, version: 1, paused: false, hours: ["22:00-08:00"]}));
    await page.waitForFunction(() => document.querySelector("#export-income").disabled === false);
    assert.equal(await activePollTimers(page), 1);

    // Manual pause + unsaved draft preservation overlapping stalled paused:false poll
    const idleHours = page.locator('#idle input[placeholder="22:00-08:00"]');
    await idleHours.fill("01:00-05:00");
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 10);
    const stalledRunningRoute = pendingRoutes[9];

    await page.getByRole("button", {name: "暂停接单"}).click();
    const pauseDialog = page.locator("dialog");
    await pauseDialog.getByRole("checkbox").check();
    await pauseDialog.getByRole("button", {name: "确认暂停"}).click();
    await waitForRouteCount(pendingRoutes, 11);
    const pauseRoute = pendingRoutes[10];

    await settle(pauseRoute, 200, makeState({block: 111, version: 1, paused: true, hours: ["22:00-08:00"]}));
    await page.waitForFunction(() => document.querySelector("#live").textContent.includes("已暂停"));
    assert.equal(await idleHours.inputValue(), "01:00-05:00");
    assert.equal(await activePollTimers(page), 1);

    await settle(stalledRunningRoute, 200, makeState({block: 109, version: 1, paused: false, hours: ["22:00-08:00"]}));
    await page.waitForTimeout(120);
    assert.match(await page.locator("#live").textContent(), /已暂停/);
    assert.doesNotMatch(await page.locator("#live").textContent(), /正在接单/);
    assert.equal(await idleHours.inputValue(), "01:00-05:00");
    assert.equal(await activePollTimers(page), 1);

    // refresh(true) intent preservation via real price save overlapping concurrent refresh()
    const priceInput = page.locator("#price input");
    await priceInput.fill("0.5");
    await page.getByRole("button", {name: "核对并保存价格"}).click();
    const priceDialog = page.locator("dialog");
    await priceDialog.getByRole("checkbox").check();
    await priceDialog.getByRole("button", {name: "保存并更新挂牌"}).click();
    await waitForRouteCount(pendingRoutes, 12);
    const saveRefreshRoute = pendingRoutes[11];

    // Concurrent background refresh() supersedes saveRefreshRoute while it is still pending.
    await page.evaluate(() => { refresh(); });
    await waitForRouteCount(pendingRoutes, 13);
    const concurrentRoute = pendingRoutes[12];

    await settle(concurrentRoute, 200, makeState({block: 112, version: 2, paused: true, price: "500000", hours: ["09:00-18:00"]}));
    await page.waitForFunction(() => document.querySelector("#price input").value === "0.5" && document.querySelector('#idle input[placeholder="22:00-08:00"]').value === "09:00-18:00");
    assert.equal(await page.locator("#toast").evaluate(el => el.hidden ? "" : el.textContent).then(t => t.includes("设置在别处改过")), false);
    assert.equal(await activePollTimers(page), 1);

    // Stalled saveRefreshRoute settles late with v1 -> must not bounce or toast.
    await settle(saveRefreshRoute, 200, makeState({block: 108, version: 1, paused: true, price: "250000", hours: ["22:00-08:00"]}));
    await page.waitForTimeout(120);
    assert.equal(await page.locator("#price input").inputValue(), "0.5");
    assert.equal(await page.locator('#idle input[placeholder="22:00-08:00"]').inputValue(), "09:00-18:00");
    assert.equal(await page.locator("#toast").evaluate(el => el.hidden ? "" : el.textContent).then(t => t.includes("设置在别处改过")), false);
    assert.equal(await activePollTimers(page), 1);

    // Failing refresh(true) clears pendingForms so offline draft survives recovery.
    await page.locator('#idle input[placeholder="22:00-08:00"]').fill("03:00-07:00");
    await page.evaluate(() => { refresh(true); });
    await waitForRouteCount(pendingRoutes, 14);
    await settle(pendingRoutes[13], 503, {error: "provider_down", message: "offline"});
    await page.waitForFunction(() => document.querySelector("#export-income").disabled === true);
    assert.equal(await page.locator('#idle input[placeholder="22:00-08:00"]').inputValue(), "03:00-07:00");
    assert.equal(await activePollTimers(page), 1);

    await page.locator("#live .failed").getByRole("button", {name: "再试一次"}).click();
    await waitForRouteCount(pendingRoutes, 15);
    await settle(pendingRoutes[14], 200, makeState({block: 115, version: 3, paused: true, price: "500000", hours: ["10:00-20:00"]}));
    await page.waitForFunction(() => document.querySelector("#export-income").disabled === false);
    assert.equal(await page.locator('#idle input[placeholder="22:00-08:00"]').inputValue(), "03:00-07:00");
    assert.match(await page.locator("#toast").textContent(), /设置在别处改过/);
    assert.equal(await activePollTimers(page), 1);

    await page.unroute("**/api/state");
    await context.close();
    assert.deepEqual(seen, [], "unexpected browser errors or requests: " + seen.join(" | "));
    console.log("ok: browser poll-order cases passed");
  } finally {
    await browser.close();
    await server.close();
    fs.rmSync(dlDir, {recursive: true, force: true});
  }
}

main().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
