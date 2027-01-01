// Run: node tests/idle_market_visibility_browser.cjs src/peercompute/web
// Optional Playwright Chromium test at 390x844 and 1280x900 viewports over loopback only.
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

const FUTURE_UNTIL = 1893456000;

function makeListing(name, state, revision = 1) {
  return {
    name,
    state,
    revision,
    up_to_date: true,
    expires_at: FUTURE_UNTIL,
  };
}

function makeOrder(id = "0x" + "cd".repeat(32)) {
  return {
    order: id,
    state: "running",
    buyer: "0x222222",
    amount: "100000",
    fee: "5000",
    net: "95000",
    until: FUTURE_UNTIL,
  };
}

function makeState({
  paused = false,
  quotesOpen = false,
  quotesReason = "paused",
  idleOverrides = {},
  market = true,
  listings = [],
  orders = [],
} = {}) {
  const owner = {
    version: 1,
    price: "100000",
    pricing: null,
    market,
    orders,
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
  };
  if (listings !== "__OMIT__") owner.listings = listings;
  return {
    status: {
      paused,
      seller: "0x1111111111111111111111111111111111111111",
      balance: "1000000",
      quotes: {open: quotesOpen, reason: quotesOpen ? null : quotesReason, explanation: null},
      recovery: {checked: true, waiting: {}},
      capacity: {
        open_orders: {used: orders.length, limit: 4, free: 4 - orders.length},
        inference: {used: 0, reserved: 0, limit: 2, free: 2, pending_releases: 0},
      },
      price: {price: "100000", source: "fixed", status: "ok"},
      speed: {simulated: true, answers: 0, published: false},
      queue: null,
      announced: null,
      fleet: null,
      metered: null,
      staged: null,
      idle: {
        open: quotesOpen,
        reasons: [],
        simulated_signals: true,
        releasing: false,
        handoff_complete: !quotesOpen,
        listed_until: null,
        listing_changes_today: 0,
        listing_changes_limit: 3,
        listing_budget_exhausted: false,
        status_reasons: [],
        ...idleOverrides,
      },
    },
    owner,
  };
}

