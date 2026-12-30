// The page of the simulated checks in stages, wide and narrow, against a running demo. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/checks_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {whole} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];
(async () => {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const page = await (await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"})).newPage();
    page.on("pageerror", e => seen.push(e.message));
    page.on("console", m => { if (m.type() === "error") seen.push(m.text()); });
    await page.goto(urls.hall);
    await page.getByRole("tab", {name: "模拟抽检"}).click();
    const before = await page.locator("#who").textContent();
    await page.getByRole("button", {name: "运行分阶段对照"}).click();
    await page.getByText("单次抽检：证据强度与预算").waitFor({timeout: 60000});
    const one = page.locator("#checks table").first(), all = page.locator("#checks table").nth(1);
    assert.equal(await one.locator("tbody tr").count(), 6);
    assert.equal(await all.locator("tbody tr").count(), 25);
    const text = await page.locator("#checks").innerText();
    for (const words of ["证据不足不扣分", "不能证明卖家运行了哪个模型", "费用上限", "60", "缺少的回答超过一成", "剩余预算不够再测一轮", "证据强"])
      assert.ok(text.includes(words), words);
    assert.equal(await page.locator("#who").textContent(), before, "no money moved");
    const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(over <= 0, size + " is " + over + " px too wide");
    if (folder) await whole(page, path.join(folder, "stages-" + size + ".png"));
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: checks in stages, evidence, budget and no claim, wide and narrow.");
})().catch(e => { console.error(e); process.exit(1); });
