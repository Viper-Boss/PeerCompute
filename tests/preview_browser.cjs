// One step to look at before going on, in a real browser, wide and narrow, against a running demo.
// Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/preview_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {piece} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

async function main() {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width, goesOn] of [["wide", 1280, true], ["narrow", 390, false]]) {
    const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"}), page = await context.newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("console", m => { if (m.type() === "error") seen.push("console " + m.text()); });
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
    const live = page.locator("#s-live"), dialog = page.locator("dialog"), card = page.locator("#s-list article").first();
    await page.locator("#s-text").fill("示例问题");
    await page.locator("#s-most").fill("600");
    await page.getByText("先看前 200 字符再决定，最多花 0.0804 模拟 USDC").click();
    await page.getByRole("button", {name: "核对并开始"}).click();
    assert.equal(await value(dialog, "先看一段"), "前 200 字符，不点“继续”最多花 0.0804 模拟 USDC");
    assert.ok(await value(dialog, "验收期") && await value(dialog, "权重摘要（卖家自报）"));
    await fits("agreement " + size);
    await picture(dialog, "preview-agree");
    await dialog.getByRole("checkbox").check();
    await dialog.getByRole("button", {name: "付款并开始"}).click();
    await live.getByText("卖家在等你决定，还剩约").waitFor({timeout: 30000});
    assert.equal(await value(live, "已确认收到，必须付"), "0 模拟 USDC");
    await fits("choice " + size);
    await picture(live, "preview-choice");
    if (goesOn) {
      await live.getByRole("button", {name: "看过了，继续"}).click();
      await page.getByText("已继续。你随时可以停止。").waitFor();
      await page.locator("#s-choice").waitFor({state: "hidden"});
    }
    await live.getByText(goesOn ? "已收完" : "提前结束", {exact: true}).waitFor({timeout: 45000});
    assert.equal(await live.getByText("回答提前结束，可能不完整").count(), goesOn ? 0 : 1);  // a cut answer does not look whole
    assert.equal(await live.getByText("已收完", {exact: true}).count(), goesOn ? 1 : 0);
    await card.getByText("已交付，待你决定").waitFor();
    assert.equal(await value(card, "结束原因") === "等不到确认，提前结束", !goesOn);
    if (!goesOn) assert.match(await value(card, "本机计数"), /输出 200 字符，0\.0804 模拟 USDC/);
    await fits("order " + size);
    await card.getByRole("button", {name: goesOn ? "验收并付款" : "拒收"}).click();
    await dialog.getByRole("checkbox").check();
    await dialog.getByRole("button", {name: goesOn ? "验收并付款" : "拒收"}).click();
    await card.getByText(goesOn ? "已验收付款" : /已拒收/).first().waitFor({timeout: 15000});
    await context.close();
  }
  assert.deepEqual(seen, []);
  await browser.close();
  console.log("PASS: one step first, wide 1280 and narrow 390");
}
main().catch(error => { console.error(error); process.exit(1); });
