// Where the money of one order is, wide and narrow, against a running demonstration with a line to the chain that can be cut: every figure
// on the page against the answer of the program and against sums made here from the raw logs of the chain, for orders of every kind and end;
// the list drawn anew around it, the link lost and checked again, the hall started without a chain. Nothing is paid, signed or sent by any
// of it. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --history --line --json urls.json
//   node tests/statement_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");
const {billReady, contrast, masked} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];
const post = async (url, said) => (await fetch(url, {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify(said)})).json();
const rpc = async (method, ...params) => { const said = await post(urls.chain, {jsonrpc: "2.0", id: 1, method, params}); assert.ok(!said.error, method + JSON.stringify(said.error)); return said.result; };
const line = (word, more = {}) => post(urls.line, {do: word, ...more}).then(said => { assert.ok(!said.error, said.error); return said; });
const PARTS = ["locked", "back", "seller_net", "fee", "in_escrow"], TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef";
const six = units => { const v = BigInt(units); return v / 1000000n + "." + String(v % 1000000n).padStart(6, "0"); };
const coin = JSON.parse(fs.readFileSync(path.join(urls.home, "..", "..", "deployment.json"), "utf8")).token.toLowerCase();
let last;

/** What the coin moved for one order, from the logs of the chain alone: no word of the program is believed but the number of the order. */
async function moved(order, buyer) {
  const logs = await rpc("eth_getLogs", {fromBlock: "0x0", toBlock: "latest", topics: [null, order]});  // whatever any contract says about this order
  const sums = {in: 0n, buyer: 0n, seller: 0n, maintenance: 0n}, txs = [...new Set(logs.map(l => l.transactionHash))];
  assert.ok(txs.length, "the chain knows " + order);
  const contract = logs[0].address.toLowerCase(), address = topic => "0x" + topic.slice(26), others = new Map();
  for (const tx of txs) for (const l of (await rpc("eth_getTransactionReceipt", tx)).logs) {
    if (l.address.toLowerCase() !== coin || l.topics[0] !== TRANSFER) continue;
    const [from, to] = [address(l.topics[1]), address(l.topics[2])], units = BigInt(l.data);
    if (to === contract) { assert.equal(from, buyer); sums.in += units; }
    else if (from === contract) { if (to === buyer) sums.buyer += units; else others.set(to, (others.get(to) || 0n) + units); }
  }
  return {contract, others, ...sums};
}

