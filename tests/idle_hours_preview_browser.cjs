// Real Chromium test for the seller console idle hours live local preview, wide and narrow, on 127.0.0.1 only.
// Not part of CI: needs Playwright.
//   NODE_PATH=<pw>/node_modules PLAYWRIGHT_BROWSERS_PATH=<pw>/browsers node tests/idle_hours_preview_browser.cjs
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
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

function makeState({enabled = true, allowed = false, hours = ["22:00-08:00"], version = "v1"} = {}) {
  return {
    status: {
      seller: "0x0000000000000000000000000000000000000042",
      balance: "50000000",
      paused: !allowed,
      quotes: {open: allowed, reason: allowed ? "open" : "paused"},
      recovery: {checked: true, waiting: {}},
      capacity: {inference: {used: 0, limit: 2, reserved: 0, free: 2}, open_orders: {used: 0, limit: 10}},
      fleet: null,
      idle: {open: false, reasons: allowed ? ["outside the hours"] : ["the owner has not allowed it, or changed the configuration since"]},
      price: {price: "250000", source: "own", status: "ok"},
      speed: {simulated: true, answers: 0, published: false},
      queue: null,
      announced: null,
      metered: null,
      staged: null,
    },
    owner: {
      version,
      market: true,
      price: "250000",
      pricing: null,
      idle: {
        enabled,
        allowed,
        listing: "idle",
        min_idle_seconds: 600,
        settle_seconds: 60,
        min_vram_gb: 8,
        max_power_w: 200,
        max_temperature_c: 70,
        hours,
      },
      limits: {max_loss: null, now: {fixed: {seller: "250000", fits: true, smallest_fits: true}}},
      listings: [],
      orders: [],
      income: null,
    },
  };
}

async function readJson(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
}

async function startServer() {
  let state = makeState();
  let versionCounter = 1;
  const requests = [];
  const server = http.createServer(async (req, res) => {
    const reqUrl = new URL(req.url, "http://127.0.0.1");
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
      requests.push({method: req.method, path: reqUrl.pathname});
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify(state));
      return;
    }
    if (reqUrl.pathname === "/api/cases") {
      requests.push({method: req.method, path: reqUrl.pathname});
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({running: [], orders: [], total: 0}));
      return;
    }
    if (reqUrl.pathname === "/api/idle" && req.method === "POST") {
      const body = await readJson(req);
      requests.push({method: req.method, path: reqUrl.pathname, body});
      versionCounter += 1;
      state = makeState({enabled: body.enabled, allowed: false, hours: body.hours, version: "v" + versionCounter});
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({saved: true}));
      return;
    }
    if (reqUrl.pathname === "/api/idle-allow" && req.method === "POST") {
      const body = await readJson(req);
      requests.push({method: req.method, path: reqUrl.pathname, body});
      state = makeState({enabled: state.owner.idle.enabled, allowed: true, hours: state.owner.idle.hours, version: state.owner.version});
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({allowed: true}));
      return;
    }
    if (reqUrl.pathname === "/api/idle-revoke" && req.method === "POST") {
      requests.push({method: req.method, path: reqUrl.pathname});
      state = makeState({enabled: state.owner.idle.enabled, allowed: false, hours: state.owner.idle.hours, version: state.owner.version});
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({allowed: false}));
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
    reset: () => { versionCounter = 1; state = makeState(); },
    close: () => new Promise(resolve => server.close(resolve)),
  };
}

async function checkLayoutAndContrast(page, label) {
  const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok(over <= 0, label + " overflows horizontally by " + over + "px");
  const geo = await page.evaluate(() => {
    const p = document.querySelector("#idle-hours-preview").getBoundingClientRect();
    const i = document.querySelector("#idle-hours").getBoundingClientRect();
    return {vw: innerWidth, preview: {left: p.left, right: p.right, top: p.top}, inputBottom: i.bottom};
  });
  assert.ok(geo.preview.left >= 0 && geo.preview.right <= geo.vw + 0.5, label + " preview outside viewport: " + JSON.stringify(geo.preview));
  assert.ok(geo.preview.top >= geo.inputBottom - 1, label + " preview must sit below input");
  const wcag = await contrast(page, "#idle");
  assert.deepEqual(wcag.found, [], label + " contrast failures: " + wcag.found.join(", "));
}

async function replaceByKeyboard(page, value) {
  const input = page.locator("#idle-hours");
  await input.focus();
  await page.keyboard.press(process.platform === "darwin" ? "Meta+A" : "Control+A");
  await page.keyboard.press("Backspace");
  if (value) await page.keyboard.type(value);
}

