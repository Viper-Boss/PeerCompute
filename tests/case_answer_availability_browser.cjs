// Real loopback Chromium test for per-order answer availability pre-check in case.js (AG109).
// Tests both 390x844 and 1280x900 viewports. Zero real signing, zero external requests.
// Exit code 78 with exact stderr line OPTIONAL_DEP_MISSING:playwright|chromium signals optional dep absence only.
"use strict";

const assert = require("node:assert/strict");
const {startServer, launch, makeSellerState, makeCasesPayload, settle} = require("./case_browser_support.cjs");
const TEST_KEY = "test-case-answer-availability-key";

const ORDER_A = "0x" + "a".repeat(64);
const ORDER_B = "0x" + "b".repeat(64);
const WARN_UNVERIFIED = "未能核实本机是否仍保留回答，本次登记不会附带回答原文。";
const EXTRA_LABEL = "把交付的结果一起存进本机文件，便于以后交给复核方";

function makeCaseView(order, {answer = true, action = "appeal", status = "no appeal"} = {}) {
  return {
    order,
    side: "seller",
    state: "Rejected",
    question: "quality",
    status,
    kind: "fixed",
    amount: "1000000",
    clocks: [],
    final: {back: "500000", seller_net: "495000", fee: "5000", adds_up: true, failed_then: {}},
    stakes: null,
    findings: [{kind: "fact", code: "received", basis: "signature", characters: 111}],
    timeline: [],
    sending: false,
    ways: action ? [{open: true, who: "seller", do: action, until: 1767312000}] : [],
    holds: {files: true, answer},
    register: true,
  };
}

async function waitFor(predicate, label, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error("timed out waiting for " + label);
    await new Promise(r => setTimeout(r, 15));
  }
}

async function checkNoOverflow(page, label) {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok(overflow <= 0, `${label} horizontal overflow: ${overflow}px`);
}

async function fillAndConfirm(page, text, {expectExtra, checkExtra = false, expectWarn = false} = {}) {
  const dialog = page.locator("dialog");
  await dialog.waitFor({state: "visible"});
  const content = await dialog.innerText();
  assert.equal(content.includes(EXTRA_LABEL), expectExtra, `expectExtra=${expectExtra} mismatch`);
  assert.equal(content.includes(WARN_UNVERIFIED), expectWarn, `expectWarn=${expectWarn} mismatch`);
  const checks = dialog.locator('input[type="checkbox"]');
  assert.equal(await checks.count(), expectExtra ? 2 : 1);
  if (expectExtra && checkExtra) await checks.nth(0).check();
  await checks.nth((await checks.count()) - 1).check();
  await dialog.locator("textarea").fill(text);
  await dialog.locator("button.do, button.danger").click();
  await dialog.waitFor({state: "detached"});
}

