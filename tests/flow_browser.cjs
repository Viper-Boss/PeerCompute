// One buyer and one page all the way through, in one width: pays with the simulated wallet, loses the answer to a payment, has the hall killed and
// started without the chain, connects by hand, loses two orders for which the wallet was still asking when the line broke, and confirms anew. After every step the line
// to the chain says how many transactions were sent, and the bill on the page has to fit. The single cases are in payment, retry, shared, wallet
// and offline_browser.cjs. scripts/browser_acceptance.py starts this in both widths and reads the chain by itself. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --wallet --line --json urls.json
//   node tests/flow_browser.cjs urls.json --width 1280 --report report.json [--pictures folder]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {parseArgs} = require("node:util");
const {chromium} = require("playwright");
const {ALONE, agree, billReady, connect, contrast, masked, readBill, sameBill, sign, watchRequests} = require("./browser_help.cjs");
const {values: options, positionals: [file]} = parseArgs({allowPositionals: true, options: {width: {type: "string", default: "1280"}, report: {type: "string"}, pictures: {type: "string"}}});
const urls = JSON.parse(fs.readFileSync(file, "utf8")), width = Number(options.width), look = width >= 900 ? "wide" : "narrow", folder = options.pictures;
const report = {width, passed: false, failed: null, steps: [], orders: [], expected: {transactions: 0, payments: 0}, requests: {local: 0, outside: []}};
const save = () => { if (options.report) fs.writeFileSync(options.report, JSON.stringify(report, null, 1)); };
const pause = ms => new Promise(go => setTimeout(go, ms));
const until = async (what, look, seconds = 60) => { for (const end = Date.now() + 1000 * seconds; Date.now() < end; await pause(100)) { const now = await look(); if (now) return now; } throw new Error("waited in vain: " + what); };
const line = async (word, more = {}) => {
  const said = await (await fetch(urls.line, word ? {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify({do: word, ...more})} : {})).json();
  assert.ok(!said.error, said.error);
  return said;
};
const LOOK = "查询原单 Look up this order", QUIET = 3000;  // that long nothing may happen by itself
let browser, last, at = "start";

