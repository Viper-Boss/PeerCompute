// Standalone Chromium UI test for the seller income snapshot panel (1280px and 390px).
// Usage: node tests/seller_income_snapshot_browser.cjs <loopback-url>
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
const {contrast} = require("./browser_help.cjs");

const {chromium} = playwright;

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

function makeEmptyIncome(block = 2000, asOf = 1767229200) {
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

async function readDownload(download, dlDir) {
  const suggested = download.suggestedFilename();
  const target = path.join(dlDir, suggested);
  await download.saveAs(target);
  const rawText = fs.readFileSync(target, "utf8");
  return {suggested, rawText, parsed: JSON.parse(rawText)};
}

function controlRequest(origin, key, method, reqPath, body = null) {
  return new Promise((resolve, reject) => {
    const parsed = new URL(reqPath, origin);
    const payload = body === null ? null : Buffer.from(JSON.stringify(body), "utf8");
    const headers = {"x-peercompute-key": key};
    if (payload !== null) {
      headers["content-type"] = "application/json";
      headers["content-length"] = String(payload.length);
    }
    const req = http.request({
      hostname: parsed.hostname,
      port: parsed.port,
      path: parsed.pathname,
      method,
      headers,
    }, res => {
      const chunks = [];
      res.on("data", chunk => chunks.push(chunk));
      res.on("end", () => {
        const text = Buffer.concat(chunks).toString("utf8");
        if (res.statusCode < 200 || res.statusCode >= 300) {
          reject(new Error("control request failed: " + method + " " + reqPath + " -> " + res.statusCode + " " + text));
          return;
        }
        resolve(text ? JSON.parse(text) : null);
      });
    });
    req.on("error", reject);
    if (payload !== null) req.write(payload);
    req.end();
  });
}

function makeControl(targetUrl) {
  const parsed = new URL(targetUrl);
  assert.equal(parsed.hostname, "127.0.0.1", "target URL must be loopback 127.0.0.1");
  const key = new URLSearchParams(parsed.hash.replace(/^#/, "")).get("key");
  assert.ok(key, "target URL must include #key=...");
  const origin = parsed.origin;
  return {
    url: targetUrl,
    origin,
    setState: state => controlRequest(origin, key, "POST", "/__test/state", {state}),
    setStatus: status => controlRequest(origin, key, "POST", "/__test/state", {status}),
    setDisconnect: disconnect => controlRequest(origin, key, "POST", "/__test/state", {disconnect}),
    getApiRequests: async () => (await controlRequest(origin, key, "GET", "/__test/stats")).api_requests,
  };
}

async function checkNoOverflowAndGeometry(page, label) {
  const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok(over <= 0, label + " horizontal overflow by " + over + "px");
  const geo = await page.evaluate(() => {
    const h = document.querySelector("#income h2").getBoundingClientRect();
    const b = document.querySelector("#export-income").getBoundingClientRect();
    const t = document.querySelector("#income .row.spread > span.small.dim").getBoundingClientRect();
    const overlap = (a, c) => !(a.right <= c.left + 0.5 || c.right <= a.left + 0.5 || a.bottom <= c.top + 0.5 || c.bottom <= a.top + 0.5);
    return {
      vw: innerWidth,
      btn: {left: b.left, right: b.right, height: b.height},
      overlapsHeading: overlap(h, b),
      overlapsStamp: t.width > 0 && overlap(t, b),
    };
  });
  assert.ok(geo.btn.left >= 0 && geo.btn.right <= geo.vw + 0.5, label + " export button outside viewport");
  assert.ok(geo.btn.height >= 40, label + " export button too short: " + geo.btn.height);
  assert.equal(geo.overlapsHeading, false, label + " export button overlaps heading");
  assert.equal(geo.overlapsStamp, false, label + " export button overlaps timestamp");
  const wcag = await contrast(page, "#income");
  assert.deepEqual(wcag.found, [], label + " WCAG contrast failures: " + wcag.found.join(", "));
}

async function runViewport(browser, server, dlDir, label, width) {
  const context = await browser.newContext({
    viewport: {width, height: 900},
    deviceScaleFactor: 2,
    locale: "zh-CN",
    acceptDownloads: true,
    reducedMotion: "reduce",
  });
  const page = await context.newPage();
  const seen = [];
  page.on("pageerror", e => seen.push(label + " pageerror: " + e.message));
  page.on("console", m => {
    if (m.type() === "error" && !/503|Failed to load resource|ERR_EMPTY_RESPONSE/.test(m.text())) {
      seen.push(label + " console: " + m.text());
    }
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
      seen.push(label + " outside request: " + r.url());
    }
  });

  try {
    // 1. Cold-start failure (before first valid snapshot): unavailable banner, 0 tiles, export disabled.
    await server.setStatus(503);
    await page.goto(server.url);
    await page.locator("#income [role='status']").waitFor();
    const stripText = await page.locator(".strip .coin").textContent();
    assert.match(stripText, /模拟 USDC，没有真实价值，不是真的 USDC。/, label + " top strip must keep simulated USDC notice");
    const coldText = await page.locator("#income").textContent();
    assert.match(coldText, /收益与待结算 · Earnings & Pending/);
    assert.match(coldText, /收益快照暂不可用（离线或加载失败），未知不以零替代/);
    assert.match(coldText, /Income snapshot unavailable \(offline or load failed\); unknown is not shown as 0\./);
    assert.equal(await page.locator("#income .tile").count(), 0, label + " cold-start error must render zero tiles");
    assert.equal(await page.locator("#export-income").isDisabled(), true, label + " cold-start error must disable export");
    await checkNoOverflowAndGeometry(page, label + " cold-start");

    // 2. Valid snapshot with > 2^53 micro-unit amounts: exact digits, bilingual labels, fee rule, export JSON.
    await server.setState(makeState());
    await page.evaluate(() => refresh());
    await page.waitForFunction(() => document.querySelector("#export-income") && !document.querySelector("#export-income").disabled);
    const validText = await page.locator("#income").textContent();
    assert.match(validText, /收益与待结算 · Earnings & Pending/);
    assert.match(validText, /截至区块 #1024 · .* \/ As of block #1024/);
    assert.match(validText, /累计净收益 · Cumulative net/);
    assert.match(validText, /最近 24 小时净收益 · Last 24h net/);
    assert.match(validText, /模拟 USDC/);
    assert.match(validText, /市场单按 1% 向下取整扣维护费，直连免费 \/ Market 1% fee \(floored per order\), Direct 0% fee/);
    assert.match(validText, /9007199254740993\.123456/, label + " cumulative net must preserve exact >2^53 digits");
    assert.match(validText, /9007199254740995\.654321/, label + " last 24h net must preserve exact >2^53 digits");
    assert.match(validText, /90981810653949\.987654/, label + " fee must preserve exact >2^53 digits");
    await checkNoOverflowAndGeometry(page, label + " valid-long");

    const reqsBeforeDl = await server.getApiRequests();
    const [dl1] = await Promise.all([
      page.waitForEvent("download"),
      page.locator("#export-income").click(),
    ]);
    assert.equal(await server.getApiRequests(), reqsBeforeDl, label + " export must not trigger HTTP requests");
    const exp1 = await readDownload(dl1, dlDir);
    assertAllowlistedExport(exp1.parsed, exp1.rawText, exp1.suggested);
    assert.equal(exp1.parsed.snapshot.block, 1024);
    assert.equal(exp1.parsed.earned.net_micro, "9007199254740993123456");
    assert.equal(exp1.parsed.earned.last_day_micro, "9007199254740995654321");
    assert.equal(exp1.parsed.earned.fee_micro, "90981810653949987654");
    assert.equal(exp1.parsed.waiting.net_micro, "9007199254740999000001");
    assert.equal(exp1.parsed.working.at_most_micro, "18446744073709551615000000");

    // 3. Offline / refresh failure after valid snapshot: bilingual stale banner, prior snapshot kept, export blocked.
    await server.setDisconnect(true);
    await page.evaluate(() => refresh());
    await page.locator("#income-stale-banner").waitFor();
    assert.equal(await page.locator("#income-stale-banner").getAttribute("role"), "status");
    const staleBannerText = await page.locator("#income-stale-banner").textContent();
    assert.match(staleBannerText, /旧快照（离线或刷新失败）：当前数据可能已过期，已停用下载/);
    assert.match(staleBannerText, /Stale snapshot \(offline or refresh failed\): data may be outdated; export disabled\./);
    assert.equal(await page.locator("#export-income").isDisabled(), true, label + " stale snapshot must disable export");
    assert.match(await page.locator("#export-income-note").textContent(), /旧快照/);
    // Prior valid values remain for reference, no fake zeros.
    assert.match(await page.locator("#income").textContent(), /9007199254740993\.123456/);
    let staleDownload = false;
    const onDl = () => { staleDownload = true; };
    page.on("download", onDl);
    await page.evaluate(() => downloadIncomeSummary());
    await page.waitForTimeout(120);
    page.off("download", onDl);
    assert.equal(staleDownload, false, label + " stale snapshot must block download");
    await checkNoOverflowAndGeometry(page, label + " stale");

    // 4. Recovery after offline failure: stale banner cleared, export re-enabled, fresh block shown.
    await server.setState(makeState({income: makeIncome({block: 2048, as_of: 1767236400})}));
    await page.evaluate(() => refresh());
    await page.waitForFunction(() => !document.querySelector("#income-stale-banner") && !document.querySelector("#export-income").disabled);
    assert.match(await page.locator("#income").textContent(), /截至区块 #2048 · .* \/ As of block #2048/);
    await checkNoOverflowAndGeometry(page, label + " recovered");

    // 5. Valid empty snapshot (0 orders, "0" amounts): distinct bilingual empty note, block shown, export enabled.
    await server.setState(makeState({income: makeEmptyIncome(2050, 1767240000), orders: []}));
    await page.evaluate(() => refresh());
    await page.waitForFunction(() => document.querySelector("#income").textContent.includes("As of block #2050"));
    const emptyText = await page.locator("#income").textContent();
    assert.match(emptyText, /暂无已结算收益记录 \/ No settled earnings yet/);
    assert.match(emptyText, /截至区块 #2050 · .* \/ As of block #2050/);
    assert.doesNotMatch(emptyText, /Income snapshot unavailable/);
    assert.equal(await page.locator("#export-income").isDisabled(), false, label + " valid empty snapshot keeps export enabled");
    await checkNoOverflowAndGeometry(page, label + " empty");

    const [dlEmpty] = await Promise.all([
      page.waitForEvent("download"),
      page.locator("#export-income").click(),
    ]);
    const expEmpty = await readDownload(dlEmpty, dlDir);
    assertAllowlistedExport(expEmpty.parsed, expEmpty.rawText, expEmpty.suggested);
    assert.equal(expEmpty.parsed.snapshot.block, 2050);
    assert.equal(expEmpty.parsed.earned.net_micro, "0");
    assert.equal(expEmpty.parsed.earned.last_day_micro, "0");
    assert.equal(expEmpty.parsed.earned.settled_orders, 0);

    // 6. income: null and malformed snapshot: unavailable notice, zero tiles, export disabled.
    await server.setState(makeState({income: null}));
    await page.evaluate(() => refresh());
    await page.waitForFunction(() => document.querySelector("#export-income").disabled === true && document.querySelectorAll("#income .tile").length === 0);
    const nullText = await page.locator("#income").textContent();
    assert.match(nullText, /暂时读不到/);
    assert.match(nullText, /Income snapshot unavailable \(offline or load failed\); unknown is not shown as 0\./);
    assert.equal(await page.locator("#income .tile").count(), 0);
    await checkNoOverflowAndGeometry(page, label + " null");

    const bad = makeIncome();
    bad.earned.net = "1.25";
    await server.setState(makeState({income: bad}));
    await page.evaluate(() => refresh());
    await page.waitForFunction(() => document.querySelector("#income").textContent.includes("字段异常"));
    const badText = await page.locator("#income").textContent();
    assert.match(badText, /字段异常/);
    assert.match(badText, /Income snapshot unavailable \(offline or load failed\); unknown is not shown as 0\./);
    assert.equal(await page.locator("#income .tile").count(), 0);
    assert.equal(await page.locator("#export-income").isDisabled(), true);
    await checkNoOverflowAndGeometry(page, label + " malformed");

    assert.deepEqual(seen, [], label + " unexpected errors: " + seen.join(" | "));
  } finally {
    await context.close();
  }
}

async function main() {
  const targetUrl = process.argv[2];
  if (!targetUrl) {
    throw new Error("usage: node tests/seller_income_snapshot_browser.cjs <loopback-url>");
  }
  const server = makeControl(targetUrl);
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
  const dlDir = fs.mkdtempSync(path.join(os.tmpdir(), "pc-income-snapshot-ui-"));
  try {
    await runViewport(browser, server, dlDir, "desktop-1280", 1280);
    await runViewport(browser, server, dlDir, "narrow-390", 390);
    console.log("ok");
  } finally {
    await browser.close();
    fs.rmSync(dlDir, {recursive: true, force: true});
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
