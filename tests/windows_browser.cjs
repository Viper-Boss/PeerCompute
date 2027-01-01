// Two isolated windows, one local hall, one quote. Run with scripts/browser_acceptance.py --more.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const {chromium} = require("playwright");
const {ALONE} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const local = u => u.protocol === "http:" && u.hostname === "127.0.0.1";
assert.ok(local(new URL(urls.hall)) && local(new URL(urls.chain)));

async function nonce(buyer) {
  const response = await fetch(urls.chain, {method: "POST", redirect: "error", headers: {"content-type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "eth_getTransactionCount", params: [buyer, "latest"]})});
  return Number((await response.json()).result);
}

async function agree(page, name) {
  const box = page.locator("dialog");
  await box.waitFor();
  for (const tick of await box.getByRole("checkbox").all()) await tick.check();
  await box.getByRole("button", {name}).click();
}

async function check(browser, scenario) {
  const together = scenario === "together";
  const faults = [], replies = [], sent = [], reads = [0, 0];
  let release;
  const bothReady = new Promise(ready => { release = ready; });
  async function open(i) {
    const page = await browser.newPage({viewport: {width: i ? 390 : 1280, height: 850}, locale: "zh-CN", serviceWorkers: "block"});
    page.on("pageerror", () => faults.push("script error"));
    await page.route("**/*", async route => {
      const u = new URL(route.request().url());
      if (u.origin !== new URL(urls.hall).origin) { faults.push("unexpected origin"); return route.abort(); }
      if (u.pathname.endsWith("/answer")) reads[i]++;
      if (!u.pathname.endsWith("/pay")) return route.continue();
      sent.push(i);
      if (scenario === "not-sent") return route.abort();
      if (together) {
        if (sent.length === 2) release();
        await bothReady;  // both POSTs left the pages before either hall response
      }
      const response = await route.fetch({maxRedirects: 0});
      replies[i] = await response.json();
      if (!together && !i) return route.abort();  // the first payment went through but the receipt was lost
      await route.fulfill({response});
    });
    await page.goto(urls.hall);
    return page;
  }
  const first = await open(0);
  const state = () => first.evaluate(() => api("state"));
  const before = await state(), count = await nonce(before.address);
  await first.locator('.offer[data-price="0.25"]').first().getByRole("button", {name: "获取报价"}).click();
  await first.getByRole("button", {name: "预留名额"}).click();
  await first.locator("#prompt").waitFor();
  const pages = [first], questions = ["虚构问题甲 " + scenario, "虚构问题乙 " + scenario];
  if (scenario !== "not-sent") pages.push(await open(1));
  const ids = await Promise.all(pages.map(async (page, i) => {
    await page.locator("#prompt").fill(questions[i]);
    await page.getByRole("button", {name: "核对并锁款"}).click();
    return page.evaluate(() => draft.order);
  }));
  assert.ok(ids[0] && ids.every(id => id === ids[0]), "the two windows need the same quote");
  const card = page => page.locator("#order-" + ids[0]);
  const pay = page => agree(page, "确认锁款");
  if (together) await Promise.all(pages.map(pay));
  else {
    await pay(first);
    await first.locator(".doubt").getByText("待核实").waitFor();
    if (scenario === "not-sent") {
      await first.locator(".doubt").getByRole("button", {name: "去核实"}).click();
      await first.locator("#toast").getByText(/仍待核实/).waitFor();
      await first.reload();
      const find = first.getByRole("button", {name: "查看原单", exact: true});
      await find.waitFor();
      assert.equal(await first.locator("#prompt").count(), 0, "a missing receipt cannot restore the pay button");
      await find.click();
      await first.locator("#toast").getByText(/无法据此判断是否付款/).waitFor();
      const missing = first.locator("#orders").getByText(/查不到，仍待核实/);
      await missing.waitFor();
      assert.doesNotMatch(await first.locator("#orders").innerText(), /还没有固定价订单/);
      assert.match(await first.locator("#o-figures").innerText(), /已付出\s+未知/);
      await first.locator("#tab-market").click();
      await find.waitFor();
      await first.locator("#tab-orders").click();
      await missing.waitFor();
      assert.equal(await card(first).count(), 0);
      assert.equal(await nonce(before.address), count);
      assert.equal((await state()).balance, before.balance);
      assert.deepEqual(sent, [0]);
      assert.deepEqual(faults, []);
      await first.close();
      return;
    }
    await first.waitForFunction(async id => (await api("orders/" + id)).state === "Delivered", ids[0]);
    await pay(pages[1]);
  }
  await Promise.all(pages.slice(together ? 0 : 1).map(p => card(p).getByText("已交付，待你决定").waitFor()));
  assert.deepEqual(sent.sort(), [0, 1]);
  assert.ok(replies.every(r => r.order === ids[0]));
  const duplicate = replies.findIndex(r => r.already === true);
  assert.ok(duplicate >= 0 && replies[1 - duplicate].already === false);
  const other = pages[duplicate], original = pages[1 - duplicate];
  const notice = other.locator("#orders [role=status]").filter({hasText: "没有再次锁款"});
  await notice.getByText(/原单已有锁款记录/).waitFor();
  assert.equal(reads[duplicate], 0, "the second window must not fetch the first question automatically");
  assert.ok(await other.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await card(other).getByRole("button", {name: "查看结果"}).click();
  await card(other).getByText(questions[1 - duplicate], {exact: true}).waitFor();
  if (!together) {
    if (scenario === "reload") {
      await original.reload();
      await original.getByText(/已查到原单/).waitFor();
      await original.getByRole("button", {name: "查看原单", exact: true}).click();
      assert.equal(await original.evaluate(() => sessionStorage.getItem("pending-fixed")), null);
    } else await original.locator(".doubt").getByRole("button", {name: "去核实"}).click();
    await card(original).getByText("已交付，待你决定").waitFor();
    assert.equal(reads[0], 0);
  }
  assert.equal(await original.getByText(/没有再次锁款/).count(), 0);
  assert.equal(await nonce(before.address), count + 2, "one approval and one payment");
  assert.equal(BigInt(before.balance) - BigInt((await state()).balance), 250000n);
  await card(other).getByRole("button", {name: "验收并付款"}).click();
  await agree(other, "确认验收");
  await card(other).getByText("已结算").first().waitFor();
  assert.equal(await nonce(before.address), count + 3, "one settlement");
  assert.equal(sent.length, 2);
  assert.deepEqual(faults, []);
  await Promise.all(pages.map(p => p.close()));
}

(async () => {
  const browser = await chromium.launch({args: ALONE});
  try {
    for (const scenario of ["lost", "together", "reload", "not-sent"]) await check(browser, scenario);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
