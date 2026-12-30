// Standalone Playwright regression test for the 7-item seller console top navigation bar.
// Serves real files from src/peercompute/web/ on 127.0.0.1 with minimal fictional fixtures,
// then checks 320 / 375 / 390 / 1280 widths for:
//   - per-item bounding box & text glyph bounds inside nav and viewport (never clipped or truncated)
//   - no nav horizontal overflow (not merely page scrollWidth)
//   - no pairwise sibling overlap, >= 44px touch height, >= 15px font size
//   - full keyboard Tab reachability, visible non-clipped focus outline, Enter navigation
//   - click reachability and aria-current="location" selected state
//   - WCAG AA contrast inside <header>
//   - resilience with longer English-length labels (simulated in-memory)
//
// Usage:
//   NODE_PATH=<pw-node-modules> PLAYWRIGHT_BROWSERS_PATH=<browsers> node tests/seller_nav_browser.cjs [--pictures <dir>]
"use strict";

const assert = require("node:assert/strict");
const {execSync} = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const {contrast} = require("./browser_help.cjs");

function loadPlaywright() {
  try {
    return require("playwright");
  } catch {
    return require(path.join(execSync("npm root -g", {encoding: "utf8"}).trim(), "playwright"));
  }
}

const WEB_DIR = path.resolve(__dirname, "..", "src", "peercompute", "web");
const WIDTHS = [320, 375, 390, 1280];
const EXPECTED_HREFS = ["#live", "#income", "#price", "#cap", "#idle", "#listings", "#cases"];
const EN_LABELS = [
  "Orders",
  "Income",
  "Pricing",
  "Loss Limits",
  "Idle Selling",
  "Listings",
  "Rejections & Appeals",
];
const MIME = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
};

const FIXTURE_STATE = {
  status: {
    balance: "538562",
    seller: "0x" + "1".repeat(40),
    paused: false,
    quotes: {open: true, reason: null},
    recovery: null,
    capacity: {
      inference: {used: 0, reserved: 0, free: 1, limit: 1},
      open_orders: {used: 0, limit: 1000},
    },
    fleet: null,
    idle: null,
    price: {price: "250001", source: "file", status: "ok"},
    speed: {simulated: true, answers: 4, first_char_ms: 2, chars_per_s: 9166.7, published: false},
    queue: null,
    announced: {offered: true, listings: []},
    metered: null,
    staged: null,
  },
  owner: {
    version: 1,
    market: true,
    price: "250001",
    pricing: null,
    idle: null,
    listings: [],
    income: {
      as_of: 1700000000,
      block: 1,
      earned: {net: "538562", fee: "5440", last_day: "538562", orders: 2, rejected: 0, refunded: 0, kept: "0"},
      waiting: {net: "0", orders: 0, claim_from: null},
      working: {at_most: "0", orders: 0},
    },
    orders: [],
    limits: null,
    sending: false,
  },
};

function startFixtureServer() {
  const server = http.createServer((req, res) => {
    const reqUrl = new URL(req.url || "/", "http://127.0.0.1");
    const pathname = reqUrl.pathname;
    if (pathname === "/api/state") {
      res.writeHead(200, {"content-type": "application/json; charset=utf-8"});
      res.end(JSON.stringify(FIXTURE_STATE));
      return;
    }
    if (pathname === "/api/cases") {
      res.writeHead(200, {"content-type": "application/json; charset=utf-8"});
      res.end(JSON.stringify({cases: [], orders: []}));
      return;
    }
    let filePath = null;
    if (pathname === "/") {
      filePath = path.join(WEB_DIR, "console.html");
    } else if (pathname.startsWith("/static/")) {
      const name = path.basename(pathname);
      if (["ui.css", "ui.js", "case.js", "console.js"].includes(name)) {
        filePath = path.join(WEB_DIR, name);
      }
    }
    if (!filePath || !fs.existsSync(filePath)) {
      res.writeHead(404, {"content-type": "text/plain; charset=utf-8"});
      res.end("not found");
      return;
    }
    const ext = path.extname(filePath);
    res.writeHead(200, {"content-type": MIME[ext] || "application/octet-stream"});
    res.end(fs.readFileSync(filePath));
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const {port} = server.address();
      resolve({server, url: `http://127.0.0.1:${port}/#key=test-local-only`});
    });
  });
}

function parseArgs(argv) {
  let pictures = null;
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === "--pictures" && argv[i + 1]) {
      pictures = path.resolve(argv[++i]);
    }
  }
  return {pictures};
}

