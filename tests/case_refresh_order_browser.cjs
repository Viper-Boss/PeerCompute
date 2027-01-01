// Real loopback Chromium test for case.js async display races (AG85 A-D2, AG88).
// Exit code 78 with exact stderr line OPTIONAL_DEP_MISSING:playwright|chromium signals optional dep absence only.
"use strict";

const assert = require("node:assert/strict");
const {startServer, launch, makeSellerState, makeCasesPayload, makeBuyerOrder, settle} = require("./case_browser_support.cjs");
const TEST_KEY = "test-case-refresh-order-key";

const ORDER_A = "0x" + "a".repeat(64);
const ORDER_B = "0x" + "b".repeat(64);

function makeCaseView(order, {
  side = "seller",
  action = "appeal",
  characters = 111,
  state = "Rejected",
  status = "no appeal",
} = {}) {
  return {
    order,
    side,
    state,
    question: "quality",
    status,
    kind: "fixed",
    amount: "1000000",
    clocks: [],
    final: {back: "500000", seller_net: "495000", fee: "5000", adds_up: true, failed_then: {}},
    stakes: null,
    findings: [{kind: "fact", code: "received", basis: "signature", characters}],
    timeline: [{at: 1767225600, by: "buyer", what: "rejected", block: 100, index: 0, digest: "0x1234567890abcdef"}],
    ways: action ? [{open: true, who: side, do: action, until: 1767312000}] : [],
    holds: {files: true, answer: true},
    register: true,
  };
}

