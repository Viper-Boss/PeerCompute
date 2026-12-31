// A payment by use of which nobody knows whether it worked, and the original buttons pressed again: the page, the line to the chain, the
// block or the program is what fails. After each case the chain says how often was paid. Against a running demonstration with a line that can be cut.
// Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --line --json urls.json
//   node tests/retry_browser.cjs urls.json [folder for pictures] [--old-button]
// --old-button puts the fault of an earlier version back into the script on its way to the browser: "去核实" drew the form anew instead of
// going to the order. The test has to fail then.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {DatabaseSync} = require("node:sqlite");
const {chromium} = require("playwright");
const {contrast, connect} = require("./browser_help.cjs");
const oldButton = process.argv.includes("--old-button"), [file, folder] = process.argv.slice(2).filter(a => !a.startsWith("--")), only = process.env.ONLY;  // a part of the name of one case
const urls = JSON.parse(fs.readFileSync(file, "utf8")), PRICE = 0.25;  // of the seller who is paid by use as well
const START = "核对并开始";

async function main() {
  const {hex, keccak, utf8} = await import("../interop/client.mjs"), buyerFolder = path.resolve(urls.home, "..", ".."), root = path.dirname(buyerFolder);
  const places = JSON.parse(fs.readFileSync(path.join(buyerFolder, "deployment.json"), "utf8"));
  const post = async (url, said) => (await fetch(url, {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify(said)})).json();
  const rpc = async (method, ...params) => { const said = await post(urls.chain, {jsonrpc: "2.0", id: 1, method, params}); assert.ok(!said.error, method + JSON.stringify(said.error)); return said.result; };
  const line = (word, more = {}) => post(urls.line, {do: word, ...more}).then(said => { assert.ok(!said.error, said.error); return said; });
  const blocks = async on => { await rpc("evm_setAutomine", on); await rpc("evm_setIntervalMining", on ? 1 : 0); if (on) await rpc("evm_mine"); };
  const pause = ms => new Promise(go => setTimeout(go, ms));

  const browser = await chromium.launch(), errors = [];
  async function open(width = 1280) {
    const page = await (await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"})).newPage();
    page.on("pageerror", e => errors.push("error " + e.message));
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) errors.push("outside " + r.url()); });
    page.reading = new Set();  // what the page has asked for and has no answer to yet
    page.on("request", r => page.reading.add(r));
    for (const end of ["requestfinished", "requestfailed"]) page.on(end, r => page.reading.delete(r));
    page.asked = [];  // whatever has an effect
    page.on("request", r => { if (r.method() === "POST" && !/\/(pick|exposure)$/.test(r.url())) page.asked.push(new URL(r.url()).pathname); });
    if (oldButton) await page.route("**/static/stream.js", async route => {
      const answer = await route.fetch(), text = await answer.text(), at = "  root.again = () => {";
      assert.ok(text.includes(at) && text.includes('again: now => now ? show("streams")'));
      await route.fulfill({response: answer, body: text.replace(at, "  const show = () => draw();\n" + at)});
    });
    await page.goto(urls.hall);
    await page.locator('.offer[data-price="' + PRICE + '"]').first().getByRole("button", {name: "流式提问（按量）"}).click();
    await page.locator("#s-text").waitFor();
    return page;
  }

  // -- what the chain and the seller say, not the page ------------------------------------------------------
  const first = await open(), buyer = await first.evaluate(() => api("state").then(s => s.address)), who = buyer.slice(2).toLowerCase().padStart(64, "0");
  const contracts = [places.staged_market, places.metered_market, places.market, places.escrow, places.staged, places.metered].filter(Boolean);
  const FUNDED = hex(keccak(utf8("Funded(bytes32,address,address,uint256,uint64)")));
  const seller = (which = "request_digest IS NOT NULL") => {  // answers that were written, or other orders of the seller who is paid by use
    const db = new DatabaseSync(path.join(root, "alice", ".peercompute", "provider", STORE), {readOnly: true});
    db.exec("PRAGMA busy_timeout=5000");
    try { return Number(db.prepare("SELECT COUNT(*) n FROM staged WHERE " + which).get().n); } finally { db.close(); }
  };
  const STORE = fs.readdirSync(path.join(root, "alice", ".peercompute", "provider")).find(n => n.endsWith(".sqlite"));
  const ask = (to, data) => rpc("eth_call", {to, data}, "latest").then(BigInt);
  async function books() {
    const paid = await rpc("eth_getLogs", {fromBlock: "0x0", address: contracts, topics: [FUNDED, null, "0x" + who]});
    return {sent: Number(await rpc("eth_getTransactionCount", buyer, "pending")), paid: paid.map(p => p.topics[1]), runs: seller(),
      balance: await ask(places.token, "0x70a08231" + who), allowed: await ask(places.token, "0xdd62ed3e" + who + places.staged_market.slice(2).toLowerCase().padStart(64, "0"))};
  }
  // The difference since `before`: transactions, payments, answers that were written.
  async function since(before, sent, paid, runs, what) {
    const now = await books();
    assert.deepEqual([now.sent - before.sent, now.paid.length - before.paid.length, now.runs - before.runs], [sent, paid, runs], what + ": transactions, payments, answers");
    if (paid) assert.ok(now.balance < before.balance, what); else assert.equal(now.balance, before.balance, what);
    return now;
  }

  // -- what a person does -------------------------------------------------------------------------------------
  const live = page => page.locator("#s-live"), list = page => page.locator("#s-list article"), told = page => page.locator("#toast"), box = page => page.locator(".doubt");
  let questions = 10;  // always as long, so that each order costs the same
  async function press(page, question = "示例问题 " + ++questions) {
    if (question) await page.locator("#s-text").fill(question);
    await page.locator("#s-most").fill("40");
    await page.getByRole("button", {name: START}).click();
    const dialog = page.locator("dialog");
    await dialog.getByRole("checkbox").check();
    const sent = page.waitForRequest(r => r.method() === "POST" && r.url().endsWith("/api/streams"));
    await dialog.getByRole("button", {name: "付款并开始"}).dblclick();
    await sent;
  }
  // The same button while nobody knows: no dialog, nothing sent, no new order.
  async function again(page, words = /仍待核实|还在付款/) {
    const before = page.asked.length;
    await page.getByRole("button", {name: START}).dblclick();
    await told(page).getByText(words).waitFor({timeout: 30000});
    assert.equal(await page.locator("dialog").count(), 0);
    assert.equal(page.asked.length, before, "pressed again, and something was sent");
  }
  async function look(page) {
    const before = page.asked.length;
    for (let i = 0; i < 40 && await box(page).count(); i++) {
      await box(page).getByRole("button", {name: "去核实"}).click();
      await told(page).getByText(/已核实|仍待核实/).waitFor();
      if (await box(page).count()) await pause(500);
    }
    assert.equal(await box(page).count(), 0, "still not known");
    assert.equal(page.asked.length, before, "looking it up sent something");
    await told(page).getByText("已核实").waitFor();  // said once the order is in sight, a moment after the box is gone
    return told(page).textContent();
  }
  // unsent: only the allowance is unknown, so it is certain that nothing was paid so far, and nothing else is.
  async function unknown(page, unsent = false) {
    await box(page).getByText("待核实").waitFor({timeout: 90000});
    await live(page).locator(".payment[data-state=unknown]").waitFor();
    const words = await live(page).textContent() + await box(page).textContent() + await told(page).textContent();
    if (unsent) assert.ok(words.includes("这一单还没有付款"));
    assert.doesNotMatch(unsent ? words.replaceAll("这一单还没有付款", "") : words, /失败|没有完成|没有付款|已锁定/, "not known, and yet told as a yes or a no");
    assert.match(await live(page).locator(".payment").textContent(), unsent ? /实扣Really taken0 / : /实扣Really taken未知/);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "too wide");
  }
  const state = page => page.evaluate(() => api("streams").then(s => s.orders));
  async function later(page) {  // the offer of the newest order has run out
    const until = await page.evaluate(() => api("streams").then(s => s.orders[0].payment.until));
    if (until) assert.equal(until.what, "quote");
    await rpc("evm_increaseTime", Math.max(until ? until.left_s : 0, 600));
    await rpc("evm_mine");
    for (let i = 0; i < 300 && seller("state='quoted' AND deliver_by IS NULL"); i++) await pause(100);  // until the seller has seen that
  }
  // The same button after a certain no. The seller frees the place of an unpaid order some seconds after its offer has run out, and
  // refuses until then. `now`: nothing may have happened by that. wanted: null for as soon as its transaction was sent.
  async function buy(page, now, question, wanted = "已收完") {
    for (let i = 0; i < 20; i++) {
      await page.evaluate(() => $("s-live").replaceChildren());  // else the words of the time before count
      await press(page, question);
      const refused = live(page).getByText("卖家要求稍后再试"), end = wanted ? live(page).getByText(wanted, {exact: true}).or(refused).first() : refused;
      if (wanted) await end.waitFor({timeout: 40000});
      else while (!await end.count()) { if ((await books()).sent > now.sent) return; await pause(100); }
      if (!await refused.count()) return;
      assert.deepEqual(await books(), now, "refused");
      await pause(1500);
    }
    throw new Error("refused again and again");
  }
  async function restart(page, kill) {
    urls.hall = (await line("restart", {kill})).hall;
    await page.goto(urls.hall);  // the address that the terminal shows now, in the same tab
  }
  async function readOn(page) {
    const card = list(page).first();
    await card.getByRole("button", {name: "接着读取（不再付款）"}).click();
    await card.getByText("已交付，待你决定").first().waitFor({timeout: 30000});
  }
  const picture = async (page, name) => { if (folder) await page.screenshot({path: path.join(folder, "retry-" + name + ".png"), fullPage: true}); };
  const cases = {
    async "the answer of the page is lost"() {
      const page = await open(390), before = await books(), where = u => u.pathname === "/api/streams";
      let sent = 0;
      const cut = async route => { if (route.request().method() !== "POST") return route.continue(); sent++; await route.fetch(); await route.abort(); };
      await page.route(where, cut);
      await press(page);
      await box(page).getByText("待核实").waitFor({timeout: 20000});
      await picture(page, "page");
      assert.deepEqual((await contrast(page, ".doubt")).found, [], "hard to read");
      assert.match(await look(page), /已经生效，没有重复操作/);
      await live(page).locator(".payment[data-state=confirmed]").waitFor({timeout: 5000}).catch(() => { throw new Error("looked up, but the order there is does not come into sight"); });
      await live(page).getByText("已收完").waitFor({timeout: 30000});
      assert.equal(sent, 1);
      await since(before, 2, 1, 1, "page");
      await page.context().close();
    },
    async "the answer about the payment is lost once"() {  // the program finds out by itself, and the page hears of no doubt
      const page = await open(), before = await books();
      await line("lose", {nth: 2});
      await press(page);
      await live(page).getByText("已收完").waitFor({timeout: 40000});
      assert.equal(await box(page).count(), 0);
      assert.equal((await line("mend")).lost, 1);
      await since(before, 2, 1, 1, "payment once");
      await page.context().close();
    },
    async "the line is cut right after the payment"() {
      const page = await open(390), before = await books();
      await line("lose", {nth: 2, cut: true});
      await press(page);
      await unknown(page);
      await picture(page, "payment");
      const [key] = page.asked.slice(-1);
      assert.equal(key, "/api/streams");
      await again(page);
      await page.locator("#s-text").fill("另一个示例问题");  // not another order, either
      await again(page);
      await page.reload();
      await box(page).getByText("待核实").waitFor({timeout: 30000});
      assert.doesNotMatch(await page.evaluate(() => JSON.stringify({...sessionStorage})), /示例/, "the question is not kept");
      await since(before, 2, 1, 0, "cut after the payment");
      await line("mend");
      await connect(page);
      await page.getByRole("tab", {name: "流式按量"}).click();
      assert.match(await look(page), /已经生效，没有重复操作/);
      await live(page).getByText("没有重复付款").waitFor({timeout: 20000});
      await picture(page, "found");
      await readOn(page);
      await since(before, 2, 1, 1, "cut and mended");
      await page.context().close();
    },
    async "the program is killed while nobody knows"() {
      const page = await open(), before = await books();
      await line("lose", {nth: 2, cut: true});
      await press(page);
      await unknown(page);
      await page.goto("about:blank");  // so that this page cannot find out before the end of the program
      await line("mend");  // it does not start without a chain
      await restart(page, true);
      await told(page).getByText("已经生效，没有重复操作").waitFor({timeout: 30000});
      await since(before, 2, 1, 0, "killed");
      await page.getByRole("tab", {name: "流式按量"}).click();
      await readOn(page);
      await since(before, 2, 1, 1, "killed and started again");
      await page.context().close();
    },
    async "the line is cut right after the allowance"() {
      const page = await open(), before = await books();
      await line("lose", {nth: 1, cut: true});
      await press(page);
      await unknown(page);
      await picture(page, "allowance");
      await again(page);
      const now = await since(before, 1, 0, 0, "allowance");
      assert.ok(now.allowed > 0n, "it is there, but nothing was paid");
      await line("mend");
      await connect(page);
      const words = await look(page);
      assert.match(words, /没有生效。.*没有付款/);
      await page.locator("#s-list .allowances").waitFor({timeout: 20000});
      await picture(page, "left");
      assert.deepEqual(await books(), now, "looking changes no allowance");
      // Certainly not paid, so the same button may buy now. The allowance that is there is enough. The seller keeps the place of the
      // first order until its offer has run out, and refuses until then.
      await press(page);
      await live(page).getByText("卖家要求稍后再试").waitFor({timeout: 20000});
      assert.deepEqual(await books(), now, "refused");
      await later(page);
      await buy(page, now);
      const then = await since(now, 1, 1, 1, "after the allowance");
      assert.equal(then.allowed, 0n);
      await page.locator("#s-list .allowances").waitFor({state: "detached"});
      await page.context().close();
    },
    async "the block is late"() {
      const page = await open(), before = await books();
      await blocks(false);
      try {
        await press(page);
        await again(page, /还在付款/);
        await unknown(page, true);  // after half a minute
        await again(page);
      } finally { await blocks(true); }
      const words = await look(page);
      assert.match(words, /已核实/);
      const now = await books();
      assert.ok(now.sent - before.sent <= 2 && now.paid.length - before.paid.length <= 1);
      if (!/已经生效/.test(words)) assert.deepEqual([now.sent - before.sent, now.paid.length], [1, before.paid.length], "only the allowance was sent");
      await page.context().close();
    },
    async "the payment waits for its block"() {
      const page = await open(390);
      if (!(await books()).allowed) {  // else the case before has left an allowance, which this order uses, so that its only transaction is the payment
        await line("lose", {cut: true});
        await buy(page, await books(), undefined, "待核实");
        await line("mend");
        await connect(page);
        await look(page);
      }
      await later(page);
      const before = await books();
      assert.ok(before.allowed > 0n);
      const last = BigInt((await rpc("eth_getBlockByNumber", "latest", false)).timestamp);
      let order;
      await blocks(false);
      try {
        await buy(page, before, undefined, null);
        await again(page, /还在付款/);
        await unknown(page);  // after half a minute
        order = (await state(page))[0];
        assert.deepEqual([order.payment.state, order.payment.about, order.payment.charged], ["unknown", "payment", null]);
        await again(page);
        await page.reload();
        await box(page).getByText("待核实").waitFor({timeout: 30000});
        await page.getByRole("tab", {name: "流式按量"}).click();
        await again(page);
        await box(page).getByRole("button", {name: "去核实"}).click();
        await told(page).getByText("仍待核实").waitFor();
        await page.locator("#stream-" + order.order + " .payment[data-state=unknown]").waitFor();
        await picture(page, "waiting");
        const wait = (await rpc("eth_getBlockByNumber", "pending", true)).transactions.filter(t => t.from.toLowerCase() === buyer.toLowerCase());  // sellers send some, too
        assert.deepEqual(wait.map(t => t.to.toLowerCase()), [places.staged_market.toLowerCase()], "one payment waits");
        const now = await since(before, 1, 0, 0, "waiting");
        assert.equal(now.allowed, before.allowed);
        await rpc("evm_setNextBlockTimestamp", Number(last) + 10);  // before the offer has run out, however long this took
      } finally { await blocks(true); }
      // The chain knows now, and the page has not looked again.
      assert.ok(await box(page).getByText("待核实").isVisible());
      assert.equal(await page.locator("#stream-" + order.order + " .payment").getAttribute("data-state"), "unknown");
      await again(page, /已经生效，没有重复操作/);
      assert.equal(await box(page).count(), 0);
      await live(page).getByText("没有重复付款").waitFor({timeout: 20000});
      await readOn(page);
      const now = await since(before, 1, 1, 1, "the block came"), [found] = await state(page);
      assert.deepEqual([found.order, now.paid.at(-1), now.allowed], [order.order, order.order, 0n], "the same order");
      await page.context().close();
    },
    async "nothing gets through from the start"() {
      const page = await open(), before = await books();
      await page.locator("#s-text").fill("示例");
      await line("cut");
      await page.getByRole("button", {name: START}).click();
      await pause(3000);
      await line("mend");
      await connect(page);
      await since(before, 0, 0, 0, "cut");
      await page.context().close();
    },
    async "two windows ask the same"() {
      const [one, two] = [await open(), await open(390)], before = await books(), question = "示例问题 99";
      await rpc("evm_increaseTime", 600);  // nothing of the cases before is still open with the seller
      await rpc("evm_mine");  // now, and not after the seller has made its offer, which would be over at once
      await line("lose", {nth: before.allowed ? 1 : 2, cut: true});
      await buy(one, before, question, "待核实");
      await unknown(one);
      await line("mend");
      await connect(one);
      await rpc("evm_mine");  // the payment is in a block, and the first window has not looked. Else the answer is that it is unknown
      await press(two, question);
      await told(two).getByText(/待核实|原单/).waitFor({timeout: 20000});
      await picture(two, "window");
      await since(before, before.allowed ? 1 : 2, 1, 0, "two windows");
      await look(one);
      await readOn(one);
      await since(before, before.allowed ? 1 : 2, 1, 1, "two windows, read");
      await one.context().close();
      await two.context().close();
    },
    async "the list could not be read"() {
      const page = await open(), before = await books(), where = u => u.pathname === "/api/streams", cut = route => route.abort();
      for (let quiet = 0; quiet < 5; await pause(100)) quiet = page.reading.size ? 0 : quiet + 1;  // else an answer from before the cut may still come, and mend the list
      await page.route(where, cut);
      await page.getByRole("tab", {name: "我的订单"}).click();
      await page.getByRole("tab", {name: "流式按量"}).click();
      const failed = page.locator("#s-list .failed");
      await failed.waitFor();
      await page.unroute(where, cut);
      const asked = page.asked.length;
      await failed.getByRole("button", {name: "再试一次"}).click();
      await failed.waitFor({state: "detached"});
      assert.equal(page.asked.length, asked, "it only reads");
      await since(before, 0, 0, 0, "try again");
      await page.context().close();
    },
    async "the payment never reaches the chain, and the program is killed"() {  // nobody can say until the offer has run out
      const page = await open(390), before = await books();
      await rpc("evm_increaseTime", 600);
      await rpc("evm_mine");
      await line("lose", {nth: before.allowed ? 1 : 2, what: "request", cut: true});
      await buy(page, before, undefined, "待核实");
      await unknown(page);
      await line("mend");
      await page.goto("about:blank");
      await restart(page, true);
      await box(page).getByText("待核实").waitFor({timeout: 30000});
      await page.getByRole("tab", {name: "流式按量"}).click();
      await again(page);
      await page.locator('#s-list .payment[data-state=unknown]').first().waitFor();
      await page.locator("#s-list article").first().getByRole("button", {name: "查询原单"}).click();
      await told(page).getByText("没有重新下单").waitFor();
      await picture(page, "restarted");
      const now = await since(before, before.allowed ? 0 : 1, 0, 0, "never arrived");
      await later(page);
      assert.match(await look(page), /没有生效。.*没有付款/);
      assert.deepEqual(await books(), now);
      await page.context().close();
    }
  };
  for (const [name, work] of Object.entries(cases)) if (!only || name.includes(only)) {
    const at = Date.now();
    try { await work(); } catch (error) {  // what was in sight then
      for (const page of browser.contexts().flatMap(c => c.pages())) console.error("LIVE " + await live(page).textContent() + "\nLIST " + (await list(page).allTextContents()).slice(0, 1) + "\nSAID " + await told(page).textContent() + "\nBOX " + await box(page).allTextContents());
      throw error;
    }
    console.log("ok " + ((Date.now() - at) / 1000).toFixed(1) + " s  " + name);
  }
  assert.deepEqual(errors, []);
  await browser.close();
  console.log("PASS");
}
main().catch(error => { console.error(error); process.exit(1); });
