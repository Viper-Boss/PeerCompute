// Both local pages in a real browser, wide and narrow, against a running demo. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --strange-text --json urls.json
//   node tests/pages_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {unfold} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

async function rpc(method, params = []) {
  const response = await fetch(urls.chain, {method: "POST", headers: {"content-type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method, params})});
  return (await response.json()).result;
}
async function main() {
  const browser = await chromium.launch(), seen = [];
  async function open(url, width) {
    const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"});
    const page = await context.newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("console", m => { if (m.type() === "error" && !m.text().includes("409")) seen.push("console " + m.text()); });
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    await page.goto(url);
    return page;
  }
  async function fits(page, what) {
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(wide <= 0, what + " is " + wide + " px too wide");
  }
  async function picture(page, name) {
    if (folder) await page.screenshot({path: path.join(folder, name + ".png"), fullPage: true});
  }
  async function agree(page, button) {
    const box = page.locator("dialog"), go = box.getByRole("button", {name: button});
    assert.ok(await go.isDisabled(), "nothing without the tick");
    await box.getByRole("checkbox").check();
    await go.click();
  }
  // An appeal from the seller's console, the buyer's answer and correction. No money moves.
  async function dispute(page, order, buyer, start) {
    const money = await page.locator("#who").textContent();
    await order.getByRole("button", {name: "争议与更正"}).click();
    await order.getByText("未申诉").waitFor();
    assert.equal(await order.getByRole("button", {name: "登记我的说明"}).count(), 0, "nothing to answer yet");
    const seller = await open(urls.console, 1280);
    const cases = seller.locator("#cases");
    await cases.getByRole("button", {name: "申诉", exact: true}).click();
    const box = seller.locator("dialog");
    await box.locator("textarea").fill("示例理由：<b>答案符合约定</b>");
    assert.ok(await box.getByRole("button", {name: "登记申诉"}).isDisabled(), "nothing without the tick");
    if (folder) await seller.screenshot({path: path.join(folder, "appeal-wide.png")});
    await box.getByRole("checkbox").nth(1).check();
    await box.getByRole("button", {name: "登记申诉"}).click();
    await cases.getByText("已申诉，待复核").waitFor({timeout: 15000});
    await fits(seller, "cases wide");
    if (folder) await cases.screenshot({path: path.join(folder, "cases-wide.png")});
    await order.getByRole("button", {name: "争议与更正"}).click();
    await order.getByRole("button", {name: "争议与更正"}).click();
    await order.getByRole("button", {name: "登记我的说明"}).click();
    await page.locator("dialog textarea").fill("示例说明");
    await page.locator("dialog").getByRole("checkbox").nth(1).check();
    await page.getByRole("button", {name: "登记说明"}).click();
    await order.getByText("双方已说明，待复核").waitFor({timeout: 15000});
    await fits(page, "dispute narrow");
    if (folder) {
      await page.locator("#toast").waitFor({state: "hidden"});
      await order.screenshot({path: path.join(folder, "dispute-narrow.png")});
    }
    await order.getByRole("button", {name: "更正：我拒收错了"}).click();
    await page.locator("dialog textarea").fill("示例更正：当时点错了");
    await page.locator("dialog").getByRole("checkbox").nth(1).check();
    await page.getByRole("button", {name: "确认更正"}).click();
    await order.getByText("买家已更正拒收").waitFor({timeout: 15000});
    await order.getByText("已拒收，已分账").or(order.getByText("已拒收")).first().waitFor();
    assert.equal(await order.locator(".why b").count(), 0);
    assert.equal(await nonce(buyer), start + 2, "one entry each");
    assert.equal(await page.locator("#who").textContent(), money, "money moved");
    await order.getByRole("button", {name: "争议与更正"}).click();
    await page.getByRole("tab", {name: "找算力"}).click();
    await page.locator("#f-budget").fill("0.3");
    const card = page.locator('.offer[data-price="0.25"]').first();
    await unfold(card);
    await card.getByRole("button", {name: "为什么是这个分数"}).click();
    await card.getByText("更正后重算").waitFor();
    const shown = (await card.textContent()).match(/评分(\d+\.\d) \/ 100/)[1];
    assert.ok((await card.locator(".why table").textContent()).includes(shown), "card and explanation show different scores");
    await fits(page, "second count narrow");
    if (folder) await card.screenshot({path: path.join(folder, "second-count-narrow.png")});
    await page.getByRole("tab", {name: "我的订单"}).click();
    await order.waitFor();
    await seller.context().close();
  }
  const nonce = address => rpc("eth_getTransactionCount", [address, "latest"]).then(Number);
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const page = await open(urls.hall, width);
    const card = page.locator('.offer[data-price="0.25"]').first();
    await card.waitFor();
    assert.ok(!page.url().includes("key"), "the key leaves the address bar");
    assert.equal(await page.title(), "PeerCompute 交易大厅");
    assert.equal(await page.locator(".offer img, .offer b").count(), 0, "text of a seller made elements");
    assert.ok(await page.getByText("<img src=x onerror").first().isVisible());
    await fits(page, "market " + size);
    await picture(page, "market-" + size);
    if (size === "narrow") await page.getByRole("button", {name: "更多筛选"}).click();
    await page.locator("#f-budget").fill("0.2");
    await card.waitFor({state: "detached"});
    const out = page.locator("#excluded");
    await out.locator("summary").click();
    await out.getByText("超出预算：0.25 模拟 USDC，上限 0.2 模拟 USDC").first().waitFor();
    await fits(page, "excluded " + size);
    await picture(page, "excluded-" + size);
    await page.locator("#f-budget").fill("0.3");
    await card.waitFor();
    await page.locator("#f-wait").fill("20");
    await page.getByText("没有实测时延，不能当作零").first().waitFor();
    assert.equal(await page.locator(".offer").count(), 0, "unmeasured is not fast");
    await page.locator("#f-unmeasured").check();
    await unfold(card);
    await card.getByText("未实测，不等于零").waitFor();
    await page.locator("#f-unmeasured").uncheck();
    await page.locator("#f-wait").fill("");
    await card.waitFor();
    // why this score: new, corrected, above the capacity
    await page.locator("#f-budget").fill("0.4");
    await page.locator('.offer[data-price="0.32"]').waitFor();
    for (const [price, name, words] of [["0.25", "new", size === "wide" ? "不是好评" : "成交太少"],
        ["0.18", "corrected", "原声明仍保留"], ["0.32", "flagged", "评分已下调"]]) {
      const one = page.locator('.offer[data-price="' + price + '"]').first();
      await unfold(one);
      await one.getByRole("button", {name: "为什么是这个分数"}).click();
      await one.locator(".why").getByText(words).first().waitFor();
      await one.locator(".why").getByText("不认定欺诈").waitFor();
      await fits(page, name + " " + size);
      if (folder) await one.screenshot({path: path.join(folder, "review-" + name + "-" + size + ".png")});
      await one.getByRole("button", {name: "为什么是这个分数"}).click();
      assert.equal(await one.locator(".why").count(), 0);
    }
    await page.locator("#f-budget").fill("0.3");
    await page.locator('.offer[data-price="0.32"]').waitFor({state: "detached"});
    // cancel: no transaction
    const buyer = await page.evaluate(() => api("state").then(s => s.address));
    const start = await nonce(buyer);
    await card.getByRole("button", {name: "获取报价"}).click();
    await page.getByText("这笔钱最后去哪里").waitFor();
    await page.getByRole("button", {name: "预留名额"}).click();
    await page.locator("#prompt").waitFor();
    await fits(page, "quote " + size);
    await page.locator("#prompt").fill("示例问题：什么是哈希？");
    await picture(page, "quote-" + size);
    await page.getByRole("button", {name: "核对并锁款"}).click();
    await page.locator("dialog").waitFor();
    if (folder) await page.screenshot({path: path.join(folder, "confirm-" + size + ".png")});
    await page.getByRole("button", {name: "返回，不操作"}).click();
    await page.getByRole("button", {name: "取消（不付款）"}).click();
    await page.getByText("没有锁款，没有链上交易").waitFor();
    assert.equal(await nonce(buyer), start, "cancelling sent a transaction");
    // pay, with an impatient double click on the last button
    await card.getByRole("button", {name: "获取报价"}).click();
    await page.getByRole("button", {name: "预留名额"}).click();
    await page.locator("#prompt").fill("示例问题：什么是哈希？<b>x</b>");
    await page.getByRole("button", {name: "核对并锁款"}).click();
    const box = page.locator("dialog");
    await box.getByRole("checkbox").check();
    await box.getByRole("button", {name: "确认锁款"}).dblclick();
    const order = page.locator("#orders article").first();
    await order.getByText("已交付，待你决定").waitFor({timeout: 30000});
    assert.equal(await nonce(buyer), start + 2, "one approval and one payment");
    if (!await order.locator("pre").count()) await order.getByRole("button", {name: "查看结果"}).click();
    await order.locator("pre").nth(1).waitFor();
    assert.equal(await order.locator("pre b").count(), 0);
    await fits(page, "order " + size);
    await picture(page, "order-" + size);
    if (size === "wide") {
      await order.getByRole("button", {name: "验收并付款"}).click();
      await agree(page, "确认验收");
      await order.getByText("已验收付款").waitFor({timeout: 15000});
    } else {
      await order.getByRole("button", {name: "拒收"}).click();
      if (folder) await page.screenshot({path: path.join(folder, "reject-" + size + ".png")});
      await agree(page, "确认拒收");
      await order.getByText("已拒收").waitFor({timeout: 15000});
    }
    assert.equal(await nonce(buyer), start + 3);
    if (size === "narrow") await dispute(page, order, buyer, start + 3);
    const before = await nonce(buyer);
    // another seller for the ended order: a new quote and a new yes, nothing by itself
    await order.getByRole("button", {name: "换个卖家"}).click();
    await page.getByText("为已结束的订单另选卖家").waitFor();
    await page.locator("#excluded").getByText("原单的卖家").waitFor();
    await page.locator("#f-budget").fill("0.4");
    const next = page.locator('.offer[data-price="0.32"]');
    await next.waitFor();
    await fits(page, "switch " + size);
    await next.getByRole("button", {name: "获取报价"}).click();
    await page.getByText("替换原单").first().waitFor();
    await page.getByRole("button", {name: "预留名额"}).click();
    await page.locator("#prompt").waitFor();
    assert.equal(await page.locator("#prompt").inputValue(), "示例问题：什么是哈希？<b>x</b>");
    assert.equal(await nonce(buyer), before, "looking for another seller paid something");
    await fits(page, "switch quote " + size);
    await picture(page, "switch-" + size);
    await page.getByRole("button", {name: "核对并锁款"}).click();
    await page.locator("dialog").getByText("同意换到这个新卖家").waitFor();
    await agree(page, "确认锁款");
    const second = page.locator("#orders article").first();
    await second.getByText("替换原单").waitFor();
    await second.getByText("已交付，待你决定").waitFor({timeout: 30000});
    assert.equal(await nonce(buyer), before + 2);
    await second.getByRole("button", {name: "验收并付款"}).click();
    await agree(page, "确认验收");
    await second.getByText("已验收付款").waitFor({timeout: 15000});
    await page.reload();
    await page.getByRole("tab", {name: "我的订单"}).click();
    await page.locator("#orders article").first().waitFor();
    await page.getByRole("tab", {name: "维护费"}).click();
    await page.getByText("账目相符").waitFor();
    await fits(page, "fees " + size);
    await picture(page, "fees-" + size);
    await page.getByRole("tab", {name: "模拟抽检"}).click();
    await page.getByRole("button", {name: "运行模拟抽检"}).click();
    await page.getByText("盲测结果").waitFor({timeout: 40000});
    await page.getByText("没有运行模型").waitFor();
    assert.equal(await page.locator("#checks table").first().locator("tbody tr").count(), 6);
    await fits(page, "checks " + size);
    await picture(page, "checks-" + size);
    assert.equal(await nonce(buyer), before + 3, "a simulated check sent something");

    const seller = await open(urls.console, width);
    await seller.getByText("正在接单").waitFor();
    await fits(seller, "console " + size);
    await picture(seller, "console-" + size);
    const price = seller.getByLabel("固定价（模拟 USDC／次）");
    await price.fill("0.26");
    await seller.getByRole("button", {name: "核对并保存价格"}).click();
    await agree(seller, "保存并更新挂牌");
    await seller.getByText("价格已生效，更新了 1 个挂牌").waitFor();
    await price.fill("0.25");
    await seller.getByRole("button", {name: "核对并保存价格"}).click();
    await agree(seller, "保存并更新挂牌");
    await seller.locator(".tile", {hasText: "当前售价"}).getByText("0.25", {exact: true}).waitFor();
    await seller.getByRole("button", {name: "暂停接单"}).click();
    await agree(seller, "确认暂停");
    await seller.getByText("已暂停", {exact: true}).waitFor();
    await seller.getByRole("button", {name: "恢复接单"}).click();
    await seller.getByText("正在接单").waitFor();
    if (size === "wide") {  // idle rules on, allowed, off again
      const saves = seller.getByRole("button", {name: "保存闲时策略"});
      await seller.getByText("只在我不用电脑时接单").click();
      await saves.click();
      await agree(seller, "保存");
      await seller.getByRole("button", {name: "授权闲时出售"}).click();
      await agree(seller, "授权");
      await seller.getByText("没有新的电脑状态信号").waitFor();
      await picture(seller, "idle-" + size);
      await seller.getByText("只在我不用电脑时接单").click();
      await saves.click();
      await agree(seller, "保存");
      await seller.getByText("未开启").waitFor();
      await seller.getByRole("button", {name: "恢复接单"}).click();
      await seller.getByText("正在接单").waitFor();
    }
    await page.context().close();
    await seller.context().close();
  }
  const stranger = await open(urls.hall.split("#")[0], 800);
  await stranger.getByText("请从终端显示的完整地址打开").first().waitFor();
  await browser.close();
  const real = seen.filter(line => !line.includes("401"));
  assert.deepEqual(real, []);
  console.log("PASS: both pages, wide 1280 and narrow 390");
}
main().catch(error => { console.error(error); process.exit(1); });
