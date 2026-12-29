// The simulated wallet in a real browser, wide and narrow, against a running demo. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --wallet --json urls.json
//   node tests/wallet_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];

// The simulated issuer is an open account of the test chain of this demo.
let coin;
async function issuer(page, what) {
  const ask = async (method, params) => {
    const said = await (await fetch(urls.chain, {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify({jsonrpc: "2.0", id: 1, method, params})})).json();
    if (said.error) throw new Error(said.error.message);
    return said.result;
  };
  const selector = {"issuer()": "0x1d143848", "pause()": "0x8456cb59", "unpause()": "0x3f4ba83a"}, from = await ask("eth_call", [{to: coin, data: selector["issuer()"]}, "latest"]);
  const hash = await ask("eth_sendTransaction", [{from: "0x" + from.slice(26), to: coin, data: selector[what]}]);
  while (!await ask("eth_getTransactionReceipt", [hash])) await new Promise(r => setTimeout(r, 100));
}

async function main() {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"}), page = await context.newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("console", m => { if (m.type() === "error" && !/409/.test(m.text())) seen.push("console " + m.text()); });
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    page.on("response", async r => { if (/\/api\/wallet/.test(r.url())) { const said = await r.text().catch(() => ""); if (/"key"|private/i.test(said)) seen.push("a key in " + r.url()); coin ||= /"coin": ?\{[^}]*"address": ?"(0x[0-9a-fA-F]{40})"/.exec(said)?.[1]; } });
    const wallet = page.locator("#wallet"), money = () => page.locator("#who").textContent();
    const value = async name => wallet.getByText(name, {exact: true}).locator("xpath=following-sibling::*[1]").textContent();
    const picture = async name => { if (folder) await wallet.screenshot({path: path.join(folder, name + "-" + size + ".png")}); };
    const fits = async () => {
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth) <= 0, "the page is too wide");
      assert.ok(await wallet.evaluate(e => e.scrollWidth - e.clientWidth) <= 0, "the wallet is too wide");
    };
    const order = async (which = ".offer") => {
      await page.getByRole("tab", {name: "找算力"}).click();
      if (!await page.locator("#f-budget").isVisible()) await page.locator("#f-more").click();  // folded on a phone
      await page.locator("#f-budget").fill("0.3");
      await page.locator(which).first().getByRole("button", {name: "获取报价"}).click();
      await page.getByRole("button", {name: "预留名额"}).click();
      await page.locator("#prompt").fill("示例问题：什么是哈希？");
      await page.getByRole("button", {name: /^核对并锁款/}).click();
      const box = page.locator("dialog:not(#wallet)");
      await box.getByRole("checkbox").check();
      await box.getByRole("button", {name: /^确认锁款/}).click();
      await wallet.getByText("模拟钱包：确认付款").waitFor({timeout: 15000});
    };
    await page.goto(urls.hall);
    await page.waitForFunction(() => /[0-9]/.test(document.querySelector("#who").textContent));
    const before = await money();
    // A no, by the key Escape.
    await order();
    const most = await value("最高支出");
    assert.match(most, /^[0-9.]+ 模拟 USDC$/);
    assert.equal(await value("本次授权额度"), most + "，只够这一单");
    assert.match(await value("维护费"), /^最多 .+从卖家收入中扣/);
    assert.match(await value("Gas（另付）"), /^最多 .+ 测试 ETH$/);
    assert.match(await value("卖家没有交付"), /^全额退回/);
    assert.match(await value("收款方"), /^托管合约 0x/);
    assert.equal(await page.evaluate(() => document.activeElement.id), "w-no", "Enter must not sign by accident");
    await fits();
    await picture("wallet-pay");
    await page.keyboard.press("Escape");
    await wallet.waitFor({state: "detached"});
    await page.getByText("你在模拟钱包里拒绝了签名").first().waitFor({timeout: 15000});
    assert.equal(await money(), before);
    // Another account, and another chain: nothing can be signed, and what was shown has to be looked at again.
    await order();
    for (const [box, wrong, right] of [["#w-account", "1", "0"], ["#w-chain", "84532", "31337"]]) {
      await page.locator(box).selectOption(wrong);
      await wallet.getByText("刚才的内容作废").waitFor();
      assert.equal(await page.locator("#w-yes").count(), 0);
      assert.ok(await page.locator("#w-again").isDisabled());
      if (box === "#w-chain") await picture("wallet-changed");
      await page.locator(box).selectOption(right);
      await wallet.getByText("请重新核对后再决定").waitFor();
      assert.equal(await page.locator("#w-yes").count(), 0, "going back is no agreement");
      await page.locator("#w-again").click();
      await wallet.getByText("内容已重新读取").waitFor();
    }
    await fits();
    await page.locator("#w-yes").click();
    await wallet.waitFor({state: "detached"});
    const card = page.locator("#orders article", {hasText: "已交付，待你决定"});
    await page.getByRole("tab", {name: "我的订单"}).click();
    await card.waitFor({timeout: 30000});
    await page.waitForFunction(old => document.querySelector("#who").textContent !== old, before, {timeout: 10000});
    // The end of the order is asked for, too.
    await card.getByRole("button", {name: "拒收"}).click();
    const box = page.locator("dialog:not(#wallet)");
    await box.getByRole("checkbox").check();
    await box.getByRole("button").first().click();
    await wallet.getByText("模拟钱包：确认操作").waitFor({timeout: 15000});
    assert.match(await value("退给你"), /模拟 USDC$/);
    assert.match(await value("卖家净得"), /模拟 USDC$/);
    await fits();
    await picture("wallet-reject");
    await page.locator("#w-yes").click();
    await card.waitFor({state: "detached", timeout: 15000});
    await page.locator("#orders article", {hasText: "已拒收"}).first().waitFor();
    // The issuer pauses the coin just when the next order ends. The money stays in the contract until it is collected.
    await order('.offer[data-price="0.25"]');  // of the seller whose console is open here
    await page.locator("#w-yes").click();
    await wallet.waitFor({state: "detached"});
    await page.getByRole("tab", {name: "我的订单"}).click();
    await card.waitFor({timeout: 30000});
    await issuer(page, "pause()");
    await card.getByRole("button", {name: "拒收"}).click();
    await box.getByRole("checkbox").check();
    await box.getByRole("button").first().click();
    await wallet.getByText("模拟钱包：确认操作").waitFor({timeout: 15000});
    await page.locator("#w-yes").click();
    await card.waitFor({state: "detached", timeout: 15000});
    const kept = page.locator("#owed");
    await kept.waitFor({timeout: 20000});
    assert.match(await kept.textContent(), /有 [0-9.]+ simUSDC 没能转给你/);
    // The seller sees the same for its own part, can have it only after the pause, and then once.
    const seller = await context.newPage(), collect = seller.locator("#collect"), arrived = seller.locator("#income .tile .big").first();
    seller.on("pageerror", e => seen.push("error " + e.message));
    await seller.goto(urls.console);
    await collect.waitFor({timeout: 15000});
    await seller.getByText("有 0.12375 模拟 USDC 没能转给你").waitFor();
    const income = await arrived.textContent();
    await collect.click();
    await seller.locator("#toast:not([hidden])").waitFor({timeout: 15000});
    assert.ok(!(await seller.locator("#toast").textContent()).includes("已领取"), "collected in spite of the pause");
    assert.ok(await collect.isVisible(), "the offer stays");
    assert.ok(await seller.evaluate(() => document.documentElement.scrollWidth - innerWidth) <= 0, "the console is too wide");
    if (folder) await seller.locator("#income").screenshot({path: path.join(folder, "collect-seller-" + size + ".png")});
    await issuer(page, "unpause()");
    await collect.click();
    await seller.getByText("已领取。").waitFor({timeout: 15000});
    await collect.waitFor({state: "detached", timeout: 15000});
    assert.equal(Math.round((Number(await arrived.textContent()) - Number(income)) * 1e6), 123750);
    await seller.close();
    if (folder) await kept.screenshot({path: path.join(folder, "owed-" + size + ".png")});
    const poor = await money();
    await page.locator("#owed-collect").click();
    await wallet.getByText("模拟钱包：确认操作").waitFor({timeout: 15000});
    await wallet.getByText("提取待领款项").first().waitFor();
    await fits();
    if (folder) await picture("wallet-collect");
    await page.locator("#w-yes").click();
    await kept.waitFor({state: "detached", timeout: 15000});
    await page.waitForFunction(old => document.querySelector("#who").textContent !== old, poor, {timeout: 10000});
    await context.close();
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("the simulated wallet works, wide and narrow");
}
main().catch(error => { console.error(error); process.exit(1); });
