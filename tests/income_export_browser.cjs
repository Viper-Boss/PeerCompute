// Real Chromium test for the seller console "下载收益摘要" button, wide and narrow, on 127.0.0.1 only.
// Not part of CI: needs Playwright.
//   NODE_PATH=<pw>/node_modules PLAYWRIGHT_BROWSERS_PATH=<pw>/browsers node tests/income_export_browser.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast} = require("./browser_help.cjs");

const WEB_DIR = path.resolve(__dirname, "..", "src", "peercompute", "web");
const TEST_KEY = "test-console-key-local-only";

// Exact security headers from src/peercompute/webui.py.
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

const SENTINELS = [
  "0xdeadbeef00000000000000000000000000000042",
  "0xfeedface00000000000000000000000000000099",
  "SENTINEL_NODE_ID_999",
  "SENTINEL_ORDER_ID_888",
  "SENTINEL_PROMPT_SECRET_777",
  "https://sentinel.example.invalid/private",
  "SENTINEL_TOKEN_666",
  "SENTINEL_EXTRA_NOTE_555",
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
    token: SENTINELS[6],
    bearer: "Bearer " + SENTINELS[6],
    raw_note: SENTINELS[7],
    earned: {
      orders: 12,
      rejected: 1,
      refunded: 2,
      net: "9007199254740993",
      last_day: "9007199254740995",
      fee: "90981810653949",
      kept: "12345678901234567891",
      extra_secret: SENTINELS[8],
    },
    waiting: {
      orders: 3,
      net: "9007199254740999",
      claim_from: 1767312000,
      extra_secret: SENTINELS[9],
    },
    working: {
      orders: 4,
      at_most: "18446744073709551615",
      extra_secret: SENTINELS[10],
    },
    ...overrides,
  };
}

