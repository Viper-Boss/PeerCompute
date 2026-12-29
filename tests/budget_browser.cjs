// The buyer's budget for answers paid by use, in a real browser, wide and narrow, against a running demo.
// Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/budget_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {piece} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

async function main() {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"}), page = await context.newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("console", m => { if (m.type() === "error" && !/409/.test(m.text())) seen.push("console " + m.text()); });
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    const fits = async what => { const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth); assert.ok(over <= 0, what + " is " + over + " px too wide"); };
    const picture = async (part, name) => {
      if (!folder) return;
      const take = () => piece(part, path.join(folder, name + "-" + size + ".png"));
      await take().catch(take);  // the page may draw it anew at that very moment
    };
    const value = async (where, name) => where.getByText(name, {exact: true}).first().locator("xpath=following-sibling::*[1]").textContent();
    await page.goto(urls.hall);
    await page.locator('.offer[data-price="0.25"]').first().getByRole("button", {name: "流式提问（按量）"}).click();
    const go = page.getByRole("button", {name: "核对并开始"}), live = page.locator("#s-live"), dialog = page.locator("dialog");
    // An emoji of several characters, as the contract counts them.
    await page.locator("#s-text").fill("示例👨‍👩‍👧");
    await page.getByText("7 字符", {exact: true}).waitFor();
    await page.getByText("按字符计费，不是按 token").first().waitFor();
    await page.locator("#s-most").fill("2000");
    await page.locator("#s-halt").fill("0.0001");
    await go.click();
    await page.getByText("不能低于问题加第一段的价格 0.0807 模拟 USDC").waitFor();
    await page.locator("#s-halt").fill("0.5");
    await go.click();
    assert.equal(await value(dialog, "锁定金额，也是最高支出"), "0.8007 模拟 USDC");
    assert.equal(await value(dialog, "花到多少就停"), "0.5 模拟 USDC");
    assert.match(await value(dialog, "Gas（另付，估计）"), /^最多约 .+ 测试 ETH，现有 .+ 测试 ETH$/);
    await dialog.getByText("也不是验收").waitFor();
    await picture(dialog, "budget-agree");
    await dialog.getByRole("checkbox").check();
    await dialog.getByRole("button", {name: "付款并开始"}).click();
    await live.getByText("正在接收").waitFor({timeout: 20000});
    await live.getByText("现在结束，最多花").waitFor();
    await page.waitForFunction(() => /已确认收到，必须付0\.[1-9]|已确认收到，必须付0\.0[1-9]/.test(document.querySelector("#s-live").textContent), null, {timeout: 15000});
    await fits("live " + size);
    await picture(live, "budget-live");
    // Lowered on the way: what is confirmed cannot be taken back.
    await page.locator("#s-lower").fill("0.01");
    await live.getByRole("button", {name: "改上限"}).click();
    await page.getByText("上限不能更低").waitFor();
    await page.locator("#s-lower").fill("0.2");
    await live.getByRole("button", {name: "改上限"}).click();
    await page.getByText("已改为花到 0.2 模拟 USDC 就停").waitFor();
    await live.getByText("已收完").waitFor({timeout: 30000});
    const card = page.locator("#s-list article").first();
    await card.getByText("已交付，待你决定").waitFor();
    assert.equal(await card.getByText("已用额度").locator("xpath=following-sibling::*[1]").textContent(), "0.1999");  // one character more would be too much
    await card.getByText("由你停止").waitFor();
    assert.match(await value(card, "Gas（另付）"), /测试 ETH$/);
    await fits("order " + size);
    await picture(card, "budget-order");
    await card.getByRole("button", {name: "验收并付款"}).click();
    await dialog.getByRole("checkbox").check();
    await dialog.getByRole("button", {name: "验收并付款"}).click();
    await card.getByText("已验收付款").waitFor({timeout: 15000});
    await context.close();
  }
  assert.deepEqual(seen, []);
  await browser.close();
  console.log("PASS: the buyer's budget, wide 1280 and narrow 390");
}
main().catch(e => { console.error(e); process.exit(1); });
