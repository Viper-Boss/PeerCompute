// Shared loopback fixture for the dispute pages. Only serve the two pages and their static assets.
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

const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

const {chromium} = playwright;
const WEB_DIR = process.argv[2] || path.resolve(__dirname, "..", "src", "peercompute", "web");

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
  "/static/bill.css": ["bill.css", "text/css; charset=utf-8"],
  "/static/offline.css": ["offline.css", "text/css; charset=utf-8"],
  "/static/statement.css": ["statement.css", "text/css; charset=utf-8"],
  "/static/bill.js": ["bill.js", "text/javascript; charset=utf-8"],
  "/static/offline.js": ["offline.js", "text/javascript; charset=utf-8"],
  "/static/statement.js": ["statement.js", "text/javascript; charset=utf-8"],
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

async function startServer(TEST_KEY) {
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
    if (req.method === "GET" && reqUrl.pathname === "/api/link") {
      res.writeHead(200, {...SECURITY_HEADERS, "content-type": "application/json"});
      res.end(JSON.stringify({state: "online", since: 0}));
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

async function launch() {
  try {
    return await chromium.launch();
  } catch (err) {
    if (isChromiumMissing(err)) {
      process.stderr.write("OPTIONAL_DEP_MISSING:chromium\n");
      process.exit(78);
    }
    throw err;
  }

}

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

async function settle(route, status, body) {
  await route.fulfill({status, contentType: "application/json", body: JSON.stringify(body)});
}

module.exports = {startServer, launch, makeSellerState, makeCasesPayload, makeBuyerOrder, settle};
