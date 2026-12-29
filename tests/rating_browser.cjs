// How a score counts a customer who is linked to the seller, wide and narrow, against a running demo. Needs Playwright.
//   uv run python scripts/hall_demo.py --linked --json urls.json
//   node tests/rating_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {unfold} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];
(async () => {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const page = await (await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"})).newPage();
    page.on("pageerror", e => seen.push(e.message));
    page.on("console", m => { if (m.type() === "error") seen.push(m.text()); });
    await page.goto(urls.hall);
    await page.locator(".offer").first().waitFor().catch(async e => { console.error(await page.locator("body").innerText()); throw e; });
    // The buyer got coins from the first seller, and nothing from the second one.
    for (const [price, linked] of [["0.25", true], ["0.18", false]]) {
      const card = page.locator('.offer[data-price="' + price + '"]').first();
      if (size === "wide") {
        const said = await page.evaluate(async wanted => {
          const row = rows.find(r => money(r.price) === wanted);
          const d = await api("quotes", {listing: row.node, revision: row.revision, budget: String(row.price)});
          await api("quotes/" + d.id + "/reserve", {});
          const paid = await api("quotes/" + d.id + "/pay", {amount: d.price, prompt: "示例问题", max_tokens: 64, agreed: true});
          for (;;) {
            const o = (await api("orders")).orders.find(o => o.order === paid.order);
            if (o.state === "Delivered") return api("orders/" + paid.order + "/confirm", {amount: o.amount, agreed: true, without_answer: true});
            await new Promise(go => setTimeout(go, 300));
          }
        }, price);
        assert.ok(said);
      }
      await page.getByRole("button", {name: "刷新挂牌"}).click();
      await unfold(card);
      await card.getByText("大致在").waitFor({timeout: 20000});
      await card.getByRole("button", {name: "为什么是这个分数"}).click();
      const why = card.locator(".why");
      await why.getByText("第 2 版：每个买家最多算 2 单").waitFor();
      const text = await why.innerText();
      assert.equal(text.includes("卖家给对方转过测试币"), linked);
      assert.equal(text.includes("不代表作弊"), linked);
      assert.ok(text.includes("第 1 版，仅供对照"));
      if (folder && linked) await why.screenshot({path: path.join(folder, "rating-linked-" + size + ".png")});
    }
    const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(over <= 0, size + " is " + over + " px too wide");
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: linked and other customers in the explanation of a score, wide and narrow.");
})().catch(e => { console.error(e); process.exit(1); });
