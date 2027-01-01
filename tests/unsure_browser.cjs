// An action takes effect and its answer is lost on the way to the page, on both sides, against a running demo.
// Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/unsure_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

async function main() {
  const browser = await chromium.launch(), seen = [];
  async function open(url, width) {
    const page = await (await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"})).newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    await page.goto(url);
    return page;
  }
  // `press` is done with the answer lost, and a second time. Returns how often the page asked for it.
  async function lost(page, last, press, again = press) {
    const where = u => u.pathname.endsWith("/" + last), box = page.locator(".doubt");
    let asked = 0;
    const cut = async route => { asked++; if (asked === 1) { await route.fetch(); await route.abort(); } else await route.continue(); };
    await page.route(where, cut);
    await press();
    await box.getByText("待核实").waitFor({timeout: 20000});
    const words = await page.locator("#toast").textContent();
    assert.match(words, /待核实/, last);
    assert.doesNotMatch(words, /失败|没有接受|已完成|已领取/, last);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), last + " is too wide");
    assert.deepEqual((await contrast(page, ".doubt")).found, [], "hard to read");
    if (folder) await page.screenshot({path: path.join(folder, "unsure-" + last + ".png")});
    if (again) {
      await again();
      await page.locator("#toast").getByText("请先点“去核实”").waitFor();
    }
    assert.equal(asked, 1, last + " was sent again");
    const told = page.locator("#toast");
    for (let i = 0; i < 20 && await box.count(); i++) {  // as long as the payment is on its way, it stays unknown
      await box.getByRole("button", {name: "去核实"}).click();
      await told.getByText(/已核实|仍待核实/).waitFor();
      if (await box.count()) await new Promise(go => setTimeout(go, 1000));
    }
    assert.match(await told.textContent(), /已经生效，没有重复操作/, last);
    await page.unroute(where, cut);
  }
  const nonce = who => fetch(urls.chain, {method: "POST", headers: {"content-type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "eth_getTransactionCount", params: [who, "latest"]})}).then(r => r.json()).then(r => Number(r.result));
  const agree = async (page, name) => {
    const box = page.locator("dialog");
    for (const tick of await box.getByRole("checkbox").all()) await tick.check();
    await box.getByRole("button", {name}).click();
  };

  const hall = await open(urls.hall, 390), card = hall.locator('.offer[data-price="0.25"]').first();
  const buyer = await hall.evaluate(() => api("state").then(s => s.address));
  await card.getByRole("button", {name: "获取报价"}).click();
  await hall.getByRole("button", {name: "预留名额"}).click();
  await hall.locator("#prompt").fill("示例问题");
  const lock = () => hall.getByRole("button", {name: "核对并锁款"}).click(), pay = async () => { await lock(); await agree(hall, "确认锁款"); };
  const notAsked = async () => { await lock(); await hall.locator("#toast").getByText("现在不能再付").waitFor(); assert.equal(await hall.locator("dialog").count(), 0, "asked to pay again"); };
  const before = await nonce(buyer);
  await lost(hall, "pay", pay, notAsked);
  const order = hall.locator("#orders article").first();
  await order.getByText("已交付，待你决定").waitFor({timeout: 30000});
  assert.equal(await nonce(buyer), before + 2, "one approval and one payment");
  // It is shown as ended soon, so there may be no button left to press a second time.
  await lost(hall, "confirm", async () => { await order.getByRole("button", {name: "验收并付款"}).click(); await agree(hall, await hall.locator("dialog button.do").textContent()); }, null);
  await order.getByText("已结算").first().waitFor();
  assert.equal(await nonce(buyer), before + 3, "and one decision");

  const shop = await open(urls.console, 1280);
  const revision = () => shop.evaluate(() => api("state").then(s => s.owner.listings.find(l => l.state === "active").revision));
  const was = await revision();
  await lost(shop, "publish", () => shop.getByRole("button", {name: "续期并更新"}).first().click());
  assert.equal(await revision(), was + 1, "one update");
  await lost(shop, "pause", async () => { await shop.getByRole("button", {name: "暂停接单"}).click(); await agree(shop, "确认暂停"); }, null);
  await lost(shop, "resume", () => shop.getByRole("button", {name: "恢复接单"}).click(), null);
  await lost(shop, "withdraw", () => shop.getByRole("button", {name: "下架"}).first().click(), null);
  assert.deepEqual(seen, []);
  await browser.close();
  console.log("ok");
}
main().catch(error => { console.error(error); process.exit(1); });