async function main() {
  const browser = await chromium.launch(), errors = [];
  for (const [look, width, height] of [["wide", 1280, 800], ["narrow", 390, 844]]) {
    const context = await browser.newContext({viewport: {width, height}, deviceScaleFactor: 2, locale: "zh-CN", permissions: ["clipboard-read", "clipboard-write"]});
    const page = last = await context.newPage();
    let asked = [];
    page.on("pageerror", e => errors.push("error " + e.message));
    page.on("request", r => {
      const u = new URL(r.url()), about = u.pathname.replace("/api/", "");
      if (u.hostname !== "127.0.0.1") errors.push("outside " + u);
      if (r.method() !== "GET" && !["pick", "link/check"].includes(about)) errors.push(r.method() + " " + about);
      if (u.pathname.startsWith("/api/")) asked.push(about);
    });
    const tab = name => page.getByRole("tab", {name}), money = () => asked.filter(a => a.endsWith("/money")).length;
    const box = (order, place = "bill") => page.locator("#money-" + place + "-" + order), toggle = (order, place = "bill") => page.locator('[aria-controls="money-' + place + "-" + order + '"]');
    const read = async (order, place) => {  // the statement as it stands on the page, once it is there
      const b = box(order, place);
      await page.waitForFunction(id => { const b = document.getElementById(id); return b && b.dataset.verdict !== "reading" && !b.querySelector(".money-body").hasAttribute("aria-busy"); }, "money-" + (place || "bill") + "-" + order, {timeout: 45000});
      return b.evaluate(b => ({verdict: b.dataset.verdict, pill: b.querySelector(".pill").textContent, text: b.innerText, numbers: (b.querySelector(".money-numbers") || {}).innerText, units: (b.querySelector(".money-units") || {}).innerText,
        parts: Object.fromEntries([...b.querySelectorAll("[data-part]")].map(dd => { const sum = dd.firstElementChild; return [dd.dataset.part, sum.classList.contains("unsure") ? [...sum.firstElementChild.children].map(n => n.textContent).join(" ") : [...sum.children].map(n => n.textContent)]; }))}));
    };
    const fine = async (what, place, order) => {
      for (const w of look === "wide" ? [width, 900] : [320, width]) {
        await page.setViewportSize({width: w, height});
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), what + " is too wide for " + w);
        if (order) assert.ok(await box(order, place).evaluate(b => [...b.querySelectorAll("*")].every(n => n.getBoundingClientRect().right <= b.getBoundingClientRect().right + 1)), what + " sticks out at " + w);
      }
      await page.setViewportSize({width, height});
      assert.deepEqual((await contrast(page)).found, [], what);
      if (folder && order) await masked(page, box(order, place), path.join(folder, "check-" + look + "-" + what.replaceAll(" ", "-") + ".png"));
    };
    const list = async () => { await tab("账单 Bill").click(); await billReady(page); await page.locator("#b-size").selectOption("100"); await page.waitForFunction(() => bill.page.size === 100); await billReady(page); };
    const onto = async order => {  // the page of the bill with this order
      for (const name of ["first", "next", "next"]) {
        if (await page.locator('tr[data-order="' + order + '"]').count()) return;
        await page.locator('#b-pages [data-go="' + name + '"]').evaluate(b => b.click()); await billReady(page);
      }
      assert.ok(await page.locator('tr[data-order="' + order + '"]').count(), "in the bill: " + order);
    };
    const unfold = async order => { await onto(order); await toggle(order).click(); return read(order); };
    /** What is written is the answer of the program, down to the last unit, and a word where there is no amount. */
    const same = (shown, amounts, words) => {
      for (const name of PARTS) if (amounts[name] == null) assert.match(shown.parts[name], words, name); else assert.deepEqual(shown.parts[name], [six(amounts[name]), String(BigInt(amounts[name]))], name);
    };
    const both = shown => assert.ok(/这一单的钱在哪里/.test(shown.text) && /Where the money of this order is/.test(shown.text) && /再核对一次（只读） Check again \(read only\)/.test(shown.text), "both languages");

    // -- one order of every kind and end
    await page.goto(urls.hall);
    await page.locator(".offer").first().waitFor({timeout: 45000});
    const buyer = (await page.evaluate(() => api("state"))).address, funds = async () => [await rpc("eth_getTransactionCount", buyer, "pending"), (await page.evaluate(() => api("state"))).balance], before = await funds();
    const orders = await page.evaluate(async () => { const all = []; for (let n = 1, pages = 1; n <= pages; n++) { const b = await api("bill?size=100&page=" + n); pages = b.page.pages; all.push(...b.orders); } return all; });
    assert.equal(orders.length, urls.history.orders);
    const has = (name, fits) => { const found = orders.find(fits); assert.ok(found, "this history has one: " + name); return [name, found]; }, over = chain => o => o.state === "settled" && o.chain === chain && o.kept === "0";
    const wanted = [has("settled in the market", o => over("Settled")(o) && o.way === "market" && o.kind === "fixed"), has("rejected, half back", o => over("Rejected")(o) && o.way === "market" && o.kind === "fixed" && o.back !== "0"),
      has("all back", o => over("Refunded")(o) && o.back === o.locked), has("all back, by use", o => over("Refunded")(o) && o.kind !== "fixed"), has("by use, the rest back", o => over("Settled")(o) && o.kind === "staged" && o.way === "market" && o.back !== "0"),
      has("by use, disputed", o => over("Rejected")(o) && o.kind !== "fixed" && o.way === "market"), has("direct", o => over("Settled")(o) && o.way === "direct" && o.kind === "fixed"), has("direct, by use", o => over("Settled")(o) && o.way === "direct" && o.kind === "metered"),
      has("kept by the contract", o => o.kept !== "0" && o.kept != null), has("record missing", o => o.state === "settled" && o.record === "missing"), has("record damaged", o => o.state === "settled" && o.record === "unreadable"),
      has("open", o => o.chain === "Funded"), has("delivered", o => o.chain === "Delivered"), has("not paid", o => o.state === "unpaid"), has("perhaps paid", o => o.why === "maybe_paid"), has("not on the chain", o => o.why === "not_on_the_chain"), has("unreadable", o => o.why === "unreadable")];
    await list();
    const seen = new Map();
    let fees = 0;
    for (const [name, o] of wanted) {
      const shown = await unfold(o.order), answer = await page.evaluate(order => api("orders/" + order + "/money"), o.order), a = answer.amounts;
      seen.set(name, {order: o.order, shown, answer});
      assert.equal(shown.verdict, answer.verdict, name);
      both(shown);
      if (o.state === "unknown") {
        assert.match(shown.pill, /待核实 · To be verified/);
        same(shown, {}, /^待核实 to be verified$/);
        assert.match(shown.text, /不要重新下单，也不要再付款[\s\S]*do not pay again/);
        if (o.at_most) assert.ok(shown.text.includes("（" + o.at_most + " 最小单位 units）"));
        assert.equal(shown.numbers, undefined, "no equation of what nobody knows");
      } else if (o.state === "unpaid") {
        assert.match(shown.pill, /没有付款 · Not paid/);
        same(shown, Object.fromEntries(PARTS.map(p => [p, "0"])));
        assert.equal((await rpc("eth_getLogs", {fromBlock: "0x0", toBlock: "latest", topics: [null, o.order]})).length, 0);
      } else {
        // The sums of this test, from the transfers of the coin alone.
        const m = await moved(o.order, buyer.toLowerCase()), seller = m.others.get(o.seller.toLowerCase()) || 0n, rest = [...m.others].filter(([to]) => to !== o.seller.toLowerCase());
        assert.ok(rest.length <= 1);
        const fee = rest.length ? rest[0][1] : 0n, left = m.in - m.buyer - seller - fee;
        same(shown, a, /^未结 open$/);
        assert.equal(BigInt(a.locked), m.in, name + ": locked");
        assert.equal(BigInt(a.in_escrow), left, name + ": still in escrow");
        if (o.state === "open") { assert.match(shown.pill, /未结 · Open/); assert.deepEqual([m.buyer, seller, fee, left], [0n, 0n, 0n, m.in]); assert.deepEqual([a.back, a.seller_net, a.fee], [null, null, null]); continue; }
        assert.match(shown.pill, /已核对 · Checked/);
        assert.deepEqual([a.back, a.seller_net, a.fee].map(BigInt), [m.buyer, seller, fee], name);
        assert.equal(shown.units.replace(/\s+/g, " ").trim(), a.locked + " − " + a.back + " − " + a.seller_net + " − " + a.fee + " = " + a.in_escrow);
        assert.equal(shown.numbers.replace(/\s+/g, " ").trim(), six(a.locked) + " − " + six(a.back) + " − " + six(a.seller_net) + " − " + six(a.fee) + " = " + six(a.in_escrow));
        const sold = m.in - m.buyer - (name === "kept by the contract" ? BigInt(o.kept) : 0n);
        assert.equal(fee, o.way === "market" ? sold / 100n : 0n, name + ": 1% of what was sold, rounded down");
        if (fee) fees++;
        if (o.way === "direct") assert.match(shown.text, /直连不收/);
        assert.match(shown.text, /核对 7 项，全部通过/);
        assert.ok(Number(/截至区块 (\d+)/.exec(shown.text)[1]) <= answer.block && answer.block <= Number(await rpc("eth_blockNumber")));
      }
      if (["kept by the contract", "perhaps paid", "open", "not paid"].includes(name)) await fine(name, "bill", o.order);
    }
    assert.ok(fees >= 5, "some of them have a fee");
    assert.match(seen.get("kept by the contract").shown.text, /没能转出，由合约留着/);
    assert.match(seen.get("record missing").shown.text, /本机没有这一单的记录/);
    const none = await page.evaluate(async () => { try { await api("orders/0x" + "ab".repeat(32) + "/money"); return null; } catch (error) { return error.code; } });
    assert.equal(none, "no_record");

    // -- what it rests on: each step and each event, by the keyboard, and the whole number of a transaction
    const example = seen.get("by use, disputed").order;
    await onto(example);
    for (const part of ["checks", "events"]) { await box(example).locator(".money-" + part + " summary").focus(); await page.keyboard.press("Enter"); }
    assert.equal(await box(example).locator(".money-checks li").count(), 7);
    const events = seen.get("by use, disputed").answer.events;
    assert.deepEqual(await box(example).locator(".money-events li").evaluateAll(all => all.map(li => li.dataset.event)), events.map(e => e.event));
    await box(example).getByRole("button", {name: "复制完整交易号"}).last().click();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), events.at(-1).tx);
    await page.locator("#toast").waitFor({state: "hidden", timeout: 15000});
    await fine("everything unfolded", "bill", example);
    if (folder) {
      const row = page.locator('tr[data-order="' + example + '"]');
      await box(example).locator(".money-events summary").click();
      await page.evaluate(() => { document.activeElement.blur(); document.querySelector(".strip").style.position = "static"; const walk = document.createTreeWalker(document.querySelector("#b-list"), NodeFilter.SHOW_TEXT);
        for (window.covered = []; walk.nextNode();) { const node = walk.currentNode; covered.push([node, node.data]); node.data = node.data.replace(/0x[0-9a-fA-F]{2,}(…[0-9a-fA-F]+)?/g, "0x…"); } });
      await page.mouse.move(0, 0);
      const [top, end] = [await row.boundingBox(), await box(example).boundingBox()], y = await page.evaluate(() => scrollY), side = look === "wide" ? 0 : 4;
      await page.screenshot({path: path.join(folder, "statement-" + look + ".png"), fullPage: true, clip: {x: side, y: top.y + y - 6, width: width - 2 * side, height: end.y + end.height - top.y + 24}});
      await page.evaluate(() => { for (const [node, data] of covered) node.data = data; document.querySelector(".strip").style.position = ""; });
    }

    // -- in the cards of both lists. They are drawn anew every few seconds: the same box stays, and nothing more is asked
    for (const [name, place, part] of [["我的订单", "orders", "#orders"], ["流式按量", "streams", "#s-list"]]) {
      await tab(name).click();
      const first = page.locator(part + " article:not(.shut) .money-toggle").first();
      await first.waitFor({timeout: 45000});
      const order = (await first.getAttribute("aria-controls")).slice(("money-" + place + "-").length);
      assert.equal(await first.getAttribute("aria-expanded"), "false");
      await first.focus(); await page.keyboard.press("Enter");
      const shown = await read(order, place), known = orders.find(o => o.order === order);
      same(shown, await page.evaluate(order => api("orders/" + order + "/money").then(a => a.amounts), order), /^(未结 open|待核实 to be verified)$/);
      assert.ok(known);
      await box(order, place).evaluate(b => { b.mark = "same"; });
      const n = money();
      for (let i = 0; i < 3; i++) { await page.evaluate(place => place === "orders" ? loadOrders(true) : loadStreamList(), place); assert.equal(await toggle(order, place).evaluate(t => t === document.activeElement), true, "the keyboard stays"); }
      await page.waitForTimeout(7000);
      assert.deepEqual([money(), await box(order, place).evaluate(b => b.mark)], [n, "same"], "drawn anew, not asked anew");
      await fine("in a card of " + place, place, order);
      seen.set(place, {order, shown});
    }

    // -- the link is cut while statements are open: the button finds it out, all of them are marked, and nothing is asked by itself
    const {order: streamed, shown: sure} = seen.get("streams"), again = (order, place) => box(order, place).getByRole("button", {name: "Check again (read only)"});
    await line("cut");
    await again(streamed, "streams").click();
    await page.locator('#link-box[data-state="lost"]').waitFor({timeout: 45000});
    let now = await read(streamed, "streams");
    assert.match(now.pill, /待核实/);
    assert.deepEqual(now.parts, sure.parts, "what was read before stays, marked");
    assert.match(now.text, /连接断开过，还没有重新核对测试链[\s\S]*Press “Connect and check”[\s\S]*不要重新下单，也不要再付款/);
    for (const verdict of await page.locator(".money-box").evaluateAll(all => all.map(b => b.dataset.verdict))) assert.ok(["unknown", "unverified"].includes(verdict), "none is checked or paid or open now: " + verdict);
    await fine("the link is lost", "streams", streamed);
    await page.waitForTimeout(1500);
    asked = [];
    await page.waitForTimeout(6000);
    await line("mend");
    await page.waitForTimeout(3000);
    assert.deepEqual(asked, [], "nothing by itself, also when the chain is back");
    await again(streamed, "streams").click();  // the chain answers, but nobody has checked yet that it is the same one
    now = await read(streamed, "streams");
    assert.match(now.pill, /待核实/);
    await page.locator("#link-check").click();
    await page.locator('#link-box[data-state="opened"]').waitFor({timeout: 60000});
    await page.waitForFunction(id => document.getElementById(id).dataset.verdict === "agrees" || document.getElementById(id).dataset.verdict === "open", "money-streams-" + streamed, {timeout: 45000});
    now = await read(streamed, "streams");
    assert.deepEqual([now.verdict, now.parts], [sure.verdict, sure.parts], "read anew after the check, the same to the last unit");
    assert.doesNotMatch(now.text, /待核实/);
    await list(); await onto(example);
    now = await read(example);
    assert.deepEqual([now.verdict, now.parts], ["agrees", seen.get("by use, disputed").shown.parts]);
    assert.deepEqual(await funds(), before, "no transaction and no coins");

    // -- started without the chain: the kept bill, every figure as before and every one to be verified
    await line("cut");
    urls.hall = (await line("restart", {kill: true})).hall;
    await page.goto(urls.hall);
    await page.locator('#link-box[data-state="offline"]').waitFor({timeout: 45000});
    await list();
    for (const name of ["by use, disputed", "all back", "open", "not paid", "perhaps paid", "record missing"]) {
      const {order, answer} = seen.get(name), shown = await unfold(order), a = answer.amounts;
      assert.match(shown.pill, /待核实/, name);
      both(shown);
      assert.match(shown.text, /[Oo]ffline[\s\S]*不要重新下单，也不要再付款/);
      assert.match(shown.parts.authorised + shown.parts.allowance_left, /^待核实 to be verified待核实 to be verified$/);
      if (name === "open") same(shown, a, /^当时未结 open then$/);
      else if (answer.verdict !== "agrees") { same(shown, {}, /^待核实 to be verified$/); assert.equal(shown.numbers, undefined); }
      else { same(shown, {...a, in_escrow: null}, /^待核实 to be verified$/); assert.match(shown.units, /= 待核实/); }
      if (["by use, disputed", "not paid"].includes(name)) await fine("offline " + name.replace(",", ""), "bill", order);
    }
    assert.equal(await rpc("eth_getTransactionCount", buyer, "pending"), before[0]);

    // -- connected again by the button: the page is loaded anew, and the same order is checked again
    await line("mend");
    await page.locator("#link-check").click();
    await page.locator('#link-box[data-state="opened"]').waitFor({timeout: 60000});
    await list();
    for (const name of ["by use, disputed", "open", "not paid"]) {
      now = await unfold(seen.get(name).order);
      assert.deepEqual([now.verdict, now.parts], [seen.get(name).answer.verdict, seen.get(name).shown.parts], name);
    }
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
