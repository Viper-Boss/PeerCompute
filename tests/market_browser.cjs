// The table of the market, the comparison, the keyboard and the states of the page, wide and narrow, against a running
// demo. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/market_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast, whole} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

(async () => {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width, height] of [["wide", 1280, 800], ["narrow", 390, 844]]) {
    const context = await browser.newContext({viewport: {width, height}, deviceScaleFactor: 2, locale: "zh-CN", reducedMotion: "reduce"}), page = await context.newPage();
    page.on("pageerror", e => seen.push(e.message));
    page.on("console", m => { if (m.type() === "error" && !/ERR_FAILED/.test(m.text())) seen.push(m.text()); });
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    const fits = async what => { const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth); assert.ok(over <= 0, what + " is " + over + " px too wide"); };
    const picture = async name => { if (folder) await page.screenshot({path: path.join(folder, name + "-" + size + ".png")}); };
    const readable = async (what, where) => { const c = await contrast(page, where); assert.deepEqual(c.found, [], what); assert.ok(c.texts > 10); return c.lowest; };
    // the sellers cannot be asked: loading is shown, then the reason and a way to try again
    let hold = true;
    await page.route("**/api/pick", async route => { if (!hold) return route.continue(); await new Promise(go => setTimeout(go, 700)); await route.abort(); });
    await page.goto(urls.hall);
    if (size === "wide") await page.locator(".ghost").waitFor();
    else await page.locator(".ghost").waitFor({state: "attached"});
    await page.getByRole("button", {name: "再试一次"}).waitFor();
    await readable("failed");
    await picture("market-failed");
    hold = false;
    await page.getByRole("button", {name: "再试一次"}).click();
    const offers = page.locator(".offer"), prices = () => offers.evaluateAll(all => all.map(n => n.dataset.price));
    await offers.first().waitFor();
    await page.locator("#toast").waitFor({state: "hidden", timeout: 15000});
    // the first screen: everything to choose by, of the first offer at least, and where all of this runs
    for (const cell of [".name h3", ".price .n", ".total .n", ".free .cell", ".first .cell", ".flow .cell", ".queue .cell", ".rep .n"]) {
      const box = await offers.first().locator(cell).boundingBox();
      assert.ok(box.y >= 0 && box.y + box.height <= height, cell + " is not on the first screen");
    }
    assert.match(await page.locator(".strip").textContent(), /仅本机测试链.*模拟 USDC，没有真实价值，不是真的 USDC/);
    for (const card of await offers.all()) for (const name of ["price", "total", "free", "first", "flow", "queue", "rep"])
      assert.ok(await card.locator("td." + name + " .k").count(), name + " does not say whose figure it is");
    await picture("market-first");
    await fits("market");
    await readable("market");
    await page.evaluate(() => scrollTo(0, document.body.scrollHeight));
    assert.ok(await page.locator(".strip").evaluate(n => n.getBoundingClientRect().top === 0), "where this runs stays in sight");
    await page.evaluate(() => scrollTo(0, 0));
    // the estimate follows the lengths; a price for each use does not
    if (size === "narrow") { await page.getByRole("button", {name: "更多筛选"}).click(); await page.locator("#f-budget").waitFor(); }
    const mixed = page.locator('.offer[data-price="0.25"]').first();
    assert.match(await mixed.locator(".total").textContent(), /0\.25按次估算按量约 0\.34/);
    await page.locator("#f-answer").fill("300");
    assert.match(await mixed.locator(".total").textContent(), /约 0\.14按量估算按次 0\.25/);
    await page.locator("#f-answer").fill("x");
    assert.equal(await page.locator("#f-answer").getAttribute("aria-invalid"), "true");
    assert.match(await mixed.locator(".total").textContent(), /按量无法估算/);
    await page.locator("#f-answer").fill("300");
    // order: unknown figures are last both ways
    const up = [...await prices()].sort((a, b) => a - b);
    if (size === "wide") {
      const head = page.locator(".market thead").getByRole("button", {name: "单价"});
      await head.click();
      assert.deepEqual(await prices(), up);
      assert.equal(await page.locator("th[aria-sort]").getAttribute("aria-sort"), "ascending");
      assert.ok(await page.evaluate(() => document.activeElement.dataset.act === "sort-price"), "the focus stays where it was");
      await page.keyboard.press("Enter");
      assert.deepEqual(await prices(), up.toReversed());
      assert.equal(await page.locator("th[aria-sort]").getAttribute("aria-sort"), "descending");
    }
    await page.locator("#f-sort").selectOption("first");
    await page.evaluate(() => { const r = rows.find(x => money(x.price) === "0.32"); r.measured = {first_ms_p50: 80, chars_per_s_p50: 90, answers: 3, simulated: true}; r.verified = false; showMarket(); });
    assert.equal((await prices())[0], "0.32", "the only known one is first");
    // a valid World ID first, if wanted; a simulated proof says so
    await page.evaluate(() => { const r = rows.find(x => money(x.price) === "0.25"); r.verified = true; r.identity_mode = "mock"; showMarket(); });
    assert.equal((await prices())[0], "0.25");
    await mixed.getByText("模拟 World ID").waitFor();
    assert.equal(await page.getByText("World ID 已验证").count(), 0);
    const asked = page.waitForRequest(r => r.url().endsWith("/api/pick"));
    await page.locator("#f-verified").uncheck();
    assert.equal((await asked).postDataJSON().prefer_certified, false);
    await page.locator("#f-verified").check();
    await page.locator("#f-sort").selectOption("rank");
    await page.waitForTimeout(700);
    // side by side
    for (const price of up.slice(0, 3)) await page.locator('.offer[data-price="' + price + '"] .tick input').first().check();
    if (up.length > 3) { await page.locator('.offer[data-price="' + up[3] + '"] .tick input').first().click(); await page.getByText("最多对比 3 家").waitFor(); }
    await page.getByRole("button", {name: "并排比较"}).focus();
    await page.keyboard.press("Enter");
    const box = page.locator("dialog");
    await box.getByText("并排比较").waitFor();
    assert.equal(await box.locator("thead th").count(), 4);
    assert.equal(await box.getByText("最低", {exact: true}).count(), 2, "only prices are ranked");
    await readable("comparison", "dialog");
    await picture("market-compare");
    await page.keyboard.press("Escape");
    await box.waitFor({state: "detached"});
    await page.getByRole("button", {name: "清空"}).click();
    await page.locator("#tray").waitFor({state: "hidden"});
    // with the keyboard alone: open one offer, go to the next one, ask for its price
    const first = offers.first().getByRole("button", {name: /^详情/});
    await first.focus();
    await page.keyboard.press("Enter");
    await offers.first().getByText("挂牌来源").waitFor();
    assert.equal(await offers.first().locator('[data-act="more"]').getAttribute("aria-expanded"), "true");
    await readable("details");
    if (folder) await whole(page, path.join(folder, "market-details-" + size + ".png"));
    await fits("details");
    await page.keyboard.press("ArrowDown");
    assert.ok(await offers.nth(1).evaluate(n => n.contains(document.activeElement)), "down goes to the next offer");
    const ring = await page.evaluate(() => getComputedStyle(document.activeElement).outlineStyle);
    assert.equal(ring, "solid", "one can see where one is");
    // nothing fits
    await page.locator("#f-model").fill("没有这个模型");
    await page.getByText("没有符合条件的挂牌").waitFor();
    await page.locator("#excluded").getByText("模型不符").first().waitFor();
    await readable("nothing fits");
    await picture("market-empty");
    await page.getByRole("button", {name: "清除筛选"}).click();
    await offers.first().waitFor();
    await page.locator("#f-use").check();
    assert.deepEqual(await prices(), ["0.25"]);
    await page.getByText(/不支持按量 \d 家/).waitFor();
    await context.close();
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: the market, side by side, keyboard, states and contrast, wide 1280 and narrow 390");
})().catch(e => { console.error(e); process.exit(1); });
