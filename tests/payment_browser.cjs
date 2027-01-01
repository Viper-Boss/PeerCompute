// The buyer's pages while nobody knows whether an order was paid, and after it became certain: the card in both languages, the order that a
// refused new one leads to, and the allowance that is left. Wide and narrow, against a running demonstration with a line that can be cut.
// What the original buttons do is in retry_browser.cjs. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --line --json urls.json
//   node tests/payment_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast, piece} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];
const post = async (url, said) => (await fetch(url, {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify(said)})).json();
const rpc = async (method, ...params) => { const said = await post(urls.chain, {jsonrpc: "2.0", id: 1, method, params}); assert.ok(!said.error, method + JSON.stringify(said.error)); return said.result; };
const line = (word, more = {}) => post(urls.line, {do: word, ...more}).then(said => { assert.ok(!said.error, said.error); return said; });
let last;

async function main() {
  const browser = await chromium.launch(), seen = [];
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    // Three sellers: one who is not paid, one whose order is refused because of that, and one who is paid at the end. A seller gives nobody a second place meanwhile.
    // The two with a measured machine share a contract, so that the allowance for one of them is no use to the third.
    const [lost, other, paid, contract] = size === "wide" ? ["0.18", "0.25", "0.32", "市场，固定价，绑定机器"] : ["0.25", "0.32", "0.32", "市场，固定价\n"], coins = new RegExp("^" + lost.replace(".", "\\.") + " 模拟 USDC");
    const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN", permissions: ["clipboard-read", "clipboard-write"]});
    const page = last = await context.newPage(), sent = [];
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside " + r.url()); });
    page.on("request", r => { if (r.method() === "POST" && !/\/(pick|exposure)$/.test(r.url())) sent.push(new URL(r.url()).pathname); });
    await page.goto(urls.hall);
    const state = () => page.evaluate(() => api("state")), who = (await state()).address, tab = name => page.getByRole("tab", {name}).click();
    const chain = async () => [Number(await rpc("eth_getTransactionCount", who, "latest")), (await state()).balance];
    const fine = async what => {
      for (const w of size === "wide" ? [width] : [320, width]) {
        await page.setViewportSize({width: w, height: 900});
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), what + " is too wide for " + w);
      }
      assert.deepEqual((await contrast(page)).found, [], what);
    };
    const picture = async (part, name) => {
      if (!folder) return;
      await page.locator("#toast").waitFor({state: "hidden", timeout: 15000});
      await part.evaluate(root => { document.activeElement.blur(); const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT); while (walk.nextNode()) {
        const was = walk.currentNode.data, now = was.replace(/0x[0-9a-fA-F]{2,}(…[0-9a-fA-F]+)?/g, "0x…");
        if (was !== now) { walk.currentNode.data = now; (root.covered ||= []).push([walk.currentNode, was]); }
      } });
      await piece(part, path.join(folder, "payment-" + name + "-" + size + ".png"));
      await part.evaluate(root => { for (const [node, was] of root.covered || []) node.data = was; root.covered = null; });
    };
    const list = page.locator("#orders article"), fact = (root, name) => root.locator(".facts>div", {hasText: name}).locator("dd").innerText();
    // Goes as far as it is let: true if the payment was sent off.
    async function pay(question, price) {
      await tab("找算力");
      const stopped = page.locator(".original"), next = async where => { await where.or(stopped).first().waitFor({timeout: 30000}).catch(async e => { throw new Error((await page.locator("#toast").textContent()) + e.message); }); return !await stopped.count(); };
      await page.locator('.offer[data-price="' + price + '"]').first().getByRole("button", {name: "获取报价"}).click();
      if (!await next(page.getByRole("button", {name: "预留名额"}))) return;
      await page.getByRole("button", {name: "预留名额"}).click();
      if (!await next(page.locator("#prompt"))) return;
      await page.locator("#prompt").fill(question);
      await page.getByRole("button", {name: "核对并锁款"}).click();
      const box = page.locator("dialog");
      for (const tick of await box.getByRole("checkbox").all()) await tick.check();
      await box.getByRole("button", {name: "确认锁款"}).click();
    }

    // -- the payment never gets to the chain, and the program cannot know that
    const before = await chain();
    await line("lose", {nth: 2, what: "request"});
    await pay("示例问题 " + size, lost);
    const order = list.first(), card = order.locator(".payment");
    await card.locator("xpath=self::*[@data-state='unknown']").waitFor({timeout: 90000});
    await card.getByText("Look up this order. Do not order again").waitFor({timeout: 60000});  // before that the program is still at work on it
    const number = await order.evaluate(n => n.id.slice("order-".length));
    assert.match(number, /^0x[0-9a-f]{64}$/);
    for (const name of ["实扣", "授权余额"]) assert.match(await fact(card, name), name === "实扣" ? /^未知\s+unknown$/ : coins, name);
    assert.match(await fact(card, "下一步"), /查询原单，不要重新下单\s+Look up this order\. Do not order again/);
    assert.match(await fact(card, "报价到期"), /还剩 \d+:\d\d\s+left, until /);
    assert.doesNotMatch(await order.innerText(), /失败|没有付款|[Nn]othing was paid|failed/, "not known, and yet told as a no");
    assert.equal(await order.getByRole("button", {name: "换个卖家"}).count(), 0, "no way to a second payment");
    assert.deepEqual(await order.getByRole("button").allInnerTexts().then(all => all.filter(t => /付|锁款|授权|重新/.test(t))), []);
    await fine("unknown");

    // -- it is asked again and again, and nothing in the page moves but the clock
    await card.evaluate(n => { n.mark = true; });
    const copy = card.getByRole("button", {name: "复制"}), clock = () => card.locator("[data-ends]").innerText();
    await copy.focus();
    const [was, top] = [await clock(), await page.evaluate(() => scrollY)];
    await page.waitForTimeout(4500);
    assert.notEqual(await clock(), was, "the clock runs");
    assert.deepEqual(await card.evaluate(n => [n.mark, n.contains(document.activeElement), scrollY]), [true, true, top], "the same card, the keyboard in it, nothing scrolled");
    await page.keyboard.press("Enter");
    await page.locator("#toast").getByText("已复制完整订单号").waitFor();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), number, "the whole number");
    await picture(order, "unknown");

    // -- looking reads only; after a reload it is there again
    let was_sent = sent.length;
    await order.getByRole("button", {name: "查询原单 Look up this order"}).click();
    await page.reload();
    await tab("我的订单");
    await card.locator("xpath=self::*[@data-state='unknown']").waitFor();
    assert.equal(sent.length, was_sent, "looking it up sent something");

    // -- another order is refused, and leads to this one
    const locked = await chain();
    await pay("另一个示例问题 " + size, other);
    const first = page.locator(".original");
    await first.waitFor({timeout: 60000});
    assert.match(await first.innerText(), /付款结果还不确定[\s\S]*No new order was made/);
    await fine("refused");
    await picture(first, "original");
    was_sent = sent.length;
    await first.getByRole("button", {name: "查询原单 Look up this order"}).press("Enter");
    await page.waitForFunction(id => document.activeElement && document.activeElement.id === id, "order-" + number);
    assert.equal(sent.length, was_sent);
    assert.deepEqual(await chain(), locked, "nothing was paid or authorised for the new one");

    // -- the quote is over: now it is certain, and the allowance stays in sight
    await rpc("evm_increaseTime", 400);
    await rpc("evm_mine");
    await card.locator("xpath=self::*[@data-state='authorised_unpaid']").waitFor({timeout: 30000});
    assert.match(await card.innerText(), /已授权未付款[\s\S]*没有付款[\s\S]*Nothing was paid/);
    assert.match(await fact(card, "实扣"), /^0 模拟 USDC/);
    assert.match(await fact(card, "授权余额"), coins);
    assert.deepEqual(await chain(), [before[0] + 1, before[1]], "one allowance, and no coins");
    const note = page.locator("#o-allowances .allowances");
    await page.reload();
    await tab("我的订单");
    await note.getByText("还有没用掉的授权").waitFor();
    assert.match(await note.innerText(), /授权不是付款[\s\S]*not a payment/);
    assert.ok((await note.innerText()).includes(contract));
    assert.equal(await page.locator("#orders .chip,#orders button", {hasText: "进行中"}).first().innerText(), "进行中 0", "it is over");
    assert.deepEqual(await note.getByRole("button").allInnerTexts(), ["复制 Copy"]);
    await fine("allowance");
    await picture(note, "allowance");

    // -- the next order with the same contract sets the allowance anew and uses it up, one with another contract leaves it. Its card follows it to the end
    await line("mend");
    await page.reload();
    await pay("示例问题，第二次 " + size, paid);
    await card.locator("xpath=self::*[@data-state='confirmed']").waitFor({timeout: 30000});
    await order.getByRole("button", {name: "验收并付款"}).waitFor({timeout: 30000});
    assert.match(await fact(card, "下一步"), /验收或拒收/);
    assert.match(await fact(card, "实扣，还没有结清"), /^0\.32 模拟 USDC/);
    assert.equal(await note.count(), size === "wide" ? 0 : 1);
    await order.getByRole("button", {name: "拒收"}).click();
    const box = page.locator("dialog");
    for (const tick of await box.getByRole("checkbox").all()) await tick.check();
    await box.locator("button.do,button.danger").last().click();
    await page.waitForFunction(id => /实扣\s*Really taken\s*0\.16 模拟 USDC/.test(document.getElementById(id)?.innerText || ""), await order.getAttribute("id"), {timeout: 30000});
    const units = n => Math.round(Number(n));
    const taken = await page.evaluate(() => api("orders").then(s => s.orders.reduce((sum, o) => sum + Number(o.payment.charged), 0)));
    if (size === "wide") assert.equal(units(before[1]) - units((await state()).balance), taken, "what all orders took is what is missing");
    assert.equal((await chain())[0], before[0] + 4, "two allowances, one payment, one decision");
    await fine("closed");

    // -- the page alone hears no answer: the quote that ends meanwhile says nothing about the payment
    if (size === "wide") {
      const where = u => u.pathname.endsWith("/pay");
      await page.route(where, async route => { await route.fetch(); await route.abort(); });
      await pay("示例问题，没有回应", paid);
      await page.locator(".doubt").getByText("待核实").waitFor();
      await page.evaluate(() => { const real = Date.now; Date.now = () => real() + 600000; });
      await page.locator("#quote").getByText("报价或预留已过期").waitFor();
      const expired = await page.locator("#quote .note", {hasText: "报价或预留已过期"}).innerText();
      assert.match(expired, /付款状态待核实.*查看原单.*不要重新下单/);
      assert.doesNotMatch(expired, /没有付款|已经付款|重新获取报价/);
      await page.unroute(where);
      await page.waitForFunction(() => api("orders").then(s => s.orders[0].state === "Delivered"), null, {timeout: 30000});
      await page.locator(".doubt").getByRole("button", {name: "去核实"}).click();
      await page.locator("#toast").getByText("已经生效，没有重复操作").waitFor();
      assert.equal(Number(await rpc("eth_getTransactionCount", who, "latest")), before[0] + 6, "one more allowance and payment");
    }
    await context.close();
  }
  assert.deepEqual(seen, []);
  await browser.close();
  console.log("ok");
}
main().catch(async error => {
  console.error(error);
  if (last && folder) await last.screenshot({path: path.join(folder, "failed.png"), fullPage: true}).catch(() => {});
  process.exit(1);
});
