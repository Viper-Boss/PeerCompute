// Listings passed on between two simulated segments, seen by both sides, wide and narrow. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/relay_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {piece, unfold} = require("./browser_help.cjs");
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
  const quiet = page => page.locator("#toast").waitFor({state: "hidden", timeout: 15000});
  const agree = async (page, name) => { await page.locator("dialog").getByRole("checkbox").check(); await page.locator("dialog").getByRole("button", {name}).click(); };
  const value = (card, name) => card.locator("dt", {hasText: name}).first().locator("xpath=following-sibling::dd[1]");

  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const page = await open(urls.hall, width), cards = page.locator(".offer"), box = page.locator("#segments");
    await cards.first().waitFor();
    assert.equal(await cards.count(), 3);
    for (const card of await cards.all()) await unfold(card);
    const away = cards.filter({hasText: "经网段 A → B 转来（模拟）"}).first(), alice = page.locator('.offer[data-price="0.25"]').first();
    const awayPrice = await away.getAttribute("data-price");
    for (const card of await cards.all()) {
      assert.match(await value(card, "更新时间").textContent(), /^\d+ 秒前$/);
      assert.match(await value(card, "空位").textContent(), /^2 \/ 2卖家签名声明/);
      assert.match(await value(card, "排队估时").textContent(), /^无需等待/);
    }
    if (size === "wide") for (const name of ["首字延迟", "吞吐量"]) assert.equal(await value(alice, name).textContent(), "未知");
    assert.match(await box.textContent(), /已确认空位6 \/ 6/);
    await fits(page, "market " + size);
    await picture(page.locator("#market"), "relay-market-" + size);
    // the age counts on, and an old number says so
    await page.evaluate(() => document.querySelectorAll("[data-at]").forEach(n => { n.dataset.at -= 20; }));
    await page.getByText("已旧，请刷新").first().waitFor();
    // an order that is delivered but not decided, and a reservation that is not paid
    await away.getByRole("button", {name: "获取报价"}).click();
    await page.getByRole("button", {name: "预留名额"}).click();
    await page.locator("#prompt").fill("示例问题 " + size);
    await page.getByRole("button", {name: "核对并锁款"}).click();
    await agree(page, "确认锁款");
    await page.locator("#orders article", {hasText: "已交付，待你决定"}).first().waitFor({timeout: 30000});
    await page.getByRole("tab", {name: "找算力"}).click();
    await page.getByRole("button", {name: "刷新挂牌"}).click();
    await cards.nth(2).waitFor();
    await page.locator('.offer[data-price="' + awayPrice + '"]').first().getByRole("button", {name: "获取报价"}).click();
    await page.getByRole("button", {name: "预留名额"}).click();
    await page.locator("#prompt").fill("断网时不该发出的问题");
    // cut: no new order on the other side, not even the reserved one
    await box.getByRole("button", {name: "模拟断网"}).click();
    await box.getByText("两个网段已断开").waitFor();
    await page.locator("#excluded summary").click();
    await page.locator("#excluded").getByText("模拟断网，联系不上这个网段").first().waitFor();
    await page.locator("#excluded").getByText("不作为现在的空位").first().waitFor();
    assert.equal(await page.locator(".offer", {hasText: "经网段 A → B 转来"}).count(), 0);
    await quiet(page);
    await fits(page, "cut " + size);
    await picture(page.locator("#segments"), "relay-cut-" + size);
    await picture(page.locator("#excluded"), "relay-excluded-" + size);
    const money = () => page.evaluate(() => api("state").then(s => s.balance));
    const before = await money();
    await page.getByRole("button", {name: "核对并锁款"}).click();
    await agree(page, "确认锁款");
    const refused = page.locator("#orders article").first();
    await refused.getByText("联系不上这个卖家所在的网段").waitFor({timeout: 20000});
    assert.equal(await money(), before, "paid during the cut");
    await picture(refused, "relay-refused-" + size);
    // the earlier order is shown and settled as always
    const old = page.locator("#orders article", {hasText: "已交付，待你决定"}).first();
    await old.getByRole("button", {name: "查看结果"}).or(old.getByRole("button", {name: "收起结果"})).first().waitFor();
    await old.getByRole("button", {name: "验收并付款"}).click();
    await agree(page, "确认验收");
    await page.locator("#orders article", {hasText: "已验收付款"}).first().waitFor({timeout: 15000});
    await page.getByRole("tab", {name: "找算力"}).click();
    await box.getByRole("button", {name: "恢复网络"}).click();
    await box.getByText("两个网段相通").waitFor();
    await cards.nth(2).waitFor();
    // after one streamed answer there is a figure; the model is simulated, so it is not called measured
    if (size === "wide") {
      await alice.getByRole("button", {name: "流式提问"}).click();
      await page.locator("#s-text").fill("示例：讲一个故事");
      await page.getByRole("button", {name: "核对并开始"}).click();
      await agree(page, "付款并开始");
      await page.getByText("已收完").waitFor({timeout: 60000});
      await page.getByRole("tab", {name: "找算力"}).click();
      await page.getByRole("button", {name: "刷新挂牌"}).click();
    }
    const flow = value(alice, "吞吐量");
    await flow.getByText("模拟", {exact: true}).waitFor();
    assert.match(await flow.textContent(), /^P50 [\d.]+ 字符\/秒模拟模拟后端，本机计时 1 次，满 20 次才有 P95$/);
    assert.match(await value(alice, "首字延迟").textContent(), /毫秒模拟/);
    await quiet(page);
    await picture(alice, "relay-card-" + size);
    const seller = await open(urls.console, width), live = seller.locator("#live");
    await live.getByText("买家看到的挂牌声明").waitFor();
    await live.getByText("本机签名").waitFor();
    assert.match(await live.textContent(), /吞吐量P50 [\d.]+ 字符\/秒模拟/);
    await fits(seller, "console " + size);
    await picture(live, "relay-console-" + size);
    await live.getByRole("button", {name: "模拟断网"}).click();
    await live.getByText("无法确认", {exact: true}).waitFor({timeout: 10000});
    await page.waitForTimeout(2500);  // the same statement is given to everybody for a moment
    await page.getByRole("button", {name: "刷新挂牌"}).click();
    await page.locator('.offer[data-price="0.25"]').waitFor({state: "detached"});
    await live.getByRole("button", {name: "恢复网络"}).click();
    await live.getByText("2 / 2").first().waitFor({timeout: 10000});
    await page.waitForTimeout(2500);
    await page.context().close();
    await seller.context().close();
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: passing on of listings, wide 1280 and narrow 390");
}
main().catch(error => { console.error(error); process.exit(1); });