async function inspectNavGeometry(page) {
  return page.evaluate(() => {
    const nav = document.querySelector("header nav");
    const header = document.querySelector("header");
    const navRect = nav.getBoundingClientRect();
    const headerRect = header.getBoundingClientRect();
    const links = [...nav.querySelectorAll("a")];
    const items = links.map((a) => {
      const rect = a.getBoundingClientRect();
      const style = getComputedStyle(a);
      const range = document.createRange();
      range.selectNodeContents(a);
      const textRects = [...range.getClientRects()].filter((r) => r.width > 0 && r.height > 0);
      const textLeft = textRects.length ? Math.min(...textRects.map((r) => r.left)) : rect.left;
      const textRight = textRects.length ? Math.max(...textRects.map((r) => r.right)) : rect.right;
      const textTop = textRects.length ? Math.min(...textRects.map((r) => r.top)) : rect.top;
      const textBottom = textRects.length ? Math.max(...textRects.map((r) => r.bottom)) : rect.bottom;
      return {
        text: a.textContent.trim(),
        href: a.getAttribute("href"),
        ariaCurrent: a.getAttribute("aria-current"),
        left: rect.left,
        right: rect.right,
        top: rect.top,
        bottom: rect.bottom,
        width: rect.width,
        height: rect.height,
        scrollWidth: a.scrollWidth,
        clientWidth: a.clientWidth,
        fontSize: parseFloat(style.fontSize),
        textOverflow: style.textOverflow,
        textLeft,
        textRight,
        textTop,
        textBottom,
      };
    });
    const overlaps = [];
    for (let i = 0; i < items.length; i++) {
      for (let j = i + 1; j < items.length; j++) {
        const A = items[i];
        const B = items[j];
        const xGap = Math.min(A.right, B.right) - Math.max(A.left, B.left);
        const yGap = Math.min(A.bottom, B.bottom) - Math.max(A.top, B.top);
        if (xGap > 1 && yGap > 1) {
          overlaps.push(`${A.text} <-> ${B.text}`);
        }
      }
    }
    return {
      innerWidth: window.innerWidth,
      docScrollWidth: document.documentElement.scrollWidth,
      headerOverflowX: getComputedStyle(header).overflowX,
      navOverflowX: getComputedStyle(nav).overflowX,
      navScrollWidth: nav.scrollWidth,
      navClientWidth: nav.clientWidth,
      navLeft: navRect.left,
      navRight: navRect.right,
      headerBottom: headerRect.bottom,
      items,
      overlaps,
    };
  });
}

function checkGeometry(geo, label, problems) {
  if (geo.docScrollWidth > geo.innerWidth) {
    problems.push(`[${label}] document scrollWidth ${geo.docScrollWidth} > innerWidth ${geo.innerWidth}`);
  }
  if (geo.navScrollWidth > geo.navClientWidth + 0.5) {
    problems.push(`[${label}] nav overflows horizontally (scrollWidth ${geo.navScrollWidth} > clientWidth ${geo.navClientWidth})`);
  }
  if (geo.overlaps.length > 0) {
    problems.push(`[${label}] overlapping nav links: ${geo.overlaps.join(", ")}`);
  }
  if (geo.items.length !== EXPECTED_HREFS.length) {
    problems.push(`[${label}] expected ${EXPECTED_HREFS.length} nav links, got ${geo.items.length}`);
  }
  for (const item of geo.items) {
    if (item.right > geo.innerWidth + 0.5 || item.left < -0.5) {
      problems.push(`[${label}] "${item.text}" box outside viewport [${item.left.toFixed(1)}, ${item.right.toFixed(1)}] vs [0, ${geo.innerWidth}]`);
    }
    if (item.textRight > geo.innerWidth + 0.5 || item.textLeft < -0.5) {
      problems.push(`[${label}] "${item.text}" text clipped by viewport [${item.textLeft.toFixed(1)}, ${item.textRight.toFixed(1)}] vs [0, ${geo.innerWidth}]`);
    }
    if (item.textRight > geo.navRight + 0.5 || item.textLeft < geo.navLeft - 0.5) {
      problems.push(`[${label}] "${item.text}" text clipped by nav [${item.textLeft.toFixed(1)}, ${item.textRight.toFixed(1)}] vs [${geo.navLeft.toFixed(1)}, ${geo.navRight.toFixed(1)}]`);
    }
    if (item.scrollWidth > item.clientWidth + 0.5 || item.textOverflow === "ellipsis") {
      problems.push(`[${label}] "${item.text}" truncated (scrollWidth=${item.scrollWidth}, clientWidth=${item.clientWidth}, textOverflow=${item.textOverflow})`);
    }
    if (item.fontSize < 15) {
      problems.push(`[${label}] "${item.text}" fontSize shrunk to ${item.fontSize}px (< 15px)`);
    }
    if (item.height < 44) {
      problems.push(`[${label}] "${item.text}" height ${item.height.toFixed(1)}px (< 44px)`);
    }
  }
}

