// The hall while the test chain is away, wide and narrow, against a running demonstration with a line to the chain that can be cut: cut while it runs, and
// started without it, with and without a kept bill. Nothing is paid, signed or sent by any of it, no page connects by itself, every amount is
// as before down to the last unit, and the check opens the hall again once. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --history --line --json urls.json
//   node tests/offline_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];
const post = async (url, said) => (await fetch(url, {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify(said)})).json();
const rpc = async (method, ...params) => { const said = await post(urls.chain, {jsonrpc: "2.0", id: 1, method, params}); assert.ok(!said.error, method + JSON.stringify(said.error)); return said.result; };
const line = (word, more = {}) => post(urls.line, {do: word, ...more}).then(said => { assert.ok(!said.error, said.error); return said; });
const coins = n => { const v = BigInt(n), rest = String(v % 1000000n).padStart(6, "0").replace(/0+$/, ""); return v / 1000000n + (rest ? "." + rest : ""); };
const NAMES = {locked: "锁入", back: "退回", seller_net: "卖家净得", fee: "维护费", cost: "你付出"}, WHOLE = [...Object.keys(NAMES), "kept"], kept = path.join(urls.home, "offline");
let last;

async function main() {
  const browser = await chromium.launch(), errors = [];
  for (const [look, width, height] of [["wide", 1280, 800], ["narrow", 390, 844]]) {
    const context = await browser.newContext({viewport: {width, height}, deviceScaleFactor: 1.5, locale: "zh-CN"});
    const page = last = await context.newPage(), box = page.locator("#link-box"), check = page.locator("#link-check"), toast = page.locator("#toast");
    let asked = [], loads = 0;
    page.on("pageerror", e => errors.push(e.message));
    page.on("load", () => { loads++; });
    page.on("request", r => { const u = new URL(r.url()); if (u.origin !== new URL(urls.hall).origin) errors.push("outside " + u); if (u.pathname.startsWith("/api/")) asked.push(r.method() + " " + u.pathname.slice(5)); });
    const tab = name => page.getByRole("tab", {name}), is = async state => { await page.locator('#link-box[data-state="' + state + '"]').waitFor({timeout: 45000}); };
    const active = () => page.evaluate(() => document.activeElement.id);
    const fine = async what => {
      for (const w of look === "wide" ? [width, 900] : [320, width]) {
        await page.setViewportSize({width: w, height});
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), what + " is too wide for " + w);
      }
      await page.setViewportSize({width, height});
      assert.deepEqual((await contrast(page)).found, [], what);
      if (folder) await page.screenshot({path: path.join(folder, "check-" + look + "-" + what.replaceAll(" ", "-") + ".png")});
    };
    const ready = () => page.waitForFunction(() => bill && !document.querySelector("#bill").hasAttribute("aria-busy"), null, {timeout: 45000});
    /** The whole bill, page by page, as the page shows it: its sums, and each order once. */
    const whole = async () => {
      await ready();
      await page.locator("#b-size").selectOption("100");
      await page.waitForFunction(() => bill.page.size === 100);
      const orders = new Map();
      let b;
      for (;;) {
        await ready();
        b = await page.evaluate(() => bill);
        const cells = await page.locator("table.bill tbody tr").evaluateAll(all => all.map(tr => Object.fromEntries([...tr.children].map(c => [c.dataset.k.split(" ")[0], c.innerText.replace(/\s+/g, " ").trim()]))));
        b.orders.forEach((o, i) => {
          assert.ok(!orders.has(o.order), "listed twice");
          orders.set(o.order, o);
          for (const [name, title] of Object.entries(NAMES)) assert.match(cells[i][title], o[name] == null ? /^(未知|未结|当时未结) / : new RegExp("^" + coins(o[name]).replace(".", "\\.") + " " + BigInt(o[name]) + "( |$)"), name);
        });
        if (b.page.number === b.page.pages) break;
        await page.locator('#b-pages [data-go="next"]').click();
        await page.waitForFunction(n => bill.page.number === n, b.page.number + 1);
      }
      assert.equal(orders.size, b.sums.all.orders);
      return {orders, all: b.sums.all, block: b.block};
    };
    const same = (now, was) => {
      for (const name of WHOLE) assert.equal(BigInt(now.all.settled[name]), BigInt(was.all.settled[name]), "all settled orders, " + name);
      assert.deepEqual([now.all.orders, now.all.settled.orders, now.all.open, now.all.market, now.all.direct], [was.all.orders, was.all.settled.orders, was.all.open, was.all.market, was.all.direct]);
      for (const [order, o] of was.orders) {
        const n = now.orders.get(order);
        if (n.state !== o.state) assert.deepEqual([o.state, n.state, ...WHOLE.map(k => n[k])], ["unpaid", "unknown", ...WHOLE.map(() => null)], "may have been paid since: unknown, and no amount");
        else for (const name of WHOLE) assert.equal(n[name] == null ? null : BigInt(n[name]), o[name] == null ? null : BigInt(o[name]), order + " " + name);
      }
    };

    // -- as it is with the chain
    await page.goto(urls.hall);
    await page.locator(".offer").first().waitFor({timeout: 45000});
    assert.equal(await box.innerText(), "");
    const who = (await page.evaluate(() => api("state"))).address, funds = async () => [await rpc("eth_getTransactionCount", who, "pending"), (await page.evaluate(() => api("state"))).balance, (await line("mend")).sent], before = await funds();
    const nonce = async () => assert.equal(await rpc("eth_getTransactionCount", who, "pending"), before[0], "a transaction was sent");
    await tab("账单 Bill").click();
    const first = await whole();
    assert.equal(first.all.orders, urls.history.orders);

    // -- cut while it runs. The first press after that finds the door closed already, although the page did not know it yet
    await tab("我的订单").click();
    const collect = page.locator("#owed-collect"), figures = page.locator("#o-figures");
    await figures.waitFor(); await collect.waitFor();
    const told = await figures.innerText();
    await line("cut");
    await collect.click();
    await is("lost");
    await toast.getByText("现在是离线只读，不能下单、付款、签名或改动订单").waitFor();
    assert.match(await box.innerText(), /连接已断开，现在只读[\s\S]*Connection lost, read only[\s\S]*连不上测试链。[\s\S]*The test chain does not answer/);
    assert.match(await page.locator("#who").innerText(), /^断开前 Before that: 余额/);
    await nonce();
    await page.waitForTimeout(1500);  // whatever was on its way
    asked = [];
    await collect.click();
    await toast.getByText("Read only: this was not done and will not be tried again by itself").waitFor();
    for (const name of ["验收并付款", "拒收（退回一半）"]) { const act = page.locator("#orders").getByRole("button", {name}).first(); if (await act.count()) { await act.click(); assert.equal(await page.locator("dialog").count(), 0, "not even the question"); } }
    await page.waitForTimeout(8000);
    assert.deepEqual(asked, [], "a page that waits asks nothing");
    const direct = await page.evaluate(async () => Promise.all(["owed/collect", "pick", "quotes", "limit", "relay", "orders/0x" + "ab".repeat(32) + "/confirm"].map(async where => {  // past the page, at the program itself
      const r = await fetch("/api/" + where, {method: "POST", headers: {"x-peercompute-key": key, "content-type": "application/json"}, body: "{}"});
      return [r.status, r.headers.get("x-peercompute-link"), (await r.json()).error];
    })));
    for (const said of direct) assert.deepEqual(said, [503, "lost", "read_only"]);
    await fine("lost");
    await tab("流式按量").click();
    await tab("我的订单").click();
    await page.waitForTimeout(500);
    if (/未知/.test(await figures.innerText())) assert.doesNotMatch(await figures.innerText(), /^0/m, "what cannot be read is no 0");

    // -- a check while it is still cut, by the keyboard; then nothing happens by itself although the chain is back
    await check.focus(); await page.keyboard.press("Enter");
    await box.getByText("核对没有通过").waitFor({timeout: 45000});
    assert.deepEqual(await page.locator("#link-steps li").evaluateAll(all => all.map(li => li.dataset.ok)), ["false", "null", "null", "null"]);
    await page.waitForFunction(() => document.activeElement.id === "link-check");
    await fine("check failed");
    await line("mend");
    asked = [];
    await page.waitForTimeout(5000);
    assert.deepEqual([asked, await box.getAttribute("data-state")], [[], "lost"]);
    await check.dblclick();
    await is("opened");
    assert.equal(asked.filter(a => a === "POST link/check").length, 1, "two clicks, one check");
    assert.equal(await active(), "link-title");
    assert.match(await box.innerText(), new RegExp("共 " + first.all.orders + " 单：未结 " + first.all.open.orders + " 单，付款未知 " + first.all.unknown.orders + " 单"));
    await page.waitForFunction(told => document.querySelector("#o-figures").innerText === told, told, {timeout: 45000}).catch(() => {});
    assert.equal((await figures.innerText()).replace(/\d+\.\d+ 小时/, ""), told.replace(/\d+\.\d+ 小时/, ""));
    assert.deepEqual(asked.filter(a => a.startsWith("POST") && a !== "POST link/check"), [], "nothing is sent again");
    await fine("opened again");
    await page.locator("#link-unknown").click();
    await page.waitForFunction(() => bill && bill.filter.state === "unknown");
    await page.locator("#link-close").click();
    assert.deepEqual([await box.innerText(), await active()], ["", "main"]);
    assert.deepEqual(await funds(), before, "no transaction and no coins");

    // -- killed, and started without the chain: the kept bill, with every amount as before, and no other page
    await page.locator("#b-state").selectOption("all");
    await line("cut");
    urls.hall = (await line("restart", {kill: true})).hall;
    asked = [];
    await page.goto(urls.hall);
    await is("offline");
    await ready();
    assert.match(await box.innerText(), /离线只读[\s\S]*缓存保存于[\s\S]*前[\s\S]*ago[\s\S]*区块 \d+/);
    assert.match(await page.locator("#who").innerText(), /^余额未知 Balance unknown/);
    assert.match(await page.locator('.sums thead [data-of="all"]').innerText(), new RegExp("缓存：共 " + first.all.orders + " 单"));
    const offline = await whole();
    same(offline, first);
    for (const name of ["找算力", "我的订单", "流式按量", "维护费", "模拟抽检"]) {
      assert.equal(await tab(name).getAttribute("aria-disabled"), "true");
      await tab(name).click({force: true});
      await toast.getByText("only the bill can be seen here").waitFor();
      assert.equal(await tab("账单 Bill").getAttribute("aria-selected"), "true");
    }
    await tab("账单 Bill").focus(); await page.keyboard.press("ArrowRight");
    assert.ok(await page.locator("#bill").isVisible());
    await page.waitForTimeout(3000);
    assert.deepEqual(asked.filter(a => !["GET link", "GET bill"].includes(a)), [], "nothing else is asked for");
    await page.locator("#b-size").selectOption("25");
    await page.waitForFunction(() => bill.page.size === 25);
    if (folder) {
      await toast.waitFor({state: "hidden", timeout: 15000});
      await page.evaluate(() => { document.activeElement.blur(); scrollTo(0, 0); });
      await page.evaluate(() => { const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT); while (walk.nextNode()) walk.currentNode.data = walk.currentNode.data.replace(/0x[0-9a-fA-F]{2,}(…[0-9a-fA-F]+)?/g, "0x…"); });
      await page.screenshot({path: path.join(folder, "offline-" + look + ".png"), fullPage: true, clip: {x: 0, y: 0, width, height: look === "wide" ? 1080 : 1500}});
    }
    await fine("offline");
    await page.reload();
    await is("offline");
    same(await whole(), first);

    // -- the check: first while it is still cut, then with the chain. The page is loaded again once
    await check.click();
    await box.getByText("核对没有通过").waitFor({timeout: 45000});
    await fine("offline check failed");
    await line("mend");
    asked = []; loads = 0;
    await check.dblclick();
    await is("opened");
    await ready();
    assert.deepEqual([asked.filter(a => a === "POST link/check").length, await active()], [1, "link-title"]);
    same(await whole(), first);
    await page.waitForTimeout(2000);
    assert.equal(loads, 1, "loaded again once");
    assert.deepEqual(asked.filter(a => a.startsWith("POST") && a !== "POST link/check"), []);
    assert.equal(await tab("找算力").getAttribute("aria-disabled"), null);
    await page.locator("#link-orders").click();
    await figures.waitFor({timeout: 45000});
    assert.deepEqual(await funds(), before, "no transaction and no coins");
    await page.reload();
    await page.locator(".offer").first().waitFor({timeout: 45000});
    assert.equal(await box.innerText(), "", "said once");

    // -- without a kept bill, and with a damaged one: no sums at all, but how many orders are on record
    await line("cut");
    await collect.or(page.locator(".offer")).first().waitFor();
    fs.rmSync(kept, {recursive: true}); fs.mkdirSync(kept, {mode: 0o700});
    if (look === "wide") fs.writeFileSync(path.join(kept, "x.json"), "{", {mode: 0o600});
    urls.hall = (await line("restart", {kill: true})).hall;
    await page.goto(urls.hall);
    await is("offline");
    const none = page.locator("#link-none");
    await none.waitFor();
    const records = (await page.evaluate(() => api("link"))).records;
    assert.ok(records > 100);
    assert.match(await none.innerText(), new RegExp("本机记录里有 " + records + " 单[\\s\\S]*Orders on record here: " + records + "\\."));
    assert.deepEqual((await none.innerText()).match(/\d+/g).map(Number), [records, records], "no amount and no zero");
    assert.equal(await page.locator(".sums").count(), 0);
    assert.equal(/1 份缓存已损坏/.test(await box.innerText()), look === "wide");
    await fine("no kept bill");
    await line("mend");
    await check.press("Enter");
    await is("opened");
    same(await whole(), first);
    assert.deepEqual(await funds(), before, "no transaction and no coins");
    if (look === "wide") fs.rmSync(path.join(kept, "x.json"));
    await fine("opened after no kept bill");
    await context.close();
  }
  assert.deepEqual(errors, []);
  await browser.close();
  console.log("ok");
}
main().catch(async error => {
  console.error(error);
  if (last && folder) await last.screenshot({path: path.join(folder, "failed.png"), fullPage: true}).catch(() => {});
  process.exit(1);
});
