// The desks of buyer and seller: figures, steps of an order, progress and stop, the way to an objection, the keyboard and
// the states of the page, wide and narrow, against a running demo. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/workspaces_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast, piece, whole} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

(async () => {
  const browser = await chromium.launch(), seen = [];
  let earned = 0n;  // base units that reached the seller, as counted here
  for (const [size, width, height] of [["wide", 1280, 800], ["narrow", 390, 844]]) {
    const open = async url => {
      const context = await browser.newContext({viewport: {width, height}, deviceScaleFactor: 2, locale: "zh-CN", reducedMotion: "reduce"}), page = await context.newPage();
      page.on("pageerror", e => seen.push(e.message));
      page.on("console", m => { if (m.type() === "error" && !/ERR_FAILED/.test(m.text())) seen.push(m.text()); });
      page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
      await page.goto(url);
      return page;
    };
    const good = async (page, what, where) => {
      const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), c = await contrast(page, where);
      assert.ok(over <= 0, what + " is " + over + " px too wide");
      assert.deepEqual(c.found, [], what);
    };
    const picture = async (page, name) => { if (folder) { await page.locator("#toast").waitFor({state: "hidden", timeout: 15000}); await whole(page, path.join(folder, name + "-" + size + ".png")); } };
    const agree = async (page, name) => { const box = page.locator("dialog:not(#wallet)"); await box.getByRole("checkbox").last().check(); await box.getByRole("button", {name}).click(); };
    const page = await open(urls.hall), orders = page.locator("#orders"), card = orders.locator("article").first();
    const tile = (root, name) => root.locator(".tile", {hasText: new RegExp("^" + name)}).locator(".big").first();
    const down = async (page, what) => page.route(what, async route => { await new Promise(go => setTimeout(go, 500)); await route.abort(); });

    // the keyboard goes through the tabs; reading, not reachable, and again
    await page.locator(".offer").first().waitFor();
    await down(page, "**/api/orders");
    await page.getByRole("tab", {name: "找算力"}).focus();
    await page.keyboard.press("ArrowRight");
    assert.equal(await page.evaluate(() => document.activeElement.id), "tab-orders");
    await orders.locator(".ghosts").waitFor();
    const alert = orders.getByRole("alert");
    await alert.getByText("连不上本机程序").waitFor();
    assert.ok(!(await alert.textContent()).includes("之前读到"), "nothing was read before");
    await good(page, "not reachable");
    await page.unroute("**/api/orders");
    await alert.getByRole("button", {name: "再试一次"}).click();
    await orders.getByRole("heading", {name: "我的订单"}).waitFor();
    assert.equal(await alert.count(), 0);
    if (size === "wide") {
      await orders.getByText("还没有固定价订单").waitFor();
      await good(page, "no orders");
      await picture(page, "desk-empty");
      await orders.getByRole("button", {name: "去找算力"}).click();
    } else await page.getByRole("tab", {name: "找算力"}).click();

    const buy = async () => {
      await page.getByRole("tab", {name: "找算力"}).click();
      await page.locator('.offer[data-price="0.25"]').first().getByRole("button", {name: "获取报价"}).click();
      await page.getByRole("button", {name: "预留名额"}).click();
      await page.locator("#prompt").fill("示例问题：什么是哈希？");
      await page.getByRole("button", {name: "核对并锁款"}).click();
      await agree(page, "确认锁款");
      await card.getByText("已交付，待你决定").waitFor({timeout: 30000});
    };
    await buy();
    assert.equal(await tile(orders, "等你决定").textContent(), "1");
    assert.equal(await tile(orders, "固定价锁定中").textContent(), "0.25");
    const track = card.locator(".steps");
    assert.deepEqual(await track.locator("li b").allTextContents(), ["锁款", "交付", "你来决定", "申诉与更正"]);
    assert.match(await track.locator('[aria-current="step"]').textContent(), /你来决定，进行中验收期还剩/);
    assert.equal(await track.locator("li.done small.num").count(), 3, "when it was, and how much was locked");
    const seller = await open(urls.console), income = seller.locator("#income"), live = seller.locator("#live");
    await income.getByRole("heading", {name: "收益与待结算"}).waitFor();
    assert.equal(await tile(income, "待结算").textContent(), "0.2475");
    const shown = () => tile(income, "已到账").textContent(), coins = n => String(Number(n) / 1e6);
    assert.equal(await shown(), coins(earned), "what waits for the buyer is not income");

    // drawing anew leaves the keyboard where it was; a lost connection leaves what was read, and goes on by itself
    await card.getByRole("button", {name: "拒收"}).focus();
    await page.evaluate(() => loadOrders(true));
    assert.match(await page.evaluate(() => document.activeElement.textContent), /^拒收/);
    await down(page, "**/api/orders");
    await alert.getByText("下面是之前读到的内容").waitFor({timeout: 12000});
    assert.ok(await card.getByRole("button", {name: "拒收"}).isVisible());
    await page.unroute("**/api/orders");
    await alert.waitFor({state: "detached", timeout: 12000});

    // rejected: the last step leads straight to the objection
    await card.getByRole("button", {name: "拒收"}).click();
    await agree(page, "确认拒收");
    const door = track.locator("li.open").getByRole("button", {name: "争议中心"});
    await door.waitFor({timeout: 15000});
    earned += 123750n;
    await door.focus();
    await page.keyboard.press("Enter");
    await card.getByText("未申诉").waitFor();
    await good(page, "rejected");
    await picture(page, "desk-rejected");
    // the next one: the ended order takes one line, and opens again
    await buy();
    const old = orders.locator("article").nth(1);
    assert.ok(await old.evaluate(n => n.classList.contains("shut")));
    await good(page, "orders");
    await picture(page, "desk-orders");
    await old.getByRole("button", {name: /^展开/}).focus();
    await page.keyboard.press("Enter");
    await old.locator(".steps").waitFor();
    assert.equal(await page.evaluate(() => document.activeElement.textContent), "收起");
    await orders.getByRole("button", {name: /^等你决定 1/}).click();
    assert.equal(await orders.locator("article").count(), 1);
    await orders.getByRole("button", {name: /^全部/}).click();
    await card.getByRole("button", {name: "验收并付款"}).click();
    await agree(page, "确认验收");
    await card.getByText("已结算").waitFor({timeout: 15000});
    earned += 247500n;
    await seller.waitForFunction(want => [...document.querySelectorAll("#income .tile")][0].querySelector(".big").textContent === want, coins(earned), {timeout: 15000});
    assert.equal(await tile(orders, "等你决定").textContent(), "0");

    // paid by use: how much is used, how far it may go, and stop, also after looking elsewhere and after a new start of the page
    await page.getByRole("tab", {name: "流式按量"}).click();
    await page.locator("#s-text").fill("示例：讲一个很长的故事");
    await page.locator("#s-most").fill("2000");
    await page.locator("#s-halt").fill("0.6");
    await page.getByRole("button", {name: "核对并开始"}).click();
    await agree(page, "付款并开始");
    const now = page.locator("#s-live"), bar = now.locator(".gauge");
    await bar.waitFor({timeout: 20000});
    await now.locator("pre").waitFor();
    const share = () => bar.locator(".bar i").first().evaluate(n => parseFloat(n.style.width));
    await page.waitForFunction(() => { const i = document.querySelector("#s-live .bar i"); return i && parseFloat(i.style.width) > 5; }, null, {timeout: 15000});
    const stop = await bar.locator(".bar b").evaluate(n => parseFloat(n.style.left));
    assert.ok(stop > 70 && stop < 80, "0.6 of 0.80 at most, not " + stop);
    assert.match(await bar.locator(".bar").getAttribute("aria-label"), /^已用 [\d.]+ 模拟 USDC，最高 0\.80\d* 模拟 USDC$/);
    const halt = now.getByRole("button", {name: "停止，只付已写出的部分"}), spot = await halt.boundingBox();
    assert.match(await halt.evaluate(n => getComputedStyle(n).backgroundColor), /^rgb\(/, "nothing shines through the button");
    assert.ok((await now.boundingBox()).y < 80, "the answer comes to the top");
    assert.ok(spot.y >= 0 && spot.y + spot.height <= height + 1, "stop is in sight");
    await good(page, "live");
    if (folder) await page.screenshot({path: path.join(folder, "desk-live-" + size + ".png")});
    await seller.locator("#income").getByText("正在回答").waitFor({timeout: 8000});
    assert.match(await live.locator(".gauge .bar").getAttribute("aria-label"), /^负载 50%$/);
    await good(seller, "seller at work");
    // Meanwhile the buyer goes on: the simulated answer ends by itself after nine seconds, and is to be stopped before.
    const pictures = (async () => { if (folder) for (const part of ["live", "income"]) await piece(seller.locator("#" + part), path.join(folder, "desk-" + part + "-seller-" + size + ".png")); })();
    pictures.catch(() => {});  // reported below
    await page.getByRole("tab", {name: "我的订单"}).click();
    await orders.getByRole("button", {name: "去看或停止"}).click();
    await page.waitForTimeout(600);  // whatever was still on its way when the page was left
    const back = await share();
    await page.waitForFunction(before => parseFloat(document.querySelector("#s-live .bar i").style.width) > before, back, {timeout: 6000});
    await page.reload();
    await page.getByRole("tab", {name: "流式按量"}).click();
    const mine = page.locator("#s-list article").first();
    await mine.getByRole("button", {name: "停止，只付已写出的部分"}).click();
    await agree(page, "停止");
    await mine.getByText("已交付，待你决定").waitFor({timeout: 20000});
    await mine.getByText("由你停止").waitFor();
    await pictures;
    assert.match(await mine.locator('[aria-current="step"]').textContent(), /你来决定/);
    await good(page, "order by use");
    await mine.getByRole("button", {name: "拒收"}).click();
    await agree(page, "拒收");
    await mine.locator("li.open").getByRole("button", {name: "争议中心"}).click();
    await mine.getByText("未申诉").waitFor({timeout: 15000});
    await good(page, "order by use, rejected");

    // the seller's page: what is there to do is one step away, and a lost connection is said once
    const net = await seller.evaluate(async () => (await api("state")).owner.income.earned.net);
    assert.ok(BigInt(net) > earned, "the rejected answer by use brought its part");
    earned = BigInt(net);
    await live.getByText("关闭，手动接单").waitFor();
    await seller.getByRole("link", {name: "去看拒收与申诉"}).click();
    assert.ok((await seller.locator("#cases").boundingBox()).y < height, "the link leads there");
    await seller.waitForFunction(n => document.querySelectorAll("#cases table:last-of-type tbody tr").length === n, size === "wide" ? 2 : 4, {timeout: 8000});  // without a click
    await seller.locator("#cases").getByRole("button", {name: "申诉", exact: true}).first().waitFor();
    await good(seller, "seller");
    await down(seller, "**/api/state");
    await live.getByRole("alert").getByText("下面是之前读到的内容").waitFor({timeout: 12000});
    await good(seller, "seller, not reachable");
    await seller.waitForTimeout(4600);
    assert.equal(await seller.getByRole("alert").filter({visible: true}).count(), 1, "said once");
    await seller.unroute("**/api/state");
    await live.getByRole("alert").waitFor({state: "detached", timeout: 12000});
    await page.context().close();
    await seller.context().close();
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: the desks of buyer and seller, steps, progress, stop, keyboard, states and contrast, wide 1280 and narrow 390");
})().catch(e => { console.error(e); process.exit(1); });
