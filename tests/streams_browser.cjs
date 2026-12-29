// Answers paid by use, and the machines of a seller in two simulated segments, in a real browser, wide and narrow,
// against a running demo. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/streams_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {unfold} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

async function main() {
  const browser = await chromium.launch(), seen = [];
  async function open(url, width) {
    const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"});
    const page = await context.newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("console", m => { if (m.type() === "error") seen.push("console " + m.text()); });
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    await page.goto(url);
    return page;
  }
  async function fits(page, what) {
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(wide <= 0, what + " is " + wide + " px too wide");
  }
  async function picture(page, name) {
    if (!folder) return;
    await page.evaluate(() => getSelection().removeAllRanges());
    await page.screenshot({path: path.join(folder, name + ".png"), fullPage: true});
  }
  async function agree(page, name, twice) {
    const box = page.locator("dialog"), go = box.getByRole("button", {name});
    assert.ok(await go.isDisabled(), "nothing without the tick");
    await box.getByRole("checkbox").check();
    await (twice ? go.dblclick() : go.click());
  }
  // The seller appeals, the buyer explains and then takes the rejection back. The money stays where it is.
  async function disputed(page, seller, card) {
    async function enter(where, words, name) {
      await where.locator("dialog textarea").fill(words);
      await where.locator("dialog").getByRole("checkbox").last().check();
      await where.locator("dialog").getByRole("button", {name}).click();
    }
    await seller.reload();
    const paid = await card.getByText("退给你").locator("xpath=following-sibling::*[1]").textContent();
    await seller.getByRole("button", {name: "申诉", exact: true}).first().click();
    await enter(seller, "卖家的私下说明", "登记申诉");
    await seller.getByText("已申诉").first().waitFor({timeout: 15000});
    await fits(seller, "appeal of the seller");
    await picture(seller, "metered-appeal");
    await card.getByRole("button", {name: "争议与更正"}).click();
    await card.getByText("已申诉，待复核").waitFor();
    await card.getByRole("button", {name: "更正：我拒收错了"}).click();
    await enter(page, "买家的私下说明", "确认更正");
    await card.getByText("买家已更正拒收").waitFor({timeout: 15000});
    await card.getByText("就不再影响卖家评分").waitFor();
    assert.equal(await card.getByText("退给你").locator("xpath=following-sibling::*[1]").textContent(), paid);
    assert.equal(await page.getByText("私下说明").count(), 0, "no text of a statement is shown");
    await fits(page, "case of the buyer");
    await picture(page, "metered-corrected");
  }
  let known = 0;
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const page = await open(urls.hall, width), seller = await open(urls.console, width);
    const card = page.locator('.offer[data-price="0.25"]').first();
    await unfold(card);
    await card.getByText("2 / 2，经多数机器确认").waitFor();
    await card.getByText("无需等待").first().waitFor();
    await fits(page, "card " + size);
    await card.getByRole("button", {name: "流式提问（按量）"}).click();
    const live = page.locator("#s-live"), list = page.locator("#s-list article");
    async function start(question, most) {
      await page.locator("#s-text").fill(question);
      await page.locator("#s-most").fill(most);
      await page.getByRole("button", {name: "核对并开始"}).click();
    }
    await start("示例：<b>什么是哈希</b>", "2001");
    await page.getByText("回答长度须为 1 到 2000 字符").waitFor();
    await page.getByText("确认只表示收到，不代表认可质量").waitFor();
    await start("示例：<b>什么是哈希</b>", "2000");
    await page.locator("dialog").getByText("确认后争议，各方最多损失").waitFor();
    await page.locator("dialog").getByText("0.8015 模拟 USDC").waitFor();
    if (folder) await page.screenshot({path: path.join(folder, "stream-confirm-" + size + ".png")});
    await agree(page, "付款并开始", true);
    known++;
    await live.getByText("正在接收").waitFor({timeout: 20000});
    await live.locator("pre").waitFor();
    const early = (await live.locator("pre").textContent()).length;
    if (size === "wide") {
      await seller.getByText("正在回答").waitFor({timeout: 6000});
      await seller.getByText("买家已确认").waitFor();
      await picture(seller, "stream-seller-" + size);
      await picture(page, "stream-live-" + size);
      await live.getByText("已收完").waitFor({timeout: 30000});
      assert.ok((await live.locator("pre").textContent()).length > early, "it was read while it was written");
    } else {
      await live.getByRole("button", {name: "停止，只付已写出的部分"}).click();
      await agree(page, "停止");
      await live.getByText("已收完").waitFor({timeout: 20000});
      await picture(page, "stream-live-" + size);
    }
    await fits(page, "live " + size);
    await fits(seller, "seller " + size);
    const first = list.first();
    await first.getByText("已交付，待你决定").waitFor();
    assert.equal(await list.count(), known, "two clicks were one order");
    await first.getByText(size === "wide" ? "已写完" : "由你停止").waitFor();
    assert.ok(!(await first.textContent()).includes("0.8015 模拟 USDC，"), "only what was used");
    await first.getByRole("button", {name: "查看内容"}).click();
    await first.locator("pre").nth(1).waitFor();
    assert.equal(await page.locator("#s-list pre b, #s-live pre b").count(), 0);
    await fits(page, "order by use " + size);
    await picture(page, "stream-order-" + size);
    if (size === "wide") { await first.getByRole("button", {name: "验收并付款"}).click(); await agree(page, "验收并付款"); }
    else { await first.getByRole("button", {name: "拒收"}).click(); await agree(page, "拒收"); }
    await first.getByText(size === "wide" ? "已验收付款" : "已拒收").waitFor({timeout: 15000});
    if (size === "narrow") await disputed(page, seller, first);
    await page.getByRole("tab", {name: "维护费"}).click();
    await page.getByText("账目相符").waitFor();
    await page.getByText("市场，按量").first().waitFor();
    await fits(page, "fees " + size);
    // The machines of the seller lose each other: no new orders until they are back.
    await seller.getByText("已结清").first().waitFor({timeout: 15000});
    await seller.getByRole("button", {name: "模拟断网"}).click();
    await seller.getByText("不能确认空位，所以拒接新单").waitFor();
    await seller.getByText("断网，暂不接新单").waitFor();
    assert.equal(await seller.getByText("现在可以开工").count(), 0);
    await fits(seller, "cut " + size);
    await picture(seller, "fleet-cut-" + size);
    await page.getByRole("tab", {name: "找算力"}).click();
    await page.getByRole("button", {name: "刷新挂牌"}).click();
    await card.waitFor({state: "detached"});
    await seller.getByRole("button", {name: "恢复网络"}).click();
    await seller.getByText("经多数机器确认").waitFor();
    await page.getByRole("button", {name: "刷新挂牌"}).click();
    await card.waitFor();
    if (folder) await card.screenshot({path: path.join(folder, "fleet-card-" + size + ".png")});
    await page.context().close();
    await seller.context().close();
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: answers by use and segments, wide 1280 and narrow 390");
}
main().catch(error => { console.error(error); process.exit(1); });
