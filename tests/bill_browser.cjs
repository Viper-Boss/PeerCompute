// The page 账单 Bill with a long history, wide and narrow, against a running demonstration with a line to the chain that can be cut:
// every amount on the page against the answer of the program, every order once over all pages, filters, reload, a bill that is over,
// a silent chain, the keyboard, and that looking at it sends nothing. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --history --line --json urls.json
//   node tests/bill_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast, connect} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];
const post = async (url, said) => (await fetch(url, {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify(said)})).json();
const rpc = async (method, ...params) => { const said = await post(urls.chain, {jsonrpc: "2.0", id: 1, method, params}); assert.ok(!said.error, method + JSON.stringify(said.error)); return said.result; };
const line = word => post(urls.line, {do: word}).then(said => { assert.ok(!said.error, said.error); return said; });
const coins = n => { const v = BigInt(n), rest = String(v % 1000000n).padStart(6, "0").replace(/0+$/, ""); return v / 1000000n + (rest ? "." + rest : ""); };
const NAMES = {locked: "锁入", back: "退回", seller_net: "卖家净得", fee: "维护费", cost: "你付出"};
let last;

async function main() {
  const browser = await chromium.launch(), errors = [];
  for (const [look, width, height] of [["wide", 1280, 800], ["narrow", 390, 844]]) {
    const context = await browser.newContext({viewport: {width, height}, deviceScaleFactor: 1.5, locale: "zh-CN", permissions: ["clipboard-read", "clipboard-write"]});
    const page = last = await context.newPage(), sent = [];
    page.on("pageerror", e => errors.push("error " + e.message));
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) errors.push("outside " + r.url()); if (r.method() === "POST" && !/\/(pick|link\/check)$/.test(r.url())) sent.push(r.url()); });
    await page.goto(urls.hall);
    const who = (await page.evaluate(() => api("state"))).address, funds = async () => [await rpc("eth_getTransactionCount", who, "latest"), (await page.evaluate(() => api("state"))).balance], before = await funds();
    const fine = async what => {
      for (const w of look === "wide" ? [width, 900] : [320, width]) {
        await page.setViewportSize({width: w, height});
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), what + " is too wide for " + w);
      }
      await page.setViewportSize({width, height});
      assert.deepEqual((await contrast(page, "#bill")).found, [], what);
    };
    const ready = () => page.waitForFunction(() => bill && !document.querySelector("#bill").hasAttribute("aria-busy"));
    const said = async () => { await ready(); return page.evaluate(() => bill); };  // the answer that the page was drawn from
    const go = async name => { await page.locator('#b-pages [data-go="' + name + '"]').click(); return said(); };
    const pick = async (name, value) => { await page.locator("#b-" + name).selectOption(value); return said(); };
    /** Every amount that is written on the page is the one of the answer, down to the last unit. */
    const compare = async b => {
      const rows = await page.locator("table.bill tbody tr").evaluateAll(all => all.map(tr => ({order: tr.dataset.order, state: tr.dataset.state, cells: Object.fromEntries([...tr.children].map(c => [c.dataset.k.split(" ")[0], c.innerText.replace(/\s+/g, " ").trim()]))})));
      assert.deepEqual(rows.map(r => r.order), b.orders.map(o => o.order));
      b.orders.forEach((o, i) => {
        for (const [name, title] of Object.entries(NAMES)) {
          const text = rows[i].cells[title];
          if (o[name] == null) assert.match(text, o.state === "open" ? /^未结 open/ : /^未知 unknown/, o.order + name);
          else assert.ok(text.startsWith(coins(o[name]) + " " + BigInt(o[name])), o.order + " " + name + ": " + text);
        }
        if (o.state === "unknown") assert.ok(o.at_most == null ? !/\d/.test(rows[i].cells["你付出"]) : rows[i].cells["你付出"].endsWith("最多 at most " + coins(o.at_most) + " " + o.at_most), "at most");
        if (o.way === "direct" && o.fee != null) assert.equal(o.fee, "0");
      });
      const figures = await page.locator(".sums tbody tr").evaluateAll(all => all.map(tr => [tr.children[0].textContent, Object.fromEntries([...tr.children].slice(1).map(c => [c.dataset.of, c.textContent]))]));
      const row = name => figures.find(([title]) => title.startsWith(name))[1];
      for (const [of, s] of Object.entries(b.sums)) {
        for (const [name, units, n] of [["你付出", s.settled.cost], ["锁入", s.settled.locked], ["− 退回", s.settled.back], ["− 在合约", s.settled.kept], ["其中卖家", s.settled.seller_net], ["其中维护费", s.settled.fee], ["市场订单", s.market.cost, s.market.orders], ["直连订单", s.direct.cost, s.direct.orders]].map(([name, units, n = s.settled.orders]) => [name, units, n]))
          if (!n) assert.deepEqual([row(name)[of], units], ["没有 none", "0"]);
          else assert.ok(row(name)[of].startsWith(coins(units) + BigInt(units)), of + " " + name + ": " + row(name)[of]);
        assert.equal(BigInt(s.settled.locked), ["back", "kept", "seller_net", "fee"].reduce((n, k) => n + BigInt(s.settled[k]), 0n));
        assert.ok(row("未结")[of].includes(s.open.orders ? s.open.orders + " 单" : "没有") && (!s.open.orders || row("未结")[of].endsWith(coins(s.open.locked) + s.open.locked)), of + " open");
        assert.ok(row("未知")[of].startsWith(s.unknown.orders ? s.unknown.orders + " 单" : "没有") && (s.unknown.at_most == null || row("未知")[of].includes("最多 at most" + coins(s.unknown.at_most) + s.unknown.at_most)), of + " unknown: " + row("未知")[of]);
      }
      const add = k => b.orders.filter(o => o.state === "settled").reduce((n, o) => n + BigInt(o[k]), 0n);
      for (const k of Object.keys(NAMES)) assert.equal(add(k), BigInt(b.sums.page.settled[k]), "the sum of this page, " + k);
    };

    // -- from the shortened lists to the bill
    const records = await page.evaluate(async () => ({orders: (await api("orders")).total, streams: (await api("streams")).total}));
    assert.ok(records.orders > 100 && records.streams > 50);
    await page.getByRole("tab", {name: "我的订单"}).click();
    const short = page.locator("#orders .note", {hasText: "只显示最近 100 单，本机记录共 " + records.orders + " 单"});
    await short.waitFor({timeout: 30000});
    assert.match(await page.locator("#o-figures").innerText(), /固定价只计最近 100 单/);
    await page.getByRole("tab", {name: "流式按量"}).click();
    const uses = page.locator("#s-list .note", {hasText: "只显示最近 50 单，本机记录共 " + records.streams + " 单"});
    await uses.waitFor({timeout: 30000});
    await uses.getByRole("button", {name: "看完整账单 See the whole bill"}).click();

    // -- every page: each order once, and the figures add up to those of everything
    let b = await said();
    assert.equal(b.sums.all.orders, urls.history.orders);
    assert.equal(await page.locator('.sums thead [data-of="all"]').innerText().then(t => t.includes("共 " + b.sums.all.orders + " 单，到区块 " + b.block)), true);
    assert.equal(await page.locator("#b-parts").isVisible(), look === "wide");
    if (look === "narrow") { await page.locator("#b-more").press("Enter"); assert.ok(await page.locator("#b-parts").isVisible()); }
    const first = b, seen = [], cost = {};
    for (let n = 1; ; n++) {
      assert.equal(b.page.number, n);
      assert.equal(b.snapshot, first.snapshot);
      await compare(b);
      seen.push(...b.orders.map(o => o.order));
      for (const o of b.orders) if (o.state === "settled") for (const k of Object.keys(NAMES)) cost[k] = (cost[k] || 0n) + BigInt(o[k]);
      if (n === b.page.pages) break;
      b = await go("next");
    }
    assert.equal(seen.length, urls.history.orders);
    assert.equal(new Set(seen).size, seen.length);
    for (const k of Object.keys(NAMES)) assert.equal(cost[k], BigInt(first.sums.all.settled[k]), "all pages together, " + k);
    assert.equal(await page.locator('#b-pages [data-go="next"]').getAttribute("aria-disabled"), "true");
    await fine("last page");

    // -- the keyboard: stays on the button from page to page, also below the list
    const next = page.locator('#b-pages [data-go="next"]');
    b = await go("first");
    await next.focus();
    for (const n of [2, 3]) { await page.keyboard.press("Enter"); await page.waitForFunction(n => bill.page.number === n, n); }
    assert.ok(await next.evaluate(x => x === document.activeElement));
    await page.locator('#b-pages-below [data-go="before"]').press("Enter");
    await page.waitForFunction(() => bill.page.number === 2 && document.activeElement.closest("#b-pages"));
    assert.match(await page.locator("#b-where").innerText(), /第 2 \/ \d+ 页，第 26–50 单[\s\S]*Page 2 of \d+, orders 26–50/);
    const whole = page.locator("table.bill tbody tr").first();
    await whole.getByRole("button", {name: "复制完整订单号"}).press("Enter");
    await page.locator("#toast").getByText("已复制完整订单号").waitFor();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), await whole.getAttribute("data-order"));

    // -- the filters: from page 1 of the same bill, each named above its sum. Together they are everything
    let together = 0;
    for (const [state, words] of [["settled", "已结清"], ["open", "未结"], ["unpaid", "没有付款"], ["unknown", "未知"], ["gaps", "本机记录有缺"]]) {
      b = await pick("state", state);
      assert.deepEqual([b.page.number, b.snapshot, b.filter.state], [1, first.snapshot, state]);
      assert.ok((await page.locator('.sums thead [data-of="filter"]').innerText()).includes(words + "，共 " + b.sums.filter.orders + " 单"), words);
      assert.ok(b.sums.filter.orders > 0, state + " is in this history");
      await compare(b);
      if (state !== "gaps") together += b.sums.filter.orders;
      if (["unknown", "gaps"].includes(state)) await fine(state);
      if (folder && state === "unknown") await page.screenshot({path: path.join(folder, "check-unknown-" + look + ".png"), fullPage: true});
    }
    assert.equal(together, urls.history.orders);
    await pick("state", "all");
    const direct = await pick("way", "direct"), market = await pick("way", "market"), use = await pick("by", "by_use");
    await compare(use);
    assert.equal(direct.sums.filter.settled.fee, "0");
    assert.equal(BigInt(direct.sums.filter.settled.cost) + BigInt(market.sums.filter.settled.cost), BigInt(first.sums.all.settled.cost));
    await pick("way", "all"); await pick("by", "all");
    b = await pick("size", "10");
    assert.equal(b.page.pages, Math.ceil(urls.history.orders / 10));
    b = await pick("size", "100");
    assert.equal(b.orders.length, 100);

    // -- the program knows this bill no longer: what is shown stays, and only the button begins a new one
    await page.evaluate(async () => { for (let i = 0; i < 5; i++) await api("bill?size=10"); });
    const failed = page.locator("#bill>.failed");
    await next.click();
    await failed.waitFor();
    assert.match(await failed.innerText(), /账单已经更新，请重新载入[\s\S]*replaced by a newer one[\s\S]*重新载入 Load again/);
    assert.equal(await page.locator("table.bill tbody tr").count(), 100);
    await fine("a bill that is over");
    await failed.getByRole("button").press("Enter");
    await failed.waitFor({state: "detached"});
    assert.notEqual((await said()).snapshot, first.snapshot);

    // -- the chain is silent: no half bill and no zero. Then the same button works
    await pick("size", "25");
    const figures = await page.locator("#b-sums").innerText();
    await line("cut");
    await page.locator("#b-again").click();
    await failed.waitFor({timeout: 60000});
    assert.match(await failed.innerText(), /没有列出账单[\s\S]*says nothing about any payment[\s\S]*再试一次 Try again/);
    assert.equal(await page.locator("#b-sums").innerText(), figures);
    await fine("silent chain");
    await line("mend");
    await failed.getByRole("button").click();
    await failed.waitFor({state: "detached", timeout: 60000});

    await connect(page);

    // -- opened anew, while the chain is silent from the start; and the same figures as before after a reload
    await page.reload();
    await page.locator(".offer").first().waitFor({timeout: 30000});
    await page.getByRole("tab", {name: "账单 Bill"}).focus();
    await line("cut");
    await page.keyboard.press("Enter");
    await failed.waitFor({timeout: 60000});
    assert.equal(await page.locator("#b-sums").count(), 0, "no figures at all");
    await line("mend");
    await failed.getByRole("button").press("Enter");
    b = await said();
    assert.deepEqual(b.sums.all, first.sums.all);
    await compare(b);
    await connect(page);
    b = await said();
    await page.locator("#link-close").click();
    await fine("first page");
    if (folder) {
      await page.locator("#toast").waitFor({state: "hidden", timeout: 15000});
      if (look === "wide") await page.locator("#b-more").click();
      await page.evaluate(() => { document.activeElement.blur(); scrollTo(0, 0); const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        while (walk.nextNode()) walk.currentNode.data = walk.currentNode.data.replace(/0x[0-9a-fA-F]{2,}(…[0-9a-fA-F]+)?/g, "0x…"); });
      await page.screenshot({path: path.join(folder, "bill-" + look + ".png"), fullPage: true, clip: {x: 0, y: 0, width, height: look === "wide" ? 1640 : 2660}});
    }
    assert.deepEqual(sent, [], "looking at the bill sent something");
    assert.deepEqual(await funds(), before, "no transaction and no coins");
    await context.close();
  }
  assert.deepEqual(errors, []);
  await browser.close();
  console.log("ok");
}
main().catch(async error => {
  console.error(error);
  if (last && folder) await last.screenshot({path: path.join(folder, "failed.png"), fullPage: true}).catch(() => {});
  process.exit(1);
});
