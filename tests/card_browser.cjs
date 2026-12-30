// Two models on one simulated card, seen by a buyer and by one of the two sellers, wide and narrow. Not part of CI:
// needs Playwright.
//   uv run python scripts/hall_demo.py --one-card --json urls.json
//   node tests/card_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {unfold, piece} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

async function main() {
  const browser = await chromium.launch(), seen = [];
  async function open(url, width) {
    const page = await (await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"})).newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("console", m => { if (m.type() === "error" && !m.text().includes("409")) seen.push("console " + m.text()); });
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    await page.goto(url);
    return page;
  }
  const fits = async (page, what) => assert.ok(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth) <= 0, what + " is too wide");
  const picture = async (part, name) => {
    if (!folder) return;
    const take = () => piece(part, path.join(folder, name + ".png"));
    await take().catch(take);  // the page may draw the list anew at that very moment
  };
  const value = (card, name) => card.locator("dt", {hasText: name}).first().locator("xpath=following-sibling::dd[1]");
  const until = async (what, test) => {
    for (let i = 0; i < 60; i++) { if (await test()) return; await new Promise(r => setTimeout(r, 500)); }
    assert.fail(what);
  };

  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const hall = await open(urls.hall, width), cards = hall.locator(".offer");
    // The page asks once. In the second round the place of the order before may still be taken at that moment.
    await until("all five sellers", async () => await cards.nth(4).waitFor({timeout: 3000}).then(() => true, () => hall.reload().then(() => false)));
    const big = cards.filter({hasText: "模拟大模型 C"});
    await unfold(big);
    assert.match(await value(big, "开工预测").textContent(), /卖家自报.*模拟.*没有替你占位/);
    // a place is kept for the one model, so the other cannot be loaded
    await big.getByRole("button", {name: "获取报价"}).click();
    await hall.getByRole("button", {name: "预留名额"}).click();
    await hall.locator("#prompt").waitFor();
    const seller = await open(urls.card, width), live = seller.locator("#live");
    await until("the model of the reservation", async () => /模拟大模型 C（本程序）.*GB01/.test(await live.textContent()));
    assert.match(await live.textContent(), /可用显存24 \/ 24 GB模拟/);
    await fits(seller, "console " + size);
    await picture(live, "card-seller-" + size);
    const second = await open(urls.hall, width), fold = second.locator("#excluded details");
    await fold.waitFor();
    await fold.locator("summary").click();
    const waiting = fold.locator("tr", {hasText: "模拟模型 D"});
    assert.match(await waiting.textContent(), /卖家预测最迟 .*（显卡正在跑别的模型）可开工，不是排位/);
    assert.ok(!(await waiting.textContent()).includes("大模型 C"), "buyers do not learn what else is sold there");
    await fits(second, "market " + size);
    await picture(second.locator("#excluded"), "card-buyer-" + size);
    // figures that need twenty answers and some hours, drawn by the page itself from made-up numbers
    const lines = await second.evaluate(() => {
      const now = Math.floor(Date.now() / 1000), box = el("div", "panel", null, $("excluded"));
      box.id = "made-up";
      el("h3", "", "虚构数据：满 20 次以后的样子", box);
      const row = {observed_at: now, revision: 1, terms: {backend: "simulated"}, load: {slots: 2, running: 2, free_within_s: 71},
        queue: {simulated: true, start_typical_s: 14, start_within_s: 81, why: "other model",
          past: {foreseen_p50: 6, foreseen_p95: 16.7, wait_p50: 6.2, wait_p95: 48, in_time_percent: 98, samples_at_least: 200}},
        measured: {answers: 24, simulated: true, first_ms_p50: 6400, first_ms_p95: 31000, chars_per_s_p50: 41.5, chars_per_s_p5: 33.1},
        pace: {status: "slower than said", why: null, waiting: true, answers: 24, windows: []}};
      pairs(box, knownLines(row));
      for (const why of ["one slow window only", "too few answers"]) pairs(box, knownLines({...row, pace: {...row.pace, status: "unknown", why}}).filter(l => l[0] === "产能核对"));
      return box.textContent;
    });
    for (const text of ["通常 14 秒，最迟 81 秒后（显卡正在跑别的模型）卖家自报模拟", "预测 P50 6 秒，P95 17 秒；模拟计时 P50 6.2 秒，P95 48 秒；98% 不晚于预测上限",
      "P50 6.4 秒，P95 31.0 秒模拟", "P50 41.5 字符/秒，P95 33.1 字符/秒", "异常：多个时段的吞吐量低于卖家自报", "首字偏慢，多为排队或换模型，不算产能异常", "证据不足：只有一个时段偏慢",
      "证据不足：同一时段的样本太少"]) assert.ok(lines.includes(text), text + " in " + lines);
    assert.ok(!/造假|欺诈|作弊/.test(lines));
    await fits(second, "figures " + size);
    await picture(second.locator("#made-up"), "card-figures-" + size);
    // paid and answered: the seller sees what was foretold and what it became, without a 95th percentile from one order
    await hall.locator("#prompt").fill("示例问题 " + size);
    await hall.getByRole("button", {name: "核对并锁款"}).click();
    await hall.locator("dialog").getByRole("checkbox").check();
    await hall.locator("dialog").getByRole("button", {name: "确认锁款"}).click();
    await hall.locator("#orders article", {hasText: "已交付，待你决定"}).nth(size === "wide" ? 0 : 1).waitFor({timeout: 30000});
    await until("the figures of one order", async () => /近一天等待预测 P50 .*模拟计时 P50 .*满 20 次才有 P95/.test(await live.textContent()));
    await picture(live, "card-seller-after-" + size);
    await second.close();
    await seller.close();
    await hall.close();
  }
  assert.deepEqual(seen, []);
  await browser.close();
  console.log("card: buyer and seller, wide and narrow, passed");
}
main().catch(error => { console.error(error); process.exit(1); });