function makeState({income = makeIncome(), paused = false, orders = null} = {}) {
  return {
    status: {
      seller: SENTINELS[0],
      balance: "50000000",
      paused,
      quotes: {open: !paused, reason: paused ? "paused" : "open"},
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

function assertNoSentinels(text, filename) {
  for (const secret of SENTINELS) {
    assert.ok(!text.includes(secret), "sentinel leaked into downloaded JSON: " + secret);
    assert.ok(!filename.includes(secret), "sentinel leaked into filename: " + secret);
  }
}

function assertValidSchema(parsed) {
  assertExactKeys(parsed, [
    "format", "format_version", "asset", "snapshot", "earned", "waiting", "working", "accounting_notes",
  ], "root");
  assert.equal(parsed.format, "peercompute.seller_income_summary");
  assert.equal(parsed.format_version, 1);
  assertExactKeys(parsed.asset, ["name", "simulated", "decimals", "amount_unit", "amount_encoding"], "asset");
  assert.equal(parsed.asset.name, "模拟 USDC");
  assert.equal(parsed.asset.simulated, true);
  assert.equal(parsed.asset.decimals, 6);
  assert.equal(parsed.asset.amount_unit, "micro_unit");
  assert.equal(parsed.asset.amount_encoding, "base10_integer_string");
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
  assert.equal(parsed.accounting_notes.kept_owed_excluded_from_net, true);
  assert.equal(parsed.accounting_notes.waiting_and_working_excluded_from_earned, true);
}

function assertAmountsAreStrings(parsed, rawText) {
  const fields = [
    ["net_micro", parsed.earned.net_micro],
    ["last_day_micro", parsed.earned.last_day_micro],
    ["fee_micro", parsed.earned.fee_micro],
    ["kept_owed_micro", parsed.earned.kept_owed_micro],
    ["net_micro", parsed.waiting.net_micro],
    ["at_most_micro", parsed.working.at_most_micro],
  ];
  for (const [k, v] of fields) {
    assert.equal(typeof v, "string", k + " must be string");
    assert.match(v, /^(0|[1-9]\d*)$/, k + " must be base-10 non-negative integer string");
    assert.ok(rawText.includes('"' + k + '": "' + v + '"'), k + " raw JSON encoding must be quoted exact string");
  }
}

async function readDownload(download, dlDir) {
  const suggested = download.suggestedFilename();
  assert.match(suggested, /^peercompute-income-summary-b\d+-\d{8}T\d{6}Z\.json$/);
  const target = path.join(dlDir, suggested);
  await download.saveAs(target);
  const rawText = fs.readFileSync(target, "utf8");
  const parsed = JSON.parse(rawText);
  return {suggested, rawText, parsed};
}

async function startServer() {
  let state = makeState();
  let stateStatus = 200;
  let disconnect = false;
  const requests = [];
  const server = http.createServer((req, res) => {
    const reqUrl = new URL(req.url, "http://127.0.0.1");
    requests.push({method: req.method, path: reqUrl.pathname});
    if (Object.prototype.hasOwnProperty.call(STATIC_FILES, reqUrl.pathname)) {
      const [file, contentType] = STATIC_FILES[reqUrl.pathname];
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": contentType});
      res.end(fs.readFileSync(path.join(WEB_DIR, file)));
      return;
    }
    if (!reqUrl.pathname.startsWith("/api/")) {
      res.writeHead(404, SECURITY_HEADERS);
      res.end("not found");
      return;
    }
    if (req.headers["x-peercompute-key"] !== TEST_KEY) {
      res.writeHead(401, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({error: "unauthorized", message: "missing key"}));
      return;
    }
    if (reqUrl.pathname === "/api/state") {
      if (disconnect) {
        req.socket.destroy();
        return;
      }
      if (stateStatus !== 200) {
        res.writeHead(stateStatus, {...SECURITY_HEADERS, "content-type": "application/json"});
        res.end(JSON.stringify({error: "provider_down", message: "连不上卖家程序。"}));
        return;
      }
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify(state));
      return;
    }
    if (reqUrl.pathname === "/api/cases") {
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({running: [], orders: [], total: 0}));
      return;
    }
    if (reqUrl.pathname === "/api/collect" && req.method === "POST") {
      state = makeState({
        income: makeIncome({
          earned: {
            ...makeIncome().earned,
            kept: "0",
          },
        }),
      });
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({collected: ["ok"]}));
      return;
    }
    if (reqUrl.pathname === "/api/pause" && req.method === "POST") {
      state = makeState({paused: true, income: state.owner.income});
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({paused: true}));
      return;
    }
    res.writeHead(404, {...SECURITY_HEADERS, "content-type": "application/json"});
    res.end(JSON.stringify({error: "not_found", message: "not found"}));
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const {port} = server.address();
  return {
    url: `http://127.0.0.1:${port}/#key=${TEST_KEY}`,
    requests,
    setState: next => { state = next; stateStatus = 200; disconnect = false; },
    setStatus: code => { stateStatus = code; disconnect = false; },
    setDisconnect: flag => { disconnect = flag; },
    close: () => new Promise(resolve => server.close(resolve)),
  };
}

async function checkLayout(page, label) {
  const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok(over <= 0, label + " overflows horizontally by " + over + "px");
  const geo = await page.evaluate(() => {
    const h = document.querySelector("#income h2").getBoundingClientRect();
    const b = document.querySelector("#export-income").getBoundingClientRect();
    const t = document.querySelector("#income .row.spread > span.small.dim").getBoundingClientRect();
    const overlap = (a, c) => !(a.right <= c.left + 0.5 || c.right <= a.left + 0.5 || a.bottom <= c.top + 0.5 || c.bottom <= a.top + 0.5);
    return {
      vw: innerWidth,
      btn: {left: b.left, right: b.right, top: b.top, bottom: b.bottom, width: b.width, height: b.height},
      overlapsHeading: overlap(h, b),
      overlapsStamp: t.width > 0 && overlap(t, b),
    };
  });
  assert.ok(geo.btn.left >= 0 && geo.btn.right <= geo.vw + 0.5, label + " export button outside viewport: " + JSON.stringify(geo.btn));
  assert.ok(geo.btn.height >= 40, label + " export button too short: " + geo.btn.height);
  assert.equal(geo.overlapsHeading, false, label + " export button overlaps heading");
  assert.equal(geo.overlapsStamp, false, label + " export button overlaps timestamp");
  const wcag = await contrast(page, "#income");
  assert.deepEqual(wcag.found, [], label + " contrast failures: " + wcag.found.join(", "));
}

async function main() {
  const dlDir = fs.mkdtempSync(path.join(os.tmpdir(), "pc-income-export-"));
  const server = await startServer();
  const browser = await chromium.launch();
  const seen = [];
  try {
    for (const [label, width, keyName] of [["desktop", 1280, "Enter"], ["narrow", 390, "Space"]]) {
      server.setState(makeState());
      const context = await browser.newContext({
        viewport: {width, height: 900},
        deviceScaleFactor: 2,
        locale: "zh-CN",
        acceptDownloads: true,
        reducedMotion: "reduce",
      });
      const page = await context.newPage();
      page.on("pageerror", e => seen.push(label + " pageerror: " + e.message));
      page.on("console", m => {
        if (m.type() === "error" && !/503|Failed to load resource/.test(m.text())) seen.push(label + " console: " + m.text());
      });
      page.on("request", r => {
        if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
          seen.push(label + " outside request: " + r.url());
        }
      });

      await page.goto(server.url);
      await page.locator("#export-income").waitFor();
      assert.equal(await page.locator("#export-income").isEnabled(), true);
      await checkLayout(page, label);

      // Keyboard download without any extra HTTP request or storage writes.
      const beforeReqs = server.requests.length;
      await page.locator("#export-income").focus();
      assert.equal(await page.evaluate(() => document.activeElement.id), "export-income");
      const [dl] = await Promise.all([
        page.waitForEvent("download"),
        page.keyboard.press(keyName),
      ]);
      assert.equal(server.requests.length, beforeReqs, label + " download sent unexpected HTTP requests");
      const storage = await page.evaluate(() => ({
        localKeys: Object.keys(localStorage),
        sessionKeys: Object.keys(sessionStorage),
      }));
      assert.deepEqual(storage.localKeys, [], label + " localStorage must remain empty");
      assert.deepEqual(storage.sessionKeys, ["key"], label + " sessionStorage must only hold key");

      const first = await readDownload(dl, dlDir);
      assertValidSchema(first.parsed);
      assertAmountsAreStrings(first.parsed, first.rawText);
      assertNoSentinels(first.rawText, first.suggested);
      assert.equal(first.parsed.snapshot.block, 1024);
      assert.equal(first.parsed.snapshot.as_of_unix, 1767225600);
      assert.equal(first.parsed.snapshot.as_of_iso, "2026-01-01T00:00:00.000Z");
      assert.equal(first.parsed.earned.net_micro, "9007199254740993");
      assert.equal(first.parsed.earned.last_day_micro, "9007199254740995");
      assert.equal(first.parsed.earned.fee_micro, "90981810653949");
      assert.equal(first.parsed.earned.kept_owed_micro, "12345678901234567891");
      assert.equal(first.parsed.earned.settled_orders, 12);
      assert.equal(first.parsed.earned.rejected_orders, 1);
      assert.equal(first.parsed.earned.refunded_orders, 2);
      assert.equal(first.parsed.waiting.net_micro, "9007199254740999");
      assert.equal(first.parsed.waiting.orders, 3);
      assert.equal(first.parsed.waiting.claim_from_unix, 1767312000);
      assert.equal(first.parsed.waiting.claim_from_iso, "2026-01-02T00:00:00.000Z");
      assert.equal(first.parsed.working.at_most_micro, "18446744073709551615");
      assert.equal(first.parsed.working.orders, 4);
      assert.notEqual(
        BigInt(first.parsed.earned.net_micro),
        BigInt("9007199254740993") + BigInt("12345678901234567891"),
        "kept must not be added into net",
      );
      const notice = await page.locator("#export-income-note").textContent();
      assert.match(notice, /妥善保管/);

      if (label === "desktop") {
        // Snapshot refresh: ONLY block and as_of change while amounts stay equal.
        const stampBefore = await page.locator("#income .row.spread > span.small.dim").textContent();
        server.setState(makeState({income: makeIncome({block: 1025, as_of: 1767229200})}));
        await page.evaluate(() => refresh());
        await page.waitForFunction(prev => {
          const el = document.querySelector("#income .row.spread > span.small.dim");
          return el && el.textContent !== prev;
        }, stampBefore);
        const [dl2] = await Promise.all([
          page.waitForEvent("download"),
          page.locator("#export-income").click(),
        ]);
        const second = await readDownload(dl2, dlDir);
        assert.equal(second.parsed.snapshot.block, 1025);
        assert.equal(second.parsed.snapshot.as_of_unix, 1767229200);
        assert.equal(second.parsed.snapshot.as_of_iso, "2026-01-01T01:00:00.000Z");
        assertNoSentinels(second.rawText, second.suggested);

        // Snapshot refresh: amounts update, claim_from becomes null, kept becomes "0".
        server.setState(makeState({
          income: makeIncome({
            block: 1030,
            as_of: 1767232800,
            earned: {orders: 13, rejected: 0, refunded: 2, net: "9007199254741001", last_day: "100", fee: "10", kept: "0"},
            waiting: {orders: 0, net: "0", claim_from: null},
            working: {orders: 0, at_most: "0"},
          }),
        }));
        await page.evaluate(() => refresh());
        await page.waitForFunction(() => !document.querySelector("#collect"));
        const [dl3] = await Promise.all([
          page.waitForEvent("download"),
          page.locator("#export-income").click(),
        ]);
        const third = await readDownload(dl3, dlDir);
        assert.equal(third.parsed.snapshot.block, 1030);
        assert.equal(third.parsed.earned.net_micro, "9007199254741001");
        assert.equal(third.parsed.earned.kept_owed_micro, "0");
        assert.equal(third.parsed.waiting.claim_from_unix, null);
        assert.equal(third.parsed.waiting.claim_from_iso, null);
        assertNoSentinels(third.rawText, third.suggested);

        // Disconnect via 503: button disables, stale cache cannot be downloaded, recovery works.
        server.setStatus(503);
        await page.evaluate(() => refresh());
        await page.waitForFunction(() => document.querySelector("#export-income").disabled === true);
        assert.match(await page.locator("#export-income-note").textContent(), /旧快照/);
        let staleDownload = false;
        const onDl = () => { staleDownload = true; };
        page.on("download", onDl);
        await page.evaluate(() => { downloadIncomeSummary(); });
        await page.waitForTimeout(150);
        page.off("download", onDl);
        assert.equal(staleDownload, false, "disconnected stale snapshot must not download");

        // Reconnect via the "再试一次" button.
        server.setState(makeState({income: makeIncome({block: 1040, as_of: 1767236400})}));
        await page.locator("#live .failed").getByRole("button", {name: "再试一次"}).click();
        await page.waitForFunction(() => document.querySelector("#export-income").disabled === false);
        const [dl4] = await Promise.all([
          page.waitForEvent("download"),
          page.locator("#export-income").click(),
        ]);
        const fourth = await readDownload(dl4, dlDir);
        assert.equal(fourth.parsed.snapshot.block, 1040);

        // Missing income: null disables export and does not fabricate zero.
        server.setState(makeState({income: null}));
        await page.evaluate(() => refresh());
        await page.waitForFunction(() => document.querySelector("#export-income").disabled === true);
        const missingText = await page.locator("#income").textContent();
        assert.match(missingText, /暂时读不到/);
        assert.equal(await page.locator("#income .tile").count(), 0);

        // Malformed income cases: disabled, warning shown, no zero tiles, no crash.
        const badIncomes = [
          makeIncome({earned: {...makeIncome().earned, net: "1.25"}}),
          makeIncome({earned: {...makeIncome().earned, net: 100}}),
          makeIncome({earned: {...makeIncome().earned, net: ""}}),
          makeIncome({earned: {...makeIncome().earned, net: "-5"}}),
          (() => { const b = makeIncome(); delete b.working.at_most; return b; })(),
          makeIncome({earned: {...makeIncome().earned, orders: true}}),
        ];
        for (const bad of badIncomes) {
          server.setState(makeState({income: bad}));
          await page.evaluate(() => refresh());
          await page.waitForFunction(() => document.querySelector("#export-income").disabled === true);
          assert.match(await page.locator("#income").textContent(), /字段异常/);
          assert.equal(await page.locator("#income .tile").count(), 0);
        }

        // Other console controls remain unaffected: collect and pause.
        server.setState(makeState());
        await page.evaluate(() => refresh());
        await page.locator("#collect").waitFor();
        const collectBefore = server.requests.filter(r => r.path === "/api/collect").length;
        await page.locator("#collect").click();
        await page.waitForFunction(() => !document.querySelector("#collect"));
        assert.equal(server.requests.filter(r => r.path === "/api/collect").length, collectBefore + 1);

        const pauseBefore = server.requests.filter(r => r.path === "/api/pause").length;
        await page.getByRole("button", {name: "暂停接单"}).click();
        const dialog = page.locator("dialog");
        await dialog.getByRole("checkbox").check();
        await dialog.getByRole("button", {name: "确认暂停"}).click();
        await page.getByRole("button", {name: "恢复接单"}).waitFor();
        assert.equal(server.requests.filter(r => r.path === "/api/pause").length, pauseBefore + 1);
      }

      await context.close();
    }
    assert.deepEqual(seen, [], "unexpected browser errors or requests: " + seen.join(" | "));
    console.log("ok");
  } finally {
    await browser.close();
    await server.close();
    fs.rmSync(dlDir, {recursive: true, force: true});
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
