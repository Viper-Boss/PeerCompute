// Run: node tests/idle_status_ui_browser.cjs src/peercompute/web
// Optional Playwright Chromium test at 1280px & 390px viewports.
// Exits 78 with OPTIONAL_DEP_MISSING:playwright or OPTIONAL_DEP_MISSING:chromium
// ONLY when that optional dependency is absent; never masks real errors.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

function missingPlaywright(err) {
  return Boolean(
    err &&
      err.code === "MODULE_NOT_FOUND" &&
      /Cannot find module ['"]playwright['"]/.test(String(err.message || ""))
  );
}

function missingChromium(err) {
  const msg = String((err && err.message) || "");
  return /Executable doesn't exist|Please run the following command to download new browsers|browserType\.launch:\s*Executable/i.test(msg);
}

let playwright;
try {
  playwright = require("playwright");
} catch (err) {
  if (missingPlaywright(err)) {
    process.stderr.write("OPTIONAL_DEP_MISSING:playwright\n");
    process.exit(78);
  }
  throw err;
}

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
};

function makeState(idleOverrides = {}, pendingReleases = 0) {
  return {
    status: {
      paused: false,
      seller: "0x1111111111111111111111111111111111111111",
      balance: "1000000",
      quotes: {open: Boolean(idleOverrides.open), reason: idleOverrides.open ? null : "paused", explanation: null},
      recovery: {checked: true, waiting: {}},
      capacity: {
        open_orders: {used: 0, limit: 4, free: 4},
        inference: {used: 0, reserved: 0, limit: 2, free: 2, pending_releases: pendingReleases},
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
        listing_changes_limit: 2,
        listing_budget_exhausted: false,
        status_reasons: ["outside_hours"],
        ...idleOverrides,
      },
    },
    owner: {
      version: 1,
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

async function runViewport(browser, baseUrl, viewport, setState) {
  const context = await browser.newContext({viewport});
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", err => errors.push("pageerror: " + err.message));
  page.on("console", msg => {
    if (msg.type() === "error") errors.push("console.error: " + msg.text());
  });

  const assertNoOverflow = async label => {
    const info = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    assert.ok(
      info.scrollWidth <= info.innerWidth,
      `${viewport.width}px overflow on ${label}: scrollWidth=${info.scrollWidth} > innerWidth=${info.innerWidth}`
    );
  };

  try {
    setState(makeState({open: false, status_reasons: ["outside_hours"], listing_changes_today: 0, listing_changes_limit: 2}));
    await page.goto(baseUrl + "/#key=test-key", {waitUntil: "networkidle"});
    await page.waitForFunction(() => document.querySelector("#live").innerText.includes("不在允许的时段"), {timeout: 10000});
    await assertNoOverflow("outside_hours");

    // Enter unsaved draft in #idle hours input; polling must never clobber it.
    const hours = page.locator('#idle input[placeholder="22:00-08:00"]');
    await hours.waitFor({state: "visible"});
    await hours.fill("01:30-04:30");

    const steps = [
      {
        label: "releasing_and_shared_in_use",
        state: makeState({
          open: false,
          reasons: ["outside the hours"], // kept identical to prove status_reasons triggers refresh
          status_reasons: ["releasing", "shared_hardware_in_use"],
          releasing: true,
          handoff_complete: false,
          listing_changes_today: 1,
          listing_changes_limit: 2,
          listing_budget_exhausted: false,
        }, 2),
        mustInclude: ["正在释放此前的预留", "共用的硬件正忙", "释放中（待释放 2 笔，尚未交还完成）", "1 / 2 次（仅用于自动挂牌/下架）"],
        mustExclude: [],
      },
      {
        label: "manual_pause_and_budget_exhausted",
        state: makeState({
          open: false,
          reasons: ["outside the hours"],
          status_reasons: ["manual_pause", "outside_hours", "listing_budget_exhausted"],
          releasing: false,
          handoff_complete: true,
          listing_changes_today: 2,
          listing_changes_limit: 2,
          listing_budget_exhausted: true,
        }, 0),
        mustInclude: ["你已手动暂停", "不在允许的时段", "已停止接单，预约已释放。已付款的任务可能仍在运行。", "2 / 2 次（已达上限，仅影响自动挂牌/下架）", "不决定是否暂停接单"],
        mustExclude: [],
      },
      {
        label: "open_with_budget_exhausted",
        state: makeState({
          open: true,
          reasons: [],
          status_reasons: ["listing_budget_exhausted"],
          releasing: false,
          handoff_complete: false,
          listing_changes_today: 2,
          listing_changes_limit: 2,
          listing_budget_exhausted: true,
        }, 0),
        mustInclude: ["自动接单已开放", "空闲开放中", "不影响继续接单"],
        mustExclude: ["闲时出售暂未开放"],
      },
      {
        label: "pool_unavailable_and_unknown_code",
        state: makeState({
          open: false,
          reasons: [],
          status_reasons: ["shared_pool_unavailable", "SECRET_UNKNOWN_CODE_73"],
          releasing: false,
          handoff_complete: true,
        }, 0),
        mustInclude: ["共享硬件状态不可读取", "其他未识别条件"],
        mustExclude: ["SECRET_UNKNOWN_CODE_73", "共用的硬件正忙"],
      },
      {
        label: "chain_unreachable",
        state: makeState({
          open: false,
          reasons: [],
          status_reasons: ["chain_unreachable"],
          releasing: false,
          handoff_complete: true,
        }, 0),
        mustInclude: ["测试链连不上"],
        mustExclude: ["你已手动暂停", "管理端口已断开"],
      },
      {
        label: "owner_unreachable",
        state: makeState({
          open: false,
          reasons: [],
          status_reasons: ["owner_unreachable"],
          releasing: false,
          handoff_complete: true,
        }, 0),
        mustInclude: ["管理端口已断开"],
        mustExclude: ["你已手动暂停", "测试链连不上"],
      },
    ];

    for (const step of steps) {
      setState(step.state);
      await page.waitForFunction(
        expected => {
          const text = document.querySelector("#live").innerText;
          return expected.every(s => text.includes(s));
        },
        step.mustInclude,
        {timeout: 12000}
      );
      const liveText = await page.locator("#live").innerText();
      const bodyText = await page.locator("body").innerText();
      for (const forbidden of step.mustExclude) {
        assert.ok(!bodyText.includes(forbidden), `${viewport.width}px ${step.label}: leaked ${forbidden}`);
      }
      assert.ok(step.mustInclude.every(s => liveText.includes(s)), `${viewport.width}px ${step.label}: missing expected text`);
      assert.equal(await hours.inputValue(), "01:30-04:30", `${viewport.width}px ${step.label}: unsaved #idle draft clobbered`);
      await assertNoOverflow(step.label);
    }

    assert.deepEqual(errors, [], `${viewport.width}px browser errors: ${errors.join("; ")}`);
  } finally {
    await context.close();
  }
}

(async () => {
  const webDir = process.argv[2];
  let browser;
  try {
    browser = await playwright.chromium.launch();
  } catch (err) {
    if (missingChromium(err)) {
      process.stderr.write("OPTIONAL_DEP_MISSING:chromium\n");
      process.exit(78);
    }
    throw err;
  }

  let current1280 = makeState();
  let current390 = makeState();
  const server = http.createServer((req, res) => {
    const reqUrl = new URL(req.url, "http://127.0.0.1");
    if (reqUrl.pathname === "/api/state") {
      const vp = reqUrl.searchParams.get("vp");
      res.writeHead(200, {"content-type": "application/json"});
      res.end(JSON.stringify(vp === "390" ? current390 : current1280));
      return;
    }
    if (reqUrl.pathname === "/api/cases") {
      res.writeHead(200, {"content-type": "application/json"});
      res.end(JSON.stringify({orders: [], running: [], total: 0}));
      return;
    }
    if (reqUrl.pathname === "/" || reqUrl.pathname === "/console.html") {
      res.writeHead(200, {"content-type": MIME[".html"]});
      res.end(fs.readFileSync(path.join(webDir, "console.html")));
      return;
    }
    if (reqUrl.pathname.startsWith("/static/")) {
      const name = path.basename(reqUrl.pathname);
      const target = path.join(webDir, name);
      if (fs.existsSync(target) && fs.statSync(target).isFile()) {
        res.writeHead(200, {"content-type": MIME[path.extname(name)] || "application/octet-stream"});
        res.end(fs.readFileSync(target));
        return;
      }
    }
    res.writeHead(404);
    res.end("not found");
  });

  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const {port} = server.address();
  try {
    // Route each context's /api/state to its own state slot so 1280 & 390 run in parallel cleanly.
    const baseUrl = `http://127.0.0.1:${port}`;
    const runOne = async (viewport, setState, tag) => {
      const context = await browser.newContext({viewport});
      await context.route("**/api/state", route => route.continue({url: `${baseUrl}/api/state?vp=${tag}`}));
      const patchedBrowser = {newContext: async () => context};
      await runViewport(patchedBrowser, baseUrl, viewport, setState);
    };
    await Promise.all([
      runOne({width: 1280, height: 800}, s => { current1280 = s; }, "1280"),
      runOne({width: 390, height: 844}, s => { current390 = s; }, "390"),
    ]);
    console.log("ok");
  } finally {
    await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