async function waitForCount(arr, target, label) {
  const deadline = Date.now() + 5000;
  while (arr.length < target) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${target} ${label} (got ${arr.length})`);
    await new Promise(r => setTimeout(r, 15));
  }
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
    if (m.type() === "error" && !/503|Failed to load resource/.test(m.text())) seen.push("seller console: " + m.text());
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) seen.push("seller outside: " + r.url());
  });

  const casesRoutes = [];
  const viewRoutes = [];
  const checkRoutes = [];

  await page.route("**/api/state", route => settle(route, 200, makeSellerState()));
  await page.route("**/api/cases", route => { casesRoutes.push(route); });
  await page.route("**/api/case", route => {
    const body = JSON.parse(route.request().postData() || "{}");
    viewRoutes.push({route, order: body.order});
  });
  await page.route("**/api/case-check", route => {
    const body = JSON.parse(route.request().postData() || "{}");
    checkRoutes.push({route, order: body.order, files: body.files});
  });

  await page.goto(`${baseUrl}/console#key=${TEST_KEY}`);
  await waitForCount(casesRoutes, 1, "initial /api/cases");
  await settle(casesRoutes[0], 200, makeCasesPayload([
    {order: ORDER_A, amount: "1000000", status: "no appeal"},
    {order: ORDER_B, amount: "2000000", status: "appealed", entries: [{entry: "appeal"}]},
  ]));
  await page.locator("#cases table").waitFor();

  // Case B: overlapping loadCases() where stale list resolves after newer list.
  await page.evaluate(() => { loadCases(); });
  await waitForCount(casesRoutes, 2, "cases B old");
  await page.evaluate(() => { loadCases(); });
  await waitForCount(casesRoutes, 3, "cases B new");

  await settle(casesRoutes[2], 200, makeCasesPayload([
    {order: ORDER_B, amount: "2000000", status: "appealed", entries: [{entry: "appeal"}]},
  ]));
  await page.waitForFunction(() => document.querySelector("#cases").textContent.includes("0xbbbb")
    && !document.querySelector("#cases").textContent.includes("0xaaaa"));
  await settle(casesRoutes[1], 200, makeCasesPayload([
    {order: ORDER_A, amount: "1000000", status: "no appeal"},
  ]));
  await page.waitForTimeout(100);
  const textAfterB = await page.locator("#cases").textContent();
  assert.match(textAfterB, /0xbbbb/);
  assert.doesNotMatch(textAfterB, /0xaaaa/);

  // Case C1: late 503 cannot overlay healthy list.
  await page.evaluate(() => { loadCases(); });
  await waitForCount(casesRoutes, 4, "cases C1 old 503");
  await page.evaluate(() => { loadCases(); });
  await waitForCount(casesRoutes, 5, "cases C1 new ok");

  await settle(casesRoutes[4], 200, makeCasesPayload([
    {order: ORDER_A, amount: "1000000", status: "no appeal"},
    {order: ORDER_B, amount: "2000000", status: "appealed", entries: [{entry: "appeal"}]},
  ]));
  await page.waitForFunction(() => document.querySelector("#cases").textContent.includes("0xaaaa")
    && document.querySelector("#cases").textContent.includes("0xbbbb"));
  await settle(casesRoutes[3], 503, {error: "offline", message: "stale c1 503"});
  await page.waitForTimeout(100);
  assert.equal(await page.locator("#cases .failed").count(), 0);

  // Case C2: late success cannot clear newer 503 banner.
  await page.evaluate(() => { loadCases(); });
  await waitForCount(casesRoutes, 6, "cases C2 old ok");
  await page.evaluate(() => { loadCases(); });
  await waitForCount(casesRoutes, 7, "cases C2 new 503");

  await settle(casesRoutes[6], 503, {error: "offline", message: "newer c2 503"});
  await page.waitForFunction(() => {
    const f = document.querySelector("#cases .failed");
    return f && f.textContent.includes("newer c2 503");
  });
  await settle(casesRoutes[5], 200, makeCasesPayload([
    {order: ORDER_A, amount: "1000000", status: "no appeal"},
  ]));
  await page.waitForTimeout(100);
  assert.equal(await page.locator("#cases .failed").count(), 1);
  assert.match(await page.locator("#cases .failed").textContent(), /newer c2 503/);

  // Recover healthy list with both orders for Case A & D1.
  await page.locator("#cases .failed").getByRole("button", {name: "再试一次"}).click();
  await waitForCount(casesRoutes, 8, "cases recover");
  await settle(casesRoutes[7], 200, makeCasesPayload([
    {order: ORDER_A, amount: "1000000", status: "no appeal"},
    {order: ORDER_B, amount: "2000000", status: "appealed", entries: [{entry: "appeal"}]},
  ]));
  await page.waitForFunction(() => !document.querySelector("#cases .failed"));

  // Case A: open order A, then switch to order B while stale A request is in flight.
  const rows = page.locator("#cases tbody tr");
  await rows.nth(0).getByRole("button", {name: "查看"}).click();
  await waitForCount(viewRoutes, 1, "view A initial");
  await settle(viewRoutes[0].route, 200, makeCaseView(ORDER_A, {side: "seller", action: "appeal", characters: 111}));
  await page.locator(`#cases .case[data-order="${ORDER_A}"]`).waitFor();
  assert.equal(await page.locator("#cases .case").getByRole("button", {name: "申诉", exact: true}).count(), 1);

  // Trigger another slow view for order A, then immediately switch to order B.
  await rows.nth(0).getByRole("button", {name: "查看"}).click();
  await waitForCount(viewRoutes, 2, "view A slow");
  await rows.nth(1).getByRole("button", {name: "查看"}).click();
  await waitForCount(viewRoutes, 3, "view B fast");

  // Immediately before B resolves: stale A button MUST be cleared and loading note visible.
  assert.equal(await page.locator("#cases .case").getByRole("button", {name: "申诉", exact: true}).count(), 0);
  assert.equal(await page.locator("#cases .case").getAttribute("data-order"), ORDER_B);
  assert.match(await page.locator("#cases .case").textContent(), /正在加载争议详情/);

  await settle(viewRoutes[2].route, 200, makeCaseView(ORDER_B, {side: "seller", action: "appeal-withdrawal", characters: 222}));
  await page.waitForFunction(() => document.querySelector("#cases .case").textContent.includes("222 字符"));
  assert.equal(await page.locator("#cases .case").getByRole("button", {name: "撤回申诉", exact: true}).count(), 1);

  // Late A success ignored.
  await settle(viewRoutes[1].route, 200, makeCaseView(ORDER_A, {side: "seller", action: "appeal", characters: 999}));
  await page.waitForTimeout(100);
  assert.equal(await page.locator("#cases .case").getAttribute("data-order"), ORDER_B);
  assert.match(await page.locator("#cases .case").textContent(), /222 字符/);
  assert.doesNotMatch(await page.locator("#cases .case").textContent(), /999 字符/);
  assert.equal(await page.locator("#cases .case").getByRole("button", {name: "申诉", exact: true}).count(), 0);

  // Case D1: overlapping checker() file uploads render ONLY latest with single heading.
  const fileInput = page.locator('#cases .case input[type="file"]');
  await fileInput.setInputFiles({
    name: "evidence-old.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify([{kind: "receipt", seq: 1}])),
  });
  await waitForCount(checkRoutes, 1, "check 1 old");
  await fileInput.setInputFiles({
    name: "evidence-new.json",
    mimeType: "application/json",
    buffer: Buffer.from(JSON.stringify([{kind: "receipt", seq: 2}])),
  });
  await waitForCount(checkRoutes, 2, "check 2 new");

  await settle(checkRoutes[1].route, 200, {
    files: [{file: "receipt", fits: true, why: null, text: "LATEST-BROWSER-CHECK"}],
    findings: [{kind: "fact", code: "as_delivered", basis: "chain"}],
  });
  await page.waitForFunction(() => document.querySelector("#cases .case").textContent.includes("LATEST-BROWSER-CHECK"));
  await settle(checkRoutes[0].route, 200, {
    files: [{file: "receipt", fits: true, why: null, text: "STALE-BROWSER-CHECK"}],
    findings: [{kind: "fact", code: "as_delivered", basis: "chain"}],
  });
  await page.waitForTimeout(100);
  const caseText = await page.locator("#cases .case").textContent();
  assert.equal(caseText.split("这些文件能证明").length - 1, 1, "must have exactly one heading");
  assert.match(caseText, /LATEST-BROWSER-CHECK/);
  assert.doesNotMatch(caseText, /STALE-BROWSER-CHECK/);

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
    if (m.type() === "error" && !/503|Failed to load resource/.test(m.text())) seen.push("buyer console: " + m.text());
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) seen.push("buyer outside: " + r.url());
  });

  const viewRoutes = [];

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
    viewRoutes.push({route, order: match[1]});
  });

  await page.goto(`${baseUrl}/hall#key=${TEST_KEY}`);
  await page.locator("#tab-orders").click();
  await page.locator(`#order-${ORDER_A}`).waitFor();
  await page.locator(`#order-${ORDER_B}`).waitFor();

  // Expand ORDER_B (ended order defaults collapsed unless first).
  await page.locator(`#order-${ORDER_B}`).getByRole("button", {name: /展开/}).click();
  await page.locator(`#order-${ORDER_B}`).getByRole("button", {name: "争议中心"}).waitFor();

  // Case D2 (buyer): open ORDER_A dispute, loadOrders(true) redraws a fresh enabled button while view is in flight,
  // buyer clicks to close -> late responses must be ignored and card stays closed.
  await page.locator(`#order-${ORDER_A}`).getByRole("button", {name: "争议中心"}).click();
  await waitForCount(viewRoutes, 1, "buyer D2 initial open");
  await page.evaluate(() => loadOrders(true));
  await waitForCount(viewRoutes, 2, "buyer D2 poll reopen");
  await page.locator(`#order-${ORDER_A}`).getByRole("button", {name: "争议中心"}).click(); // close via real enabled button
  await settle(viewRoutes[0].route, 200, makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 77}));
  await settle(viewRoutes[1].route, 200, makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 88}));
  await page.waitForTimeout(100);
  assert.equal(await page.locator(`#order-${ORDER_A} .case`).count(), 0, "closed buyer card must stay closed");

  // Buyer close-then-reopen on SAME box element: seq 1 -> close -> seq 2 -> late seq 1 ignored.
  await page.evaluate(order => {
    const box = document.createElement("div");
    box.id = "same-box-reopen";
    document.querySelector(`#order-${order}`).append(box);
    window.__reopenBox = box;
    showCase({order}, box);
  }, ORDER_A);
  await waitForCount(viewRoutes, 3, "buyer reopen seq1");
  await page.evaluate(order => {
    openCases.delete(order);
    window.__reopenBox.className = "";
    window.__reopenBox.replaceChildren();
    showCase({order}, window.__reopenBox);
  }, ORDER_A);
  await waitForCount(viewRoutes, 4, "buyer reopen seq2");

  await settle(viewRoutes[3].route, 200, makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 555}));
  await page.waitForFunction(() => window.__reopenBox && window.__reopenBox.textContent.includes("555 字符"));
  await settle(viewRoutes[2].route, 200, makeCaseView(ORDER_A, {side: "buyer", action: "answer", characters: 111}));
  await page.waitForTimeout(100);
  const reopenedText = await page.evaluate(() => window.__reopenBox.textContent);
  assert.match(reopenedText, /555 字符/);
  assert.doesNotMatch(reopenedText, /111 字符/);
  await page.evaluate(order => {
    openCases.delete(order);
    window.__reopenBox.remove();
    delete window.__reopenBox;
  }, ORDER_A);

  // Two independent buyer cards via real UI buttons loading concurrently -> both render cleanly out of order.
  const btnA = page.locator(`#order-${ORDER_A}`).getByRole("button", {name: "争议中心"});
  const btnB = page.locator(`#order-${ORDER_B}`).getByRole("button", {name: "争议中心"});
  await btnA.click();
  await waitForCount(viewRoutes, 5, "independent card A");
  await btnB.click();
  await waitForCount(viewRoutes, 6, "independent card B");

  // Resolve B before A; both must render cleanly in their respective cards.
  await settle(viewRoutes[5].route, 200, makeCaseView(ORDER_B, {side: "buyer", action: "answer", characters: 202}));
  await settle(viewRoutes[4].route, 200, makeCaseView(ORDER_A, {side: "buyer", action: "rejection-withdrawal", characters: 101}));
  await page.waitForFunction(([a, b]) => {
    const ca = document.querySelector(`#order-${a} .case`);
    const cb = document.querySelector(`#order-${b} .case`);
    return ca && cb && ca.textContent.includes("101 字符") && cb.textContent.includes("202 字符");
  }, [ORDER_A, ORDER_B]);

  assert.equal(await page.locator(`#order-${ORDER_A} .case`).getAttribute("data-order"), ORDER_A);
  assert.equal(await page.locator(`#order-${ORDER_B} .case`).getAttribute("data-order"), ORDER_B);
  assert.equal(await page.locator(`#order-${ORDER_A} .case`).getByRole("button", {name: "更正：我拒收错了"}).count(), 1);
  assert.equal(await page.locator(`#order-${ORDER_B} .case`).getByRole("button", {name: "登记我的说明"}).count(), 1);

  await context.close();
}

async function main() {
  const browser = await launch();
  const server = await startServer(TEST_KEY);
  const seen = [];
  try {
    await testSellerSide(browser, server.baseUrl, seen);
    await testBuyerSide(browser, server.baseUrl, seen);
    assert.deepEqual(seen, [], "unexpected browser errors or requests: " + seen.join(" | "));
    console.log("ok: browser case.js refresh-order cases passed (A, B, C1, C2, D1, D2, close-reopen, independent cards)");
  } finally {
    await browser.close();
    await server.close();
  }
}

main().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