async function checkFocusAndKeyboard(page, label, problems) {
  await page.locator("a.skip").focus();
  for (let i = 0; i < EXPECTED_HREFS.length; i++) {
    await page.keyboard.press("Tab");
    const info = await page.evaluate(() => {
      const a = document.activeElement;
      if (!a || !a.matches("header nav a")) return null;
      const rect = a.getBoundingClientRect();
      const style = getComputedStyle(a);
      const outlineW = parseFloat(style.outlineWidth) || 0;
      const outlineOffset = Math.max(0, parseFloat(style.outlineOffset) || 0);
      const pad = outlineW + outlineOffset;
      const clippedBy = [];
      for (let p = a.parentElement; p && p !== document.documentElement; p = p.parentElement) {
        const ps = getComputedStyle(p);
        if (["hidden", "clip", "scroll", "auto"].includes(ps.overflowX)) {
          const pr = p.getBoundingClientRect();
          if (rect.left - pad < pr.left - 0.5 || rect.right + pad > pr.right + 0.5) {
            clippedBy.push(`${p.tagName.toLowerCase()}(overflowX=${ps.overflowX})`);
          }
        }
        if (["hidden", "clip", "scroll", "auto"].includes(ps.overflowY)) {
          const pr = p.getBoundingClientRect();
          if (rect.top - pad < pr.top - 0.5 || rect.bottom + pad > pr.bottom + 0.5) {
            clippedBy.push(`${p.tagName.toLowerCase()}(overflowY=${ps.overflowY})`);
          }
        }
      }
      return {
        text: a.textContent.trim(),
        href: a.getAttribute("href"),
        outlineStyle: style.outlineStyle,
        outlineWidth: outlineW,
        left: rect.left - pad,
        right: rect.right + pad,
        innerWidth: window.innerWidth,
        clippedBy,
      };
    });
    if (!info) {
      problems.push(`[${label}] Tab #${i + 1} did not reach expected nav link ${EXPECTED_HREFS[i]}`);
      continue;
    }
    if (info.href !== EXPECTED_HREFS[i]) {
      problems.push(`[${label}] Tab #${i + 1} focused ${info.href}, expected ${EXPECTED_HREFS[i]}`);
    }
    if (info.outlineStyle === "none" || info.outlineWidth < 2) {
      problems.push(`[${label}] "${info.text}" focus outline missing/too thin (${info.outlineStyle}, ${info.outlineWidth}px)`);
    }
    if (info.left < -0.5 || info.right > info.innerWidth + 0.5) {
      problems.push(`[${label}] "${info.text}" focus ring outside viewport [${info.left.toFixed(1)}, ${info.right.toFixed(1)}] vs [0, ${info.innerWidth}]`);
    }
    if (info.clippedBy.length > 0) {
      problems.push(`[${label}] "${info.text}" focus ring clipped by ${info.clippedBy.join(", ")}`);
    }
  }
  await page.keyboard.press("Enter");
  const enterState = await page.evaluate(() => {
    const casesLink = document.querySelector('header nav a[href="#cases"]');
    return {
      hash: location.hash,
      ariaCurrent: casesLink ? casesLink.getAttribute("aria-current") : null,
    };
  });
  if (enterState.hash !== "#cases") {
    problems.push(`[${label}] pressing Enter on last nav link gave hash=${enterState.hash}, expected #cases`);
  }
  if (enterState.ariaCurrent !== "location") {
    problems.push(`[${label}] after Enter on #cases, aria-current=${JSON.stringify(enterState.ariaCurrent)}, expected "location"`);
  }
}