async function runViewport(browser, baseUrl, viewport, seen) {
  const label = `${viewport.width}x${viewport.height}`;
  const context = await browser.newContext({viewport, locale: "zh-CN", reducedMotion: "reduce"});
  const page = await context.newPage();
  page.on("pageerror", e => seen.push(`${label} pageerror: ${e.message}`));
  page.on("console", m => {
    if (m.type() === "error" && !/500|503|Failed to load resource|ERR_FAILED/.test(m.text())) {
      seen.push(`${label} console: ${m.text()}`);
    }
  });
  page.on("request", r => {
    if (!r.url().startsWith("http://127.0.0.1:") && !r.url().startsWith("blob:")) {
      seen.push(`${label} outside: ${r.url()}`);
    }
  });

  const viewCalls = [];
  const posts = [];
  let caseHandler = order => ({status: 200, body: makeCaseView(order, {answer: true})});

  await page.route("**/api/state", route => settle(route, 200, makeSellerState()));
  await page.route("**/api/cases", route => settle(route, 200, makeCasesPayload([
    {order: ORDER_A, status: "no appeal", entries: []},
    {order: ORDER_B, status: "no appeal", entries: []},
  ])));
  await page.route("**/api/case", async route => {
    const body = JSON.parse(route.request().postData() || "{}");
    viewCalls.push(body.order);
    const res = await caseHandler(body.order, route);
    if (res === "handled") return;
    if (res.abort) {
      await route.abort("failed");
      return;
    }
    await settle(route, res.status, res.body);
  });
  await page.route("**/api/appeal", route => {
    const body = JSON.parse(route.request().postData() || "{}");
    posts.push(body);
    return settle(route, 200, {already: false});
  });

  await page.goto(`${baseUrl}/console#key=${TEST_KEY}`);
  await page.locator("#cases table").waitFor();
  await checkNoOverflow(page, label + " initial");

  const keyA = JSON.stringify([ORDER_A, "appeal"]);
  const btnA = page.locator(`#cases button[data-case-key='${keyA}']`).nth(0);

  // 1. holds.answer=true: checkbox shown; checked -> with_answer: true
  await btnA.click();
  await fillAndConfirm(page, "checked-true", {expectExtra: true, checkExtra: true, expectWarn: false});
  await waitFor(() => posts.length === 1, "post 1");
  assert.equal(posts[0].with_answer, true);
  assert.equal(viewCalls.length, 1);

  // 2. holds.answer=true: unchecked -> with_answer: false
  await btnA.click();
  await fillAndConfirm(page, "checked-false", {expectExtra: true, checkExtra: false, expectWarn: false});
  await waitFor(() => posts.length === 2, "post 2");
  assert.equal(posts[1].with_answer, false);
  assert.equal(viewCalls.length, 2);

  // 3. holds.answer=false: NO checkbox -> with_answer: false
  caseHandler = order => ({status: 200, body: makeCaseView(order, {answer: false})});
  await btnA.click();
  await fillAndConfirm(page, "answer-erased", {expectExtra: false, expectWarn: false});
  await waitFor(() => posts.length === 3, "post 3");
  assert.equal(posts[2].with_answer, false);

  // 4. Seller detail button live re-check (erased after opening detail panel)
  caseHandler = order => ({status: 200, body: makeCaseView(order, {answer: true})});
  await page.locator("#cases tbody tr").nth(0).getByRole("button", {name: "查看"}).click();
  await page.locator(`#cases .case[data-order="${ORDER_A}"]`).waitFor();
  await checkNoOverflow(page, label + " detail");
  caseHandler = order => ({status: 200, body: makeCaseView(order, {answer: false})});
  const detailBtnA = page.locator(`#cases .case[data-order="${ORDER_A}"] button[data-case-key='${keyA}']`);
  await detailBtnA.click();
  await fillAndConfirm(page, "detail-erased", {expectExtra: false, expectWarn: false});
  await waitFor(() => posts.length === 4, "post 4");
  assert.equal(posts[3].with_answer, false);

  // 5. Read failure (HTTP 500, HTTP 503, network error): NO checkbox + warning + zero auto-upload
  for (const mode of ["500", "503", "net"]) {
    const beforePosts = posts.length;
    caseHandler = () => {
      if (mode === "net") return {abort: true};
      return {status: Number(mode), body: {error: "fail", message: "unavailable"}};
    };
    await btnA.click();
    await page.locator("dialog").waitFor({state: "visible"});
    await checkNoOverflow(page, `${label} dialog ${mode}`);
    assert.equal(posts.length, beforePosts, `${mode}: zero auto-upload`);
    await fillAndConfirm(page, "after-" + mode, {expectExtra: false, expectWarn: true});
    await waitFor(() => posts.length === beforePosts + 1, `post ${mode}`);
    assert.equal(posts[posts.length - 1].with_answer, false);
  }

  // 6. Strict view validation failures: wrong/omitted order, missing holds, non-boolean holds.answer
  // -> NO checkbox + warning + with_answer: false
  const omitKey = (obj, key) => {
    const copy = {...obj};
    delete copy[key];
    return copy;
  };
  const invalidPayloads = [
    ["mismatch-order", makeCaseView(ORDER_B, {answer: true})],
    ["omitted-order", omitKey(makeCaseView(ORDER_A, {answer: true}), "order")],
    ["missing-holds", omitKey(makeCaseView(ORDER_A, {answer: true}), "holds")],
    ["non-boolean-answer-str", {...makeCaseView(ORDER_A, {answer: true}), holds: {files: true, answer: "true"}}],
    ["non-boolean-answer-null", {...makeCaseView(ORDER_A, {answer: true}), holds: {files: true, answer: null}}],
  ];
  for (const [name, payload] of invalidPayloads) {
    const beforePosts = posts.length;
    caseHandler = () => ({status: 200, body: payload});
    await btnA.click();
    await fillAndConfirm(page, name, {expectExtra: false, expectWarn: true});
    await waitFor(() => posts.length === beforePosts + 1, `post ${name}`);
    assert.equal(posts[posts.length - 1].order, ORDER_A, `${name}: order`);
    assert.equal(posts[posts.length - 1].with_answer, false, `${name}: with_answer`);
  }
  const postsAfterInvalid = posts.length;

  // 7. Cancel (button + Escape) and reopen -> fresh re-check
  const callsBeforeCancel = viewCalls.length;
  caseHandler = order => ({status: 200, body: makeCaseView(order, {answer: true})});
  await btnA.click();
  await page.locator("dialog").waitFor({state: "visible"});
  await page.locator("dialog").getByRole("button", {name: "返回，不操作"}).click();
  await page.locator("dialog").waitFor({state: "detached"});
  assert.equal(await btnA.isDisabled(), false);

  await btnA.click();
  await page.locator("dialog").waitFor({state: "visible"});
  await page.keyboard.press("Escape");
  await page.locator("dialog").waitFor({state: "detached"});
  assert.equal(await btnA.isDisabled(), false);
  assert.equal(viewCalls.length, callsBeforeCancel + 2);
  assert.equal(posts.length, postsAfterInvalid);

  // 8. Late detail pre-check after switching detail view to ORDER_B -> no stale modal, no POST, guard released
  let releaseStale = null;
  caseHandler = (order, route) => {
    if (order === ORDER_A) {
      releaseStale = () => settle(route, 200, makeCaseView(ORDER_A, {answer: true}));
      return "handled";
    }
    return {status: 200, body: makeCaseView(order, {answer: true})};
  };
  await detailBtnA.click();
  await waitFor(() => releaseStale !== null, "stale ORDER_A view intercepted");
  assert.equal(await btnA.isDisabled(), true);
  await page.locator("#cases tbody tr").nth(1).getByRole("button", {name: "查看"}).click();
  await page.locator(`#cases .case[data-order="${ORDER_B}"]`).waitFor();
  await releaseStale();
  await page.waitForTimeout(80);
  assert.equal(await page.locator("dialog").count(), 0, "stale modal must not appear after switching to ORDER_B");
  assert.equal(await btnA.isDisabled(), false, "guard must be released after stale abort");
  assert.equal(posts.length, postsAfterInvalid);

  // 9. Background loadCases() redraw while view() pre-check is pending does NOT abort active pre-check
  let releaseBg = null;
  let heldOnce = false;
  const callsBeforeBg = viewCalls.length;
  caseHandler = (order, route) => {
    if (!heldOnce && order === ORDER_A) {
      heldOnce = true;
      releaseBg = () => settle(route, 200, makeCaseView(ORDER_A, {answer: false}));
      return "handled";
    }
    return {status: 200, body: makeCaseView(order, {answer: true})};
  };
  await btnA.click();
  await waitFor(() => releaseBg !== null, "bg ORDER_A view intercepted");
  await page.evaluate(() => loadCases());
  await page.waitForTimeout(80);
  assert.equal(await page.locator(`#cases button[data-case-key='${keyA}']`).nth(0).isDisabled(), true);
  await releaseBg();
  await fillAndConfirm(page, "bg-redraw-ok", {expectExtra: false, expectWarn: false});
  await waitFor(() => posts.length === postsAfterInvalid + 1, "post after bg redraw");
  assert.equal(posts[postsAfterInvalid].with_answer, false);
  assert.ok(viewCalls.length >= callsBeforeBg + 1);

  // 10. Double-click while view() pre-check is pending: only 1 view call, 1 dialog, 1 POST
  let releaseDouble = null;
  const callsBeforeDouble = viewCalls.length;
  caseHandler = (order, route) => {
    if (order === ORDER_A) {
      releaseDouble = () => settle(route, 200, makeCaseView(ORDER_A, {answer: true}));
      return "handled";
    }
    return {status: 200, body: makeCaseView(order, {answer: true})};
  };
  await btnA.click();
  await waitFor(() => releaseDouble !== null, "double-click ORDER_A view intercepted");
  await btnA.click({force: true});
  await page.waitForTimeout(50);
  assert.equal(viewCalls.length, callsBeforeDouble + 1, "double-click must only issue 1 view call");
  await releaseDouble();
  await page.locator("dialog").waitFor({state: "visible"});
  assert.equal(await page.locator("dialog").count(), 1);
  await fillAndConfirm(page, "double-click-once", {expectExtra: true, checkExtra: true, expectWarn: false});
  await waitFor(() => posts.length === postsAfterInvalid + 2, "post after double-click");
  assert.equal(posts[postsAfterInvalid + 1].with_answer, true);

  await checkNoOverflow(page, label + " final");
  await context.close();
}

async function main() {
  const browser = await launch();
  const server = await startServer(TEST_KEY);
  const seen = [];
  try {
    await runViewport(browser, server.baseUrl, {width: 390, height: 844}, seen);
    await runViewport(browser, server.baseUrl, {width: 1280, height: 900}, seen);
    assert.deepEqual(seen, [], "unexpected browser errors or requests: " + seen.join(" | "));
    console.log("ok: browser case.js answer availability tests passed (390x844 and 1280x900)");
  } finally {
    await browser.close();
    await server.close();
  }
}

main().catch(err => {
  console.error(err);
  process.exitCode = 1;
});