async function main() {
  const hall = new URL(urls.hall);
  assert.ok(hall.protocol === "http:" && hall.hostname === "127.0.0.1", "use the local demo only");
  browser = await chromium.launch({args: ALONE});
  // Reject the request before any system proxy or resolver can handle it. ALONE is a second guard.
  const isolated = async options => {
    const context = await browser.newContext({...options, serviceWorkers: "block"});
    await context.route(url => url.origin !== hall.origin, route => route.abort("blockedbyclient"));
    return context;
  };

  // -- first of all: would a request to the outside be noticed, and does it get nowhere? To a name that belongs to nobody
  const apart = await isolated(), noticed = watchRequests(apart, [hall.origin]), probe = await apart.newPage();
  const lost = probe.waitForEvent("requestfailed");
  await probe.evaluate(() => { new Image().src = "http://example.invalid/"; });
  assert.match((await lost).failure().errorText, /^net::ERR_BLOCKED_BY_CLIENT(?:\.Inspector)?$/, "the browser failed to block a foreign origin");
  assert.deepEqual(noticed, {local: 0, outside: ["example.invalid"]}, "a request to the outside was not noticed");
  await apart.close();

  const context = await isolated({viewport: {width, height: 900}, deviceScaleFactor: 1.5, locale: "zh-CN"}), errors = [];
  report.requests = watchRequests(context, [hall.origin]);  // the page has no business with any other program, not even here
  const page = last = await context.newPage(), wallet = page.locator("#wallet"), told = page.locator("#toast"), box = page.locator("#link-box"), check = page.locator("#link-check");
  let asked = [], loads = 0;  // whatever has an effect
  page.on("pageerror", e => errors.push(e.message));
  page.on("load", () => { loads++; });
  page.on("request", r => { if (r.method() === "POST" && !/\/(pick|exposure)$/.test(r.url())) asked.push(new URL(r.url()).pathname.slice(5)); });
  const tab = name => page.getByRole("tab", {name}).click(), is = state => page.locator('#link-box[data-state="' + state + '"]').waitFor({timeout: 45000}), api = path => page.evaluate(path => api(path), path);
  const pending = async () => (await api("wallet")).wallet.pending, order = id => page.locator("#order-" + id), stream = id => page.locator("#stream-" + id);
  /** Past the page, at the program itself. */
  const past = (where, body = {}) => page.evaluate(async ([where, body]) => {
    const r = await fetch("/api/" + where, {method: "POST", headers: {"x-peercompute-key": key, "content-type": "application/json"}, body: JSON.stringify(body)});
    return [r.status, r.headers.get("x-peercompute-link"), (await r.json()).error];
  }, [where, body]);
  const picture = async name => { if (folder) { await page.evaluate(() => scrollTo(0, 0)); await masked(page, page.locator("body"), path.join(folder, "flow-" + name + "-" + look + ".png")); } };
  const fine = async what => {
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), what + " is too wide");
    assert.deepEqual((await contrast(page)).found, [], what);
  };

  // -- what the line and the bill say ---------------------------------------------------------------------------------
  const sent = async what => assert.equal((await line()).sent, report.expected.transactions, what + ": transactions");
  /** Whatever was going to happen by itself has time for it, and does not. */
  const nothing = async (what, may = []) => { await pause(QUIET); await sent(what); assert.deepEqual(asked.filter(a => !may.includes(a)), [], what + ": something was asked for"); };
  const bill = async () => {
    await tab("账单 Bill");
    const now = await readBill(page), all = [...now.orders.values()], paid = all.filter(o => o.at_is === "paid");
    assert.deepEqual([paid.length, all.length], [report.expected.payments, report.expected.payments], "orders in the bill that were paid, and all of them");
    for (const o of paid) if (o.state === "settled") assert.equal(BigInt(o.locked), BigInt(o.back) + BigInt(o.seller_net) + BigInt(o.fee), "where the locked money went");
    report.orders = all.map(o => ({id: o.order, kind: o.kind === "fixed" ? "fixed" : "by use", way: o.way, locked: o.locked, back: o.back, seller_net: o.seller_net, fee: o.fee, state: o.state}));
    return now;
  };
  let seen;  // the bill after the last step
  /** changes: false if the bill has to be the same as before this step. */
  async function step(name, changes, work) {
    const began = Date.now();
    at = name; asked = [];
    await work();
    await sent(name);
    const now = await bill();
    if (!changes) sameBill(now, seen);
    seen = now;
    assert.deepEqual([errors, report.requests.outside], [[], []], "errors of the page, and requests to the outside");
    report.steps.push({name, sent: (await line()).sent, seconds: Math.round((Date.now() - began) / 100) / 10});
    save();
    console.log("ok " + ((Date.now() - began) / 1000).toFixed(1) + " s  " + name);
  }
  const sends = (transactions, payments = 0) => { report.expected.transactions += transactions; report.expected.payments += payments; };

  // -- what a person does ---------------------------------------------------------------------------------------------
  const offer = price => page.locator('.offer[data-price="' + price + '"]').first();
  /** Up to the question of the wallet, or to where it is refused. twice: a double click wherever the first one does not open a window under the second. */
  async function press(price, question, twice) {
    const click = twice ? "dblclick" : "click";
    await tab("找算力");
    await offer(price).getByRole("button", {name: "获取报价"})[click]();
    await page.getByRole("button", {name: "预留名额"})[click]();
    await page.locator("#prompt").fill(question);
    await page.getByRole("button", {name: "核对并锁款"}).click();
    await agree(page, twice);
  }
  async function pressByUse(question) {
    await tab("找算力");
    await offer("0.25").getByRole("button", {name: "流式提问（按量）"}).click();
    await page.locator("#s-text").fill(question);
    await page.locator("#s-most").fill("40");
    await page.getByRole("button", {name: "核对并开始"}).click();
    await agree(page);
  }
  const value = name => wallet.getByText(name, {exact: true}).locator("xpath=following-sibling::*[1]").innerText();
  const question = async price => {  // what the wallet asks before a payment
    await wallet.getByText("模拟钱包：确认付款").waitFor({timeout: 30000});
    if (price) assert.equal(await value("最高支出"), price + " 模拟 USDC");
    assert.equal(await value("本次授权额度"), await value("最高支出") + "，只够这一单");
    assert.match(await value("维护费"), /从卖家收入中扣，你不多付/);
  };
  const end = async (card, name, twice) => {  // accepts or rejects, and agrees to that in the wallet, too
    await card.getByRole("button", {name}).click();
    await agree(page, twice);
    await sign(page, {asks: "确认操作", twice});
    sends(1);
    await until("the end of the order", async () => (await line()).sent === report.expected.transactions);
  };

  await page.goto(urls.hall);
  await page.locator(".offer").first().waitFor({timeout: 45000});
  await sent("before anything was done");
  const coins = async () => BigInt((await api("state")).balance), before = await coins();

  await step("paid once with the simulated wallet", true, async () => {
    await pressByUse("示例问题：什么是哈希？");
    await question();
    await fine("the question of the wallet");
    if (folder) await masked(page, wallet, path.join(folder, "flow-wallet-" + look + ".png"));
    await sent("only asked");
    await sign(page);
    sends(2, 1);  // the allowance and the payment
    await page.locator("#s-live").getByText("已收完", {exact: true}).waitFor({timeout: 60000});
    assert.ok((await page.locator("#s-live pre").innerText()).length > 0, "an answer to read");
    const [{order: id}] = (await api("streams")).orders;
    await end(stream(id), "验收并付款");
    await stream(id).getByText("已结算").first().waitFor({timeout: 30000});
  });

  const asks = "示例问题：什么是账本？";
  await step("a payment without an answer is only looked up", true, async () => {
    await line("lose", {nth: 2, cut: true});
    await press("0.25", asks);
    await question("0.25");
    await sign(page);
    sends(2, 1);
    await until("the payment", async () => (await line()).lost === 1);
    const card = page.locator("#orders article").first(), payment = card.locator(".payment");
    await card.locator(".payment[data-state=unknown]").getByText("Look up this order. Do not order again").waitFor({timeout: 60000});
    const number = await card.evaluate(n => n.id.slice("order-".length)), words = await card.innerText();
    assert.ok(words.includes(number.slice(0, 6)) && words.includes(number.slice(-4)), "the order number");
    assert.match(words, /付款未知[\s\S]*实扣\s+Really taken\s+未知\s+unknown/);
    assert.doesNotMatch(words, /失败|没有付款|未入账|[Nn]othing was paid/, "not known, and yet told as a no");
    await fine("unknown");
    await picture("unknown");
    asked = [];
    for (let i = 0; i < 3; i++) { await card.getByRole("button", {name: LOOK}).click(); await pause(700); }
    assert.equal(await payment.getAttribute("data-state"), "unknown");
    await tab("找算力");  // the same once more: neither the page nor the program does it
    await offer("0.18").getByRole("button", {name: "获取报价"}).click();
    await told.getByText("现在是只读，这次操作没有执行").waitFor();
    assert.deepEqual(asked, [], "looking it up, and the refused click, sent something");
    assert.deepEqual(await past("quotes"), [503, "lost", "read_only"]);
    await sent("unknown");

    // Switch back to 我的订单 while still disconnected and wait for its forced redraw to settle,
    // so loadOrders(true) cannot replace the card mid-click at narrow viewports.
    await order(number).evaluate(node => { node.dataset.stale = "1"; });
    await tab("我的订单");
    await page.waitForFunction(id => {
      const card = document.getElementById("order-" + id);
      return Boolean(card && !card.dataset.stale && card.querySelector(".payment[data-state]"));
    }, number, {timeout: 30000});
    await sent("unknown before mend");

    await line("mend");
    asked = [];
    const paymentState = await order(number).locator(".payment").getAttribute("data-state");
    if (paymentState === "unknown") {
      await order(number).getByRole("button", {name: LOOK}).click();
      await order(number).locator(".payment[data-state=confirmed]").waitFor({timeout: 30000});
      report.recovery_path = "manual_lookup";
      console.log("   recovery: manual LOOK click confirmed the order");
    } else {
      assert.equal(paymentState, "confirmed", "unexpected payment state after mend: " + paymentState);
      report.recovery_path = "auto_confirmed";
      console.log("   recovery: order already confirmed before LOOK click");
    }
    await nothing("found");
    await connect(page);
    assert.equal(await pending(), null, "the wallet asks again");
    // The question is with the seller now. Another seller does not get it, too
    await press("0.18", asks);
    const first = page.locator("#switching .original");
    await first.getByText("同一个问题的上一单还没有结束").waitFor({timeout: 30000});
    assert.ok((await first.innerText()).includes(number.slice(0, 6)), "which order comes first");
    assert.equal(await pending(), null);
    await pause(QUIET);
    await sent("the same question again");
    await first.getByRole("button", {name: LOOK}).click();
    await order(number).getByRole("button", {name: "取回结果（不再付款）"}).click();
    await order(number).getByText("已交付，待你决定").first().waitFor({timeout: 30000});
    await order(number).locator("pre").last().waitFor();
    await sent("read");
    await end(order(number), "拒收（退回一半）");
    await order(number).getByText("已拒收").first().waitFor({timeout: 30000});
  });

  const numbers = [...seen.orders.keys()], refused = async state => {
    for (const where of ["quotes", "streams", "wallet/decide", "owed/collect", ...numbers.map(n => "orders/" + n + "/confirm")]) assert.deepEqual(await past(where), [503, state, "read_only"], where);
  };
  await step("started without the chain, only to look at", false, async () => {
    await line("cut");
    urls.hall = (await line("restart", {kill: true})).hall;
    await page.goto(urls.hall);
    await is("offline");
    await billReady(page);
    assert.match(await box.innerText(), /离线只读[\s\S]*缓存保存于[\s\S]*前[\s\S]*ago[\s\S]*区块 \d+/);
    assert.match(await page.locator("#who").innerText(), /^余额未知 Balance unknown/);
    sameBill(await readBill(page), seen);
    asked = [];
    for (const name of ["找算力", "我的订单", "流式按量"]) {
      await page.getByRole("tab", {name}).click({force: true});
      await told.getByText("only the bill can be seen here").waitFor();
      assert.ok(await page.locator("#bill").isVisible());
    }
    await nothing("offline");
    await refused("offline");
    await fine("offline");
    await picture("offline");
  });

  await step("connected and checked by hand", false, async () => {
    await check.click();
    await box.getByText("核对没有通过").waitFor({timeout: 45000});
    await sent("the check that did not pass");
    await line("mend");
    asked = []; loads = 0;
    await nothing("the chain is back, and nobody has pressed anything");
    assert.equal(await box.getAttribute("data-state"), "offline");
    await check.dblclick();
    await is("opened");
    await billReady(page);
    await nothing("opened", ["link/check"]);
    assert.deepEqual([asked.length, loads, await pending()], [1, 1, null], "one check, loaded again once, and the wallet asks nothing");
    assert.equal(await coins(), before - BigInt(seen.all.settled.cost), "the coins are what the bill says");
    await picture("opened");
  });

  const later = "示例问题：什么是签名？";
  /** The line breaks while the wallet asks. The question is over then, for good: it does not come up again, and no answer to it counts. */
  async function broken(price) {
    await question(price);
    const plan = await pending(), old = {id: plan.id, mark: plan.mark, agreed: true};
    await line("cut");
    await is("lost");
    await wallet.waitFor({state: "detached", timeout: 30000});
    assert.deepEqual(await past("wallet/decide", old), [503, "lost", "read_only"]);
    await refused("lost");
    await sent("lost");
    await line("mend");
    asked = [];
    await nothing("mended, and not checked");
    let shown = 0;
    await connect(page);
    for (const end = Date.now() + QUIET; Date.now() < end; await pause(100)) shown += await wallet.count();  // the page asks the wallet every 0.7 s
    assert.deepEqual([shown, await pending()], [0, null], "the old question comes up again");
    assert.deepEqual(await past("wallet/decide", old), [409, "online", "wallet_over"], "the old question takes an answer");
    asked = [];
    await nothing("agreed too late");
    return plan.order;
  }
  const over = ({code, charged, allowance, next}) => assert.deepEqual([code, charged, allowance, next], ["interrupted", "0", "0", "order_again"]);
  const STOPPED = "这一步是断开前开始的，已经停止，重连后不会自动继续";
  await step("what the wallet asked before the break is over", false, async () => {
    // By use. The page may have put the question whether it was paid in sight, which only looks
    await pressByUse("示例问题：什么是区块？");
    const key = await page.waitForFunction(() => unsettled).then(h => h.jsonValue());
    await broken();
    const said = await api("streams/request/" + key), live = page.locator("#s-live .payment").getByText(STOPPED), doubt = page.locator(".doubt");
    assert.equal(said.over, true);
    over(said.payment);
    await live.or(doubt).first().waitFor({timeout: 30000});
    const looked = await doubt.count() > 0;
    if (looked) {
      await doubt.getByRole("button", {name: "去核实"}).click();
      await told.getByText(/没有生效[\s\S]*没有付款/).waitFor({timeout: 30000});
    }
    console.log("   by use: " + (looked ? "the page asked to look it up" : "the page knew it by itself"));
    await live.waitFor({timeout: 30000});  // either way it is certain now, so nothing may go on calling it unknown
    assert.deepEqual([await doubt.count(), await page.locator("#streams .payment[data-state=unknown]").count()], [0, 0]);
    await sent("by use");
    await picture("interrupted-by-use");

    // At a fixed price
    await press("0.25", later);
    const id = await broken("0.25"), card = order(id).locator(".payment");
    await card.getByText(STOPPED).waitFor({timeout: 30000});
    assert.match(await card.innerText(), /没有付款[\s\S]*begun before the connection was lost[\s\S]*Nothing was paid/);
    over((await api("orders/" + id)).payment);
    await fine("interrupted");
    await picture("interrupted");
  });

  await step("confirmed anew, and paid exactly once", true, async () => {
    // From another seller: the first one keeps the place of the order that was stopped for a while, and gives nobody a second one
    await press("0.18", later, true);
    await question("0.18");
    const {order: id} = await pending();
    assert.ok(!seen.orders.has(id), "a new order");
    await sent("asked anew");
    await sign(page, {twice: true});
    sends(2, 1);
    await order(id).getByText("已交付，待你决定").first().waitFor({timeout: 60000});
    await order(id).locator("pre").last().waitFor();
    assert.equal(asked.filter(a => a.endsWith("/pay")).length, 1, "two clicks, one order");
    assert.equal(asked.filter(a => a === "wallet/decide").length, 1, "two clicks, one agreement");
    asked = [];
    await nothing("paid");
    await end(order(id), "验收并付款", true);
    await order(id).getByText("已结算").first().waitFor({timeout: 30000});
    await page.reload();
    await page.locator(".offer").first().waitFor({timeout: 45000});
    asked = [];
    await nothing("loaded again");
    assert.equal(await pending(), null);
  });
  await fine("the bill");
  await picture("bill");
  const {all} = seen;
  assert.deepEqual([all.orders, all.settled.orders, all.market.orders, all.unknown.orders, all.open.orders], [3, 3, 3, 0, 0], "three market orders, all of them over");
  assert.equal(await coins(), before - BigInt(all.settled.cost), "the coins are what the bill says");
  await context.close();
  report.passed = true;
}

main().catch(async error => {
  console.error(error);
  // What is printed later has no order number, address or key
  report.failed = at + ": " + String(error && error.message || error).split("\n")[0].replace(/https?:\/\/\S+/g, "(address)").replace(/0x[0-9a-fA-F]+/g, "0x…").slice(0, 300);
  if (folder && last && !last.isClosed()) await masked(last, last.locator("body"), path.join(folder, "flow-failed-" + look + ".png")).catch(() => {});
  process.exitCode = 1;
}).finally(async () => {
  save();
  if (browser) await browser.close().catch(() => {});
  console.log(report.passed ? "ok" : "FAILED " + report.failed);
});