async function checkClickAndSelectedState(page, label, problems) {
  for (const href of EXPECTED_HREFS) {
    const link = page.locator(`header nav a[href="${href}"]`);
    await link.click();
    const state = await page.evaluate((targetHref) => {
      const targetId = targetHref.slice(1);
      const links = [...document.querySelectorAll("header nav a")];
      const current = links.filter((a) => a.getAttribute("aria-current") === "location").map((a) => a.getAttribute("href"));
      return {
        hash: location.hash,
        current,
        targetExists: Boolean(document.getElementById(targetId)),
      };
    }, href);
    if (!state.targetExists) {
      problems.push(`[${label}] target section ${href} does not exist`);
    }
    if (state.hash !== href) {
      problems.push(`[${label}] clicking ${href} set hash=${state.hash}`);
    }
    if (state.current.length !== 1 || state.current[0] !== href) {
      problems.push(`[${label}] clicking ${href} gave aria-current=${JSON.stringify(state.current)}, expected [${href}]`);
    }
  }
}

async function main() {
  const {pictures} = parseArgs(process.argv.slice(2));
  if (pictures) {
    fs.mkdirSync(pictures, {recursive: true});
  }
  const {chromium} = loadPlaywright();
  const {server, url} = await startFixtureServer();
  const browser = await chromium.launch();
  const allProblems = [];
  const runtimeErrors = [];

  try {
    for (const width of WIDTHS) {
      const context = await browser.newContext({
        viewport: {width, height: 900},
        deviceScaleFactor: 2,
        locale: "zh-CN",
        reducedMotion: "reduce",
      });
      const page = await context.newPage();
      page.on("pageerror", (e) => runtimeErrors.push(`[${width}px] pageerror: ${e.message}`));
      page.on("console", (m) => {
        if (m.type() === "error") runtimeErrors.push(`[${width}px] console.error: ${m.text()}`);
      });
      page.on("request", (r) => {
        if (!r.url().startsWith("http://127.0.0.1:")) {
          runtimeErrors.push(`[${width}px] outside request: ${r.url()}`);
        }
      });

      await page.goto(url);
      await page.locator("#live .panel").first().waitFor({timeout: 10000});

      const zhProblems = [];
      const geo = await inspectNavGeometry(page);
      checkGeometry(geo, `${width}px zh-CN`, zhProblems);

      const headerContrast = await contrast(page, "header");
      if (headerContrast.found.length > 0) {
        zhProblems.push(`[${width}px zh-CN] contrast failures: ${headerContrast.found.join("; ")}`);
      }

      await checkFocusAndKeyboard(page, `${width}px zh-CN`, zhProblems);

      if (pictures) {
        await page.locator('header nav a[href="#cases"]').focus();
        await page.evaluate(() => window.scrollTo(0, 0));
        await page.screenshot({path: path.join(pictures, `seller-nav-${width}-focus.png`), fullPage: false});
      }

      await checkClickAndSelectedState(page, `${width}px zh-CN`, zhProblems);

      // Reset to #live before screenshot
      await page.locator('header nav a[href="#live"]').click();
      await page.evaluate(() => window.scrollTo(0, 0));
      if (pictures) {
        await page.screenshot({path: path.join(pictures, `seller-nav-${width}.png`), fullPage: false});
      }

      // Multi-language resilience: longer English labels in-memory
      const enProblems = [];
      await page.evaluate((labels) => {
        const links = [...document.querySelectorAll("header nav a")];
        links.forEach((a, i) => {
          if (labels[i]) a.textContent = labels[i];
        });
      }, EN_LABELS);
      const enGeo = await inspectNavGeometry(page);
      checkGeometry(enGeo, `${width}px en-labels`, enProblems);
      await checkFocusAndKeyboard(page, `${width}px en-labels`, enProblems);

      if (zhProblems.length === 0 && enProblems.length === 0) {
        console.log(
          `PASS ${width}px: zh nav ${geo.navClientWidth}/${geo.navScrollWidth}px, en nav ${enGeo.navClientWidth}/${enGeo.navScrollWidth}px, contrast>=${headerContrast.lowest}`
        );
      } else {
        console.log(`FAIL ${width}px: ${zhProblems.length} zh-CN issue(s), ${enProblems.length} en-label issue(s)`);
        for (const p of [...zhProblems, ...enProblems]) console.log("  - " + p);
      }
      allProblems.push(...zhProblems, ...enProblems);
      await context.close();
    }
  } finally {
    await browser.close();
    server.close();
  }

  for (const err of runtimeErrors) {
    console.error("RUNTIME:", err);
  }
  assert.deepEqual(runtimeErrors, [], `runtime errors: ${runtimeErrors.join("; ")}`);
  if (allProblems.length > 0) {
    process.exitCode = 1;
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