async function runViewport(browser, baseUrl, viewport, tag, setState) {
  const context = await browser.newContext({viewport});
  const externalRequests = [];
  await context.route("**/*", route => {
    const reqUrl = new URL(route.request().url());
    if (reqUrl.hostname !== "127.0.0.1") {
      externalRequests.push(reqUrl.toString());
      return route.abort();
    }
    if (reqUrl.pathname === "/api/state") {
      return route.continue({url: `${baseUrl}/api/state?vp=${tag}`});
    }
    return route.continue();
  });

  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", err => errors.push("pageerror: " + err.message));
  page.on("console", msg => {
    if (msg.type() === "error") errors.push("console.error: " + msg.text());
  });

  const assertNoOverflow = async label => {
    const info = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
    }));
    assert.ok(
      info.scrollWidth <= info.clientWidth,
      `${viewport.width}x${viewport.height} overflow on ${label}: scrollWidth=${info.scrollWidth} > clientWidth=${info.clientWidth}`
    );
  };

  try {
    const dynamicBase = makeState({
      paused: false,
      quotesOpen: true,
      orders: [],
      idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
    });

    const steps = [
      {
        label: "case_c_active_listed_null_until",
        state: makeState({
          paused: false,
          quotesOpen: true,
          listings: [makeListing("chat", "active", 1)],
          idleOverrides: {open: true, listed_until: null, handoff_complete: false, status_reasons: []},
        }),
        liveInclude: ["正在接单", "已在市场挂牌", "有效挂牌 1 项（市场可发现，也支持直连）"],
        liveExclude: ["未在市场挂牌"],
        incomeInclude: ["没有在途订单。有买家付款后会出现在这里。"],
      },
      {
        label: "case_b6_withdrawn_stale_until_open_budget_exhausted",
        state: makeState({
          paused: false,
          quotesOpen: true,
          listings: [makeListing("chat", "withdrawn", 2)],
          idleOverrides: {
            open: true,
            listed_until: FUTURE_UNTIL,
            handoff_complete: false,
            status_reasons: ["listing_budget_exhausted"],
            listing_changes_today: 3,
            listing_changes_limit: 3,
            listing_budget_exhausted: true,
          },
        }),
        liveInclude: [
          "正在接单",
          "未在市场挂牌",
          "当前未在市场挂牌（市场列表不可见；已知直连地址仍可下单）",
          "3 / 3 次（已达上限，仅影响自动挂牌/下架）",
          "不影响继续接单",
        ],
        liveExclude: ["已在市场挂牌"],
        incomeInclude: ["没有在途订单。当前未在市场挂牌，市场列表看不到你；但本机仍在接单，已知直连地址的买家仍可下单。"],
      },
      {
        label: "case_b1_withdrawn_manual_pause_budget_exhausted",
        state: makeState({
          paused: true,
          quotesOpen: false,
          quotesReason: "paused",
          listings: [makeListing("chat", "withdrawn", 3)],
          idleOverrides: {
            open: false,
            listed_until: FUTURE_UNTIL,
            handoff_complete: true,
            status_reasons: ["manual_pause", "listing_budget_exhausted"],
            listing_changes_today: 3,
            listing_changes_limit: 3,
            listing_budget_exhausted: true,
          },
        }),
        liveInclude: [
          "已暂停",
          "未在市场挂牌",
          "你已手动暂停",
          "3 / 3 次（已达上限，仅影响自动挂牌/下架）",
          "不决定是否暂停接单",
        ],
        liveExclude: ["已在市场挂牌"],
        incomeInclude: ["没有在途订单。当前未在市场挂牌，且暂不接新单。"],
      },
      {
        label: "case_a_active_null_until_manual_pause",
        state: makeState({
          paused: true,
          quotesOpen: false,
          quotesReason: "paused",
          listings: [makeListing("chat", "active", 4)],
          idleOverrides: {open: false, listed_until: null, handoff_complete: true, status_reasons: ["manual_pause"]},
        }),
        liveInclude: ["已暂停", "已在市场挂牌", "有效挂牌 1 项（当前暂不接单）"],
        liveExclude: ["未在市场挂牌"],
        incomeInclude: ["没有在途订单。当前暂不接新单。"],
      },
      {
        label: "unknown_null_listings_stale_until_open",
        state: makeState({
          paused: false,
          quotesOpen: true,
          listings: null,
          idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
        }),
        liveInclude: ["正在接单", "市场挂牌未知", "暂无法核实市场挂牌状态；当前仍在接单，已知直连地址仍可下单"],
        liveExclude: ["已在市场挂牌"],
        incomeInclude: ["没有在途订单。当前无法核实市场挂牌状态；本机仍在接单，已知直连地址的买家仍可下单。"],
      },
      {
        label: "direct_mode_open",
        state: makeState({
          paused: false,
          quotesOpen: true,
          market: false,
          listings: null,
          idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
        }),
        liveInclude: ["正在接单", "直连模式", "直连模式，无市场挂牌（可直连下单）"],
        liveExclude: ["已在市场挂牌", "市场挂牌未知"],
        incomeInclude: ["没有在途订单。直连模式无市场挂牌，有买家通过直连付款后会出现在这里。"],
      },
      {
        label: "direct_mode_paused",
        state: makeState({
          paused: true,
          quotesOpen: false,
          quotesReason: "paused",
          market: false,
          listings: null,
          idleOverrides: {open: false, handoff_complete: true, status_reasons: ["manual_pause"]},
        }),
        liveInclude: ["已暂停", "直连模式", "直连模式，无市场挂牌（暂不接单）"],
        liveExclude: ["已在市场挂牌"],
        incomeInclude: ["没有在途订单。直连模式无市场挂牌，当前暂不接新单。"],
      },
      // Listings-only dynamic refresh sequence: active -> withdrawn -> null -> active
      {
        label: "dyn_1_active",
        state: {
          status: JSON.parse(JSON.stringify(dynamicBase.status)),
          owner: {...JSON.parse(JSON.stringify(dynamicBase.owner)), listings: [makeListing("chat", "active", 10)]},
        },
        liveInclude: ["已在市场挂牌"],
        liveExclude: ["未在市场挂牌", "市场挂牌未知"],
        incomeInclude: ["没有在途订单。有买家付款后会出现在这里。"],
      },
      {
        label: "dyn_2_withdrawn",
        state: {
          status: JSON.parse(JSON.stringify(dynamicBase.status)),
          owner: {...JSON.parse(JSON.stringify(dynamicBase.owner)), listings: [makeListing("chat", "withdrawn", 11)]},
        },
        liveInclude: ["未在市场挂牌"],
        liveExclude: ["已在市场挂牌", "市场挂牌未知"],
        incomeInclude: ["没有在途订单。当前未在市场挂牌，市场列表看不到你；但本机仍在接单，已知直连地址的买家仍可下单。"],
      },
      {
        label: "dyn_3_null",
        state: {
          status: JSON.parse(JSON.stringify(dynamicBase.status)),
          owner: {...JSON.parse(JSON.stringify(dynamicBase.owner)), listings: null},
        },
        liveInclude: ["市场挂牌未知"],
        liveExclude: ["已在市场挂牌", "未在市场挂牌"],
        incomeInclude: ["没有在途订单。当前无法核实市场挂牌状态；本机仍在接单，已知直连地址的买家仍可下单。"],
      },
      {
        label: "dyn_4_active_again",
        state: {
          status: JSON.parse(JSON.stringify(dynamicBase.status)),
          owner: {...JSON.parse(JSON.stringify(dynamicBase.owner)), listings: [makeListing("chat", "active", 12)]},
        },
        liveInclude: ["已在市场挂牌"],
        liveExclude: ["未在市场挂牌", "市场挂牌未知"],
        incomeInclude: ["没有在途订单。有买家付款后会出现在这里。"],
      },
      {
        label: "non_empty_orders_still_shows_unlisted",
        state: makeState({
          paused: false,
          quotesOpen: true,
          listings: [makeListing("chat", "withdrawn", 13)],
          orders: [makeOrder()],
          idleOverrides: {open: true, listed_until: FUTURE_UNTIL, handoff_complete: false, status_reasons: []},
        }),
        liveInclude: ["正在接单", "未在市场挂牌", "当前未在市场挂牌（市场列表不可见；已知直连地址仍可下单）"],
        liveExclude: ["已在市场挂牌"],
        incomeInclude: ["推理中"],
      },
    ];

    setState(steps[0].state);
    await page.goto(baseUrl + "/#key=test-key", {waitUntil: "networkidle"});

    for (const step of steps) {
      setState(step.state);
      await page.waitForFunction(
        ({liveInc, liveExc, incInc}) => {
          const liveText = document.querySelector("#live").innerText;
          const incText = document.querySelector("#income").innerText;
          return (
            liveInc.every(s => liveText.includes(s)) &&
            liveExc.every(s => !liveText.includes(s)) &&
            incInc.every(s => incText.includes(s))
          );
        },
        {liveInc: step.liveInclude, liveExc: step.liveExclude, incInc: step.incomeInclude},
        {timeout: 12000}
      );
      await assertNoOverflow(step.label);
    }

    assert.deepEqual(externalRequests, [], `${viewport.width}x${viewport.height} unexpected external requests: ${externalRequests.join(", ")}`);
    assert.deepEqual(errors, [], `${viewport.width}x${viewport.height} browser errors: ${errors.join("; ")}`);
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
  const baseUrl = `http://127.0.0.1:${port}`;
  try {
    await Promise.all([
      runViewport(browser, baseUrl, {width: 1280, height: 900}, "1280", s => { current1280 = s; }),
      runViewport(browser, baseUrl, {width: 390, height: 844}, "390", s => { current390 = s; }),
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
