// The own limit for the loss of one order, on both sides, in a real browser, wide and narrow, against a running demo.
// Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/limits_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast, piece} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3], file = path.join(urls.home, "loss-limit.json");
const rpc = (method, ...params) => fetch(urls.chain, {method: "POST", headers: {"content-type": "application/json"},
  body: JSON.stringify({jsonrpc: "2.0", id: 1, method, params})}).then(r => r.json()).then(r => r.result);

let last = null;  // the page of the buyer, to say what was on it when something failed
(async () => {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    const open = async url => {
      const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN", reducedMotion: "reduce"}), page = await context.newPage();
      page.on("pageerror", e => seen.push("error " + e.message));
      page.on("console", m => { if (m.type() === "error" && !/402|409/.test(m.text())) seen.push("console " + m.text()); });
      page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
      await page.goto(url);
      return page;
    };
    const good = async (page, what) => {
      const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      assert.ok(over <= 0, what + " is " + over + " px too wide");
      assert.deepEqual((await contrast(page)).found, [], what);
    };
    // Without addresses: they are covered in the picture only.
    const picture = async (page, part, name) => {
      if (!folder) return;
      await page.locator("#toast").waitFor({state: "hidden", timeout: 15000});
      await page.evaluate(() => { const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT); while (walk.nextNode()) walk.currentNode.data = walk.currentNode.data.replace(/0x[0-9a-fA-F]{2,}(…[0-9a-fA-F]+)?/g, "0x…"); });
      await piece(part, path.join(folder, "limits-" + name + "-" + size + ".png"));
    };
    const agree = async (page, name) => { const box = page.locator("dialog:not(#wallet)"); await box.getByRole("checkbox").last().check(); await box.getByRole("button", {name}).click(); };
    const page = await open(urls.hall), own = page.locator("#own"), quote = page.locator("#quote"), cost = page.locator("#s-cost"), told = page.locator("#s-refused");
    const offer = page.locator('.offer[data-price="0.25"]').first(), go = page.getByRole("button", {name: "核对并开始"});
    last = page;
    const state = () => page.evaluate(() => api("state")), who = (await state()).address;
    // What the buyer has on the chain: transactions sent, coins, and test coins for them.
    const chain = async () => [Number(await rpc("eth_getTransactionCount", who, "latest")), (await state()).balance, await rpc("eth_getBalance", who, "latest")];
    const refusal = (path, body) => page.evaluate(([path, body]) => api(path, body).then(() => null, e => e.code), [path, body]);
    const save = async (amount, silent = true) => {
      if (await page.locator("#l-open").getAttribute("aria-expanded") === "false") await page.locator("#l-open").click();
      await page.locator("#l-most").fill(amount);
      await page.locator("#l-silent").setChecked(silent);
      await own.getByRole("button", {name: "保存限额"}).click();
      await own.locator(".pill", {hasText: amount + " 模拟 USDC"}).waitFor();
    };
    const row = (root, name) => root.locator("tbody tr", {hasText: name}).locator("td.num").allTextContents();

    // -- no limit: everything is shown, nothing is refused
    await own.getByText("没有设置").waitFor();
    await offer.getByRole("button", {name: "获取报价"}).click();
    await quote.getByText("你没有设置每单损失限额").waitFor();
    assert.deepEqual(await row(quote.locator("table").last(), "交付后"), ["0.125", "0.25"]);
    await quote.getByRole("button", {name: "预留名额"}).waitFor();
    await quote.getByRole("button", {name: "取消"}).click();

    // -- set with the keyboard alone; a wrong amount is marked
    await page.locator("#l-open").focus();
    await page.keyboard.press("Enter");
    const at = () => page.evaluate(() => document.activeElement.id);
    assert.equal(await at(), "l-open");
    await page.keyboard.press("Tab");
    assert.equal(await at(), "l-most");
    await page.keyboard.type("0,1");
    await own.getByRole("button", {name: "保存限额"}).click();
    assert.equal(await page.locator("#l-most").getAttribute("aria-invalid"), "true");
    await page.locator("#l-most").fill("0.1");
    assert.equal(await page.locator("#l-most").getAttribute("aria-invalid"), "false", "not marked any more");
    assert.ok(await page.locator("#l-silent").isChecked(), "silence counts unless one says otherwise");
    await own.getByText("验收期内不操作，就按卖家的说法付款").waitFor();
    await own.getByText("不能证明用了哪个模型，也不保证质量").waitFor();
    await good(page, "form");
    await picture(page, own, "form");
    await page.locator("#l-most").focus();
    for (let i = 0; i < 2; i++) await page.keyboard.press("Tab");
    await page.keyboard.press("Enter");
    await own.getByText("0.1 模拟 USDC").waitFor();
    assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), {version: 1, most: "100000", silent: true});

    // -- a fixed price above it: a reason, ways, no way to pay, and nothing on the chain
    const before = await chain();
    await offer.getByRole("button", {name: "获取报价"}).click();
    const no = quote.locator(".refused");
    await no.getByText("争议时最多损失 0.25 模拟 USDC，你的限额是 0.1 模拟 USDC，算上没按时异议").waitFor();
    assert.equal(await no.getAttribute("role"), "alert");
    for (const way of ["选每次不超过 0.1 模拟 USDC 的卖家", "把限额提高到 0.25 模拟 USDC"]) await no.getByText(way).waitFor();
    assert.equal(await no.getByText("只算按时异议").count(), 0, "half of the price is still too much");
    assert.equal(await quote.locator("button.do").count(), 0, "there is nothing to pay with");
    await good(page, "refused");
    const id = await page.evaluate(() => draft.id);
    assert.equal(await refusal("quotes/" + id + "/reserve", {}), "over_loss_limit", "not only the page refuses");
    assert.deepEqual(await chain(), before, "nothing was sent, nothing was paid");
    // follow a way
    await no.getByRole("button", {name: "去提高限额"}).click();
    assert.equal(await page.locator("#l-most").inputValue(), "0.25");
    await own.getByRole("button", {name: "保存限额"}).click();
    await quote.getByText("在你的限额内：争议时最多损失 0.25").waitFor();
    await quote.getByRole("button", {name: "预留名额"}).click();
    await page.locator("#prompt").fill("示例问题");
    // Lowered meanwhile, by a command for example: refused at the last moment, and the page says why.
    fs.writeFileSync(file, JSON.stringify({version: 1, most: "100000", silent: true}));
    await quote.getByRole("button", {name: "核对并锁款"}).click();
    await agree(page, "确认锁款");
    assert.match(await no.getByText("这份报价已经作废").textContent(), /没有付款/, "in the words of the program");
    assert.deepEqual(await chain(), before);
    await good(page, "refused at the payment");
    await picture(page, quote, "late");
    await save("0.25");
    await quote.getByRole("button", {name: "重新获取报价"}).click();
    await quote.getByRole("button", {name: "预留名额"}).click();
    await page.locator("#prompt").fill("示例问题");
    await quote.getByRole("button", {name: "核对并锁款"}).click();
    await page.locator("dialog").getByText("交付后没按时拒收，最多损失").waitFor();
    await agree(page, "确认锁款");
    const order = page.locator("#orders article").first();
    await order.getByText("已交付，待你决定").waitFor({timeout: 30000});
    const paid = await chain();
    assert.ok(paid[0] > before[0] && BigInt(paid[1]) === BigInt(before[1]) - 250000n, "now it was paid");
    // A lower limit afterwards does not touch it.
    fs.writeFileSync(file, JSON.stringify({version: 1, most: "1", silent: true}));
    await order.getByRole("button", {name: "验收并付款"}).click();
    await agree(page, "确认验收");
    await order.getByText("已结算").waitFor({timeout: 15000});

    // -- paid by use: numbers of the program behind the page, ways, and the button that does not pay
    await page.getByRole("tab", {name: "找算力"}).click();
    await save("0.05");
    await offer.getByRole("button", {name: "流式提问（按量）"}).click();
    await page.locator("#s-text").fill("示例：讲一个故事吧。");  // 10 characters
    await told.getByText("争议时最多损失 0.081 模拟 USDC，你的限额是 0.05").waitFor();
    assert.deepEqual([await row(cost, "第一次确认前"), await row(cost, "确认过之后")], [["0.0405", "0.081"], ["0.04", "0.08"]]);
    assert.equal(await told.getAttribute("aria-live"), "polite");
    for (const way of ["把“回答最多”降到 122 字符以内", "选每段不超过 122 字符的卖家", "选输出单价不超过每千字符 0.245004 模拟 USDC 的卖家", "只算按时异议的损失", "把限额提高到 0.081 模拟 USDC"]) await told.getByText(way).waitFor();
    await told.getByText("0.245004 模拟 USDC 的卖家，现在列出的都不符合").waitFor();
    assert.equal(await told.getByText("把问题缩短").count(), 0, "that would not help");
    const still = await chain();
    await go.click();
    await page.waitForFunction(() => document.activeElement.className.includes("refused"));
    assert.equal(await page.locator("dialog").count(), 0);
    assert.deepEqual(await chain(), still);
    await good(page, "refused by use");
    await picture(page, page.locator("#s-form"), "refused");
    // An answer that is late does not take the place of a newer one.
    let first = true;
    await page.route("**/api/streams/exposure", async route => { const late = first; first = false; const answer = await route.fetch(); if (late) await new Promise(go => setTimeout(go, 1500)); await route.fulfill({response: answer}); });
    await page.locator("#s-most").fill("400");
    await page.waitForTimeout(700);
    await page.locator("#s-most").fill("100");
    await cost.getByText("在你的限额内：争议时最多损失 0.041").waitFor();
    await page.waitForTimeout(1600);
    assert.equal(await told.locator(".refused").count(), 0, "the late one was about 400 characters");
    await page.unroute("**/api/streams/exposure");
    await page.locator("#s-most").fill("500");
    await told.getByRole("button", {name: "改成 122 字符"}).click();
    await cost.getByText("在你的限额内：争议时最多损失 0.0498").waitFor();
    await go.click();
    await page.locator("dialog").getByText("0.0498 模拟 USDC").first().waitFor();
    await agree(page, "付款并开始");
    const card = page.locator("#s-list article").first();
    await card.getByText("已交付，待你决定").waitFor({timeout: 30000});
    await card.getByText(/^按时异议 0\.\d+，没按时异议 0\.\d+ 模拟 USDC$/).waitFor();
    assert.ok((await chain())[0] > still[0]);
    await good(page, "order by use");

    // -- the limit outlives a reload; a damaged file is not taken for "no limit"
    await page.reload();
    await own.getByText("0.05 模拟 USDC").waitFor();
    fs.writeFileSync(file, '{"version": 1, "most": "50');
    const damaged = await chain();
    await page.reload();
    await own.getByText("文件已损坏").waitFor();
    await own.getByText("现在不接受任何新订单").waitFor();
    await offer.getByRole("button", {name: "流式提问（按量）"}).click();
    await page.locator("#s-text").fill("示例问题");
    await told.getByText("读不出你的损失限额，不能付款").waitFor();
    await go.click();
    assert.equal(await page.locator("dialog").count(), 0);
    await good(page, "damaged");
    // Whoever was asked already may still settle: a paid order does not need the file.
    await card.getByRole("button", {name: "验收并付款"}).click();
    await agree(page, "验收并付款");
    await card.getByText("已结算").waitFor({timeout: 15000});
    assert.equal((await chain())[0], damaged[0] + 1, "one decision, no new order");
    await own.getByRole("button", {name: "移除限额"}).click();
    await own.getByText("没有设置").waitFor();
    assert.ok(!fs.existsSync(file));

    // -- the seller's own limit
    const seller = await open(urls.console), cap = seller.locator("#cap");
    const limit = async amount => {
      if (amount == null) await cap.getByRole("button", {name: "移除限额"}).click();
      else { await seller.locator("#cap-most").fill(amount); await cap.getByRole("button", {name: "核对并保存限额"}).click(); }
      await agree(seller, amount == null ? "移除限额" : "保存限额");
      await cap.locator(".pill").first().getByText(amount == null ? "没有设置" : amount + " 模拟 USDC").waitFor();
    };
    await cap.getByText("没有限额，都接").first().waitFor();
    assert.deepEqual(await row(cap, "固定价"), ["0.125"]);
    await limit("0.02");
    await cap.locator("tr", {hasText: "固定价"}).getByText("一单也接不了").waitFor();
    await cap.locator("tr", {hasText: "分段确认"}).getByText("只接较小的").waitFor();
    await cap.getByText("已付款的订单不受影响").waitFor();
    await good(seller, "seller");
    await picture(seller, cap, "seller");
    const quiet = await chain();
    await page.locator("#s-most").fill("500");
    await cost.getByText("你没有设置每单损失限额").waitFor();
    await go.click();
    await agree(page, "付款并开始");
    const live = page.locator("#s-live .refused");
    await live.getByText("超过卖家自己的损失限额").waitFor({timeout: 15000});
    for (const words of ["没有付款", "改短", "具体数字不公开"]) await live.getByText(words).first().waitFor();
    assert.doesNotMatch(await live.textContent(), /\d/, "the seller's number is not told");
    await good(page, "refused by the seller");
    await picture(page, page.locator("#s-live"), "of-the-seller");
    await page.getByRole("tab", {name: "找算力"}).click();
    await offer.getByRole("button", {name: "获取报价"}).click();
    await no.getByText("超过卖家自己的损失限额").waitFor();
    assert.deepEqual(await chain(), quiet, "nothing was sent, nothing was paid");
    await good(page, "fixed price refused by the seller");
    // Short enough for the seller, too.
    await page.getByRole("tab", {name: "流式按量"}).click();
    await page.locator("#s-most").fill("90");
    await go.click();
    await agree(page, "付款并开始");
    await card.getByText("已交付，待你决定").waitFor({timeout: 30000});
    await limit("0");
    await cap.getByText("现在一单也卖不出去").waitFor();
    await good(seller, "nothing to sell");
    await card.getByRole("button", {name: "拒收"}).click();
    await agree(page, "拒收");
    await card.getByText("已拒收").waitFor({timeout: 15000});
    await limit(null);
    await seller.context().close();
    await page.context().close();
  }
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: loss limits of buyer and seller, refusals without a transaction, ways, reload, damaged file, wide 1280 and narrow 390");
})().catch(async e => { console.error(e, last && await last.locator("main").innerText().catch(() => "")); process.exit(1); });