async function main() {
  const server = await startServer();
  const browser = await chromium.launch();
  const seen = [];
  try {
    for (const [label, width] of [["desktop", 1280], ["narrow", 390]]) {
      server.reset();
      const context = await browser.newContext({
        viewport: {width, height: 900},
        deviceScaleFactor: 2,
        locale: "zh-CN",
        reducedMotion: "reduce",
      });
      const page = await context.newPage();
      page.on("pageerror", e => seen.push(label + " pageerror: " + e.message));
      page.on("console", m => {
        if (m.type() === "error") seen.push(label + " console: " + m.text());
      });
      page.on("request", r => {
        if (!r.url().startsWith("http://127.0.0.1:")) seen.push(label + " outside request: " + r.url());
      });

      await page.goto(server.url);
      const input = page.locator("#idle-hours");
      const preview = page.locator("#idle-hours-preview");
      const saveBtn = page.locator("#idle-save");
      await preview.waitFor();

      // Saved state preview (default 22:00-08:00).
      const initialText = await preview.textContent();
      assert.match(initialText, /已保存规则预览/);
      assert.match(initialText, /00:00–08:00/);
      assert.match(initialText, /22:00–24:00/);
      assert.match(initialText, /10 小时 0 分钟/);
      assert.match(initialText, /卖家机器本地钟表时间/);
      assert.match(initialText, /不假定与当前浏览器同一时区/);
      assert.match(initialText, /不做客户端时间倒计时/);
      assert.match(initialText, /仍需开启并授权闲时出售/);
      assert.equal(await preview.locator("[data-until]").count(), 0);
      assert.equal(await saveBtn.isEnabled(), true);
      await checkLayoutAndContrast(page, label + " saved");

      // Record requests/storage before keyboard editing across all cases.
      const reqCountBefore = server.requests.length;

      // Blank -> all day draft.
      await replaceByKeyboard(page, "");
      const blankText = await preview.textContent();
      assert.match(blankText, /草稿预览（未保存）/);
      assert.match(blankText, /00:00–24:00/);
      assert.match(blankText, /24 小时 0 分钟（全天）/);
      assert.equal(await saveBtn.isEnabled(), true);
      await checkLayoutAndContrast(page, label + " draft-all-day");

      // Adjacent + overlapping dedup.
      await replaceByKeyboard(page, "08:00-12:00, 12:00-14:00, 10:00-15:30");
      const mergeText = await preview.textContent();
      assert.match(mergeText, /08:00–15:30/);
      assert.match(mergeText, /7 小时 30 分钟/);
      assert.match(mergeText, /自动合并/);
      assert.equal(await saveBtn.isEnabled(), true);

      // Same start/end -> 24h.
      await replaceByKeyboard(page, "08:00-08:00");
      const sameText = await preview.textContent();
      assert.match(sameText, /00:00–24:00/);
      assert.match(sameText, /24 小时 0 分钟（全天）/);
      assert.match(sameText, /起止时刻相同/);

      // Invalid inputs: friendly notice, aria-invalid="true", save disabled, NEVER all-day.
      const badList = [
        ",",
        "22:00-24:00",
        "8:00-12:00",
        "22:00-08:00,",
        "00:00-01:00,01:00-02:00,02:00-03:00,03:00-04:00,04:00-05:00,05:00-06:00,06:00-07:00,07:00-08:00,08:00-09:00,09:00-10:00,10:00-11:00",
      ];
      for (const bad of badList) {
        await replaceByKeyboard(page, bad);
        assert.equal(await input.getAttribute("aria-invalid"), "true", label + " aria-invalid for " + bad);
        assert.equal(await saveBtn.isEnabled(), false, label + " save must be disabled for " + bad);
        const txt = await preview.textContent();
        assert.match(txt, /草稿输入无效（无法保存）/);
        assert.match(txt, /不会按全天处理/);
        assert.ok(!/每日合计|24 小时/.test(txt), label + " invalid input must not display all-day duration: " + bad);
      }
      await checkLayoutAndContrast(page, label + " invalid");

      // Zero extra requests or storage writes during all keyboard previews.
      assert.equal(server.requests.length, reqCountBefore, label + " editing sent unexpected HTTP requests");
      const storage = await page.evaluate(() => ({
        localKeys: Object.keys(localStorage),
        sessionKeys: Object.keys(sessionStorage),
      }));
      assert.deepEqual(storage.localKeys, [], label + " localStorage must remain empty");
      assert.deepEqual(storage.sessionKeys, ["key"], label + " sessionStorage must only hold key");

      if (label === "desktop") {
        // Preserved save / allow / revoke flow.
        await replaceByKeyboard(page, "21:00-07:30, 12:00-13:00");
        assert.equal(await saveBtn.isEnabled(), true);
        await saveBtn.click();
        const saveDialog = page.locator("dialog");
        await saveDialog.getByRole("checkbox").check();
        await saveDialog.getByRole("button", {name: "保存"}).click();
        await page.waitForFunction(() => {
          const p = document.querySelector("#idle-hours-preview");
          return p && p.textContent.includes("已保存规则预览") && p.textContent.includes("21:00–24:00");
        });
        const idlePosts = server.requests.filter(r => r.path === "/api/idle");
        assert.equal(idlePosts.length, 1);
        assert.deepEqual(idlePosts[0].body.hours, ["21:00-07:30", "12:00-13:00"]);

        // Authorize
        await page.getByRole("button", {name: "授权闲时出售"}).click();
        const allowDialog = page.locator("dialog");
        await allowDialog.getByRole("checkbox").check();
        await allowDialog.getByRole("button", {name: "授权"}).click();
        await page.getByRole("button", {name: "撤销授权"}).waitFor();
        assert.equal(server.requests.filter(r => r.path === "/api/idle-allow").length, 1);

        // Revoke
        await page.getByRole("button", {name: "撤销授权"}).click();
        await page.getByRole("button", {name: "授权闲时出售"}).waitFor();
        assert.equal(server.requests.filter(r => r.path === "/api/idle-revoke").length, 1);
      }

      await context.close();
    }
    assert.deepEqual(seen, [], "unexpected browser errors or requests: " + seen.join(" | "));
    console.log("ok");
  } finally {
    await browser.close();
    await server.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
