// The simulated wallet when a payment is not answered, and when two programs share one: the hall and its wallet are killed while the payment
// waits for its block, and started again. After each case the chain and the seller say what happened, not the page. Against a running
// demonstration. What the original buttons do is in retry_browser.cjs, and the wallet's own window in wallet_browser.cjs.
// Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --line --wallet [--second same [--apart] | --second copy] --json urls.json
//   node tests/shared_browser.cjs urls.json [folder for pictures]
// With --second there are two halls for one wallet, and other cases: with --apart they cannot agree about it, else they do. With a folder
// of its own (copy) the payment of the other one is unknown to the first hall, which then asks for a look at the books first.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {DatabaseSync} = require("node:sqlite");
const {chromium} = require("playwright");
const {contrast, connect, piece} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3], only = process.env.ONLY;  // a part of the name of one case
const pause = ms => new Promise(go => setTimeout(go, ms));
const pages = [];

async function main() {
  const {hex, keccak, utf8} = await import("../interop/client.mjs"), buyerFolder = path.resolve(urls.home, "..", ".."), root = path.dirname(buyerFolder);
  const places = JSON.parse(fs.readFileSync(path.join(buyerFolder, "deployment.json"), "utf8"));
  const post = async (url, said) => (await fetch(url, {method: "POST", headers: {"content-type": "application/json"}, body: JSON.stringify(said)})).json();
  const rpc = async (method, ...params) => { const said = await post(urls.chain, {jsonrpc: "2.0", id: 1, method, params}); assert.ok(!said.error, method + JSON.stringify(said.error)); return said.result; };
  const line = (word, more = {}, of = urls) => post(of.line, {do: word, ...more}).then(said => { assert.ok(!said.error, said.error); return said; });
  const blocks = async on => { await rpc("evm_setAutomine", on); await rpc("evm_setIntervalMining", on ? 1 : 0); if (on) await rpc("evm_mine"); };
  const until = async (what, look, seconds = 30) => { for (const end = Date.now() + 1000 * seconds; Date.now() < end; await pause(100)) { const now = await look(); if (now) return now; } throw new Error("waited in vain: " + what); };

  const browser = await chromium.launch(), errors = [];
  async function open(width, url = urls.hall) {
    const page = await (await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN"})).newPage();
    page.on("pageerror", e => errors.push("error " + e.message));
    page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) errors.push("outside " + r.url()); });
    pages.push(page);
    page.asked = [];  // whatever has an effect
    page.on("request", r => { if (r.method() === "POST" && !/\/(pick|exposure)$/.test(r.url())) page.asked.push(new URL(r.url()).pathname); });
    await page.goto(url);
    await page.locator(".offer").first().waitFor({timeout: 30000});
    return page;
  }

  // -- what the chain and the seller say -------------------------------------------------------------------------
  const first = await open(1280), buyer = await first.evaluate(() => api("state").then(s => s.address)), who = buyer.slice(2).toLowerCase().padStart(64, "0");
  await first.context().close();
  const contracts = [places.staged_market, places.metered_market, places.market, places.node_market, places.escrow, places.staged, places.metered].filter(Boolean);
  const FUNDED = hex(keccak(utf8("Funded(bytes32,address,address,uint256,uint64)"))), at = path.join(root, "alice", ".peercompute", "provider"), STORE = fs.readdirSync(at).find(n => n.endsWith(".sqlite"));
  const runs = () => {  // answers that this seller wrote, with a fixed price and by use
    const db = new DatabaseSync(path.join(at, STORE), {readOnly: true});
    db.exec("PRAGMA busy_timeout=5000");
    try { return ["orders", "staged"].reduce((all, table) => all + Number(db.prepare("SELECT COUNT(*) n FROM " + table + " WHERE request_digest IS NOT NULL").get().n), 0); } finally { db.close(); }
  };
  const ask = (to, data) => rpc("eth_call", {to, data}, "latest").then(BigInt), count = block => rpc("eth_getTransactionCount", buyer, block).then(Number);
  async function books(contract) {
    const paid = await rpc("eth_getLogs", {fromBlock: "0x0", address: contracts, topics: [FUNDED, null, "0x" + who]});
    return {sent: await count("pending"), paid: paid.map(p => p.topics[1]), runs: runs(), balance: await ask(places.token, "0x70a08231" + who),
      allowed: await ask(places.token, "0xdd62ed3e" + who + contract.slice(2).toLowerCase().padStart(64, "0"))};
  }
  // The difference since `before`: transactions, payments, answers that were written, and what may still be taken now.
  async function since(before, contract, sent, paid, answers, allowed, what) {
    const now = await books(contract);
    assert.deepEqual([now.sent - before.sent, now.paid.length - before.paid.length, now.runs - before.runs, String(now.allowed)], [sent, paid, answers, allowed], what + ": transactions, payments, answers, allowance");
    if (!paid) assert.equal(now.balance, before.balance, what);
    return now;
  }

  // -- what a person does -----------------------------------------------------------------------------------------
  const tab = (page, name) => page.getByRole("tab", {name}).click(), wallet = page => page.locator("#wallet"), told = page => page.locator("#toast");
  const agree = async page => { const box = page.locator("dialog:not(#wallet)"); await box.waitFor(); for (const tick of await box.getByRole("checkbox").all()) await tick.check(); await box.locator("button.do,button.danger").first().click(); };
  const sign = async page => { await wallet(page).getByText("模拟钱包：确认付款").waitFor({timeout: 30000}); await page.locator("#w-yes").click(); await wallet(page).waitFor({state: "detached"}); };
  const fine = async (page, what) => {
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), what + " is too wide");
    assert.deepEqual((await contrast(page)).found, [], what);
  };
  const picture = async (page, part, name) => {  // without order numbers and addresses, which are back on the page afterwards
    if (!folder) return;
    await told(page).waitFor({state: "hidden", timeout: 15000});
    await part.evaluate(root => {
      const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      for (window.covered = []; walk.nextNode();) { const node = walk.currentNode; covered.push([node, node.data]); node.data = node.data.replace(/0x[0-9a-fA-F]{2,}(…[0-9a-fA-F]+)?/g, "0x…"); }
    });
    await piece(part, path.join(folder, "shared-" + name + ".png"));
    await page.evaluate(() => { for (const [node, data] of covered) node.data = data; });
  };
  const KINDS = {
    fixed: {contract: places.market, cap: 250000n, list: "orders", tab: "我的订单", card: "#order-", read: "取回结果（不再付款）", async press(page, question) {
      await tab(page, "找算力");
      await page.locator('.offer[data-price="0.25"]').first().getByRole("button", {name: "获取报价"}).click();
      await page.getByRole("button", {name: "预留名额"}).click();
      await page.locator("#prompt").fill(question);
      await page.getByRole("button", {name: "核对并锁款"}).click();
      await agree(page);
    }, async refused(page) {
      await tab(page, "找算力");
      await page.locator('.offer[data-price="0.18"]').first().getByRole("button", {name: "获取报价"}).click();
      await page.locator(".original").getByText("付款结果还不确定").waitFor();
    }},
    use: {contract: places.staged_market, list: "streams", tab: "流式按量", card: "#stream-", read: "接着读取（不再付款）", async press(page, question) {
      await tab(page, "找算力");
      await page.locator('.offer[data-price="0.25"]').first().getByRole("button", {name: "流式提问（按量）"}).click();
      await page.locator("#s-text").fill(question);
      await page.locator("#s-most").fill("40");
      await page.getByRole("button", {name: "核对并开始"}).click();
      await agree(page);
    }, async refused(page) {  // the same button, with another question in the form
      await tab(page, "找算力");
      await page.locator('.offer[data-price="0.25"]').first().getByRole("button", {name: "流式提问（按量）"}).click();
      await page.locator("#s-text").fill("另一个示例问题");
      await page.locator("#s-most").fill("40");
      await page.getByRole("button", {name: "核对并开始"}).click();
      await told(page).getByText(/仍待核实|付款结果还不确定/).waitFor();
      assert.equal(await page.locator("dialog").count(), 0);
    }}};

  // The payment waits for its block. Meanwhile the hall and the wallet are killed and started again, and the wallet asks nothing a second time.
  async function waits(kind, width, question) {
    const k = KINDS[kind], page = await open(width), before = await books(k.contract), mined = await count("latest"), size = width > 1000 ? "wide" : "narrow";
    const all = where => where.evaluate(list => api(list).then(s => s.orders), k.list), quiet = async () => assert.equal((await page.evaluate(() => api("wallet"))).wallet.pending, null, "the wallet asks again");
    let order;
    await blocks(false);
    try {
      await k.press(page, question);
      await sign(page);
      await until("the allowance", async () => await count("pending") === mined + 1);
      await rpc("evm_mine");
      await until("the payment", async () => await count("pending") === mined + 2);
      const [waiting] = (await rpc("eth_getBlockByNumber", "pending", true)).transactions.filter(t => t.from.toLowerCase() === buyer.toLowerCase());
      assert.equal(waiting.to.toLowerCase(), k.contract.toLowerCase());
      if (width > 1000) order = await until("unknown", async () => { const [now] = await all(page); return now && now.payment.state === "unknown" && now.payment.next === "look" && now; }, 60);  // after half a minute
      await page.goto("about:blank");
      urls.hall = (await line("restart", {kill: true})).hall;
      await page.goto(urls.hall);
      await tab(page, k.tab);
      order = await until("unknown after the start", async () => { const [now] = await all(page); return now && now.payment.state === "unknown" && (!order || now.order === order.order) && now; });
      assert.deepEqual([order.payment.about, order.payment.charged, order.payment.next], ["payment", null, "look"]);
      const article = page.locator(k.card + order.order), card = article.locator(".payment");
      assert.match(await card.innerText(), /付款未知[\s\S]*Payment unknown[\s\S]*付款交易已经发出，没有收到回应[\s\S]*查询原单，不要重新下单/);
      assert.match(await article.innerText(), /待核实/);
      assert.doesNotMatch(await article.innerText(), /失败|没有付款|未入账|[Nn]othing was paid/, "not known, and yet told as a no");
      const asked = page.asked.length;
      await article.getByRole("button", {name: "查询原单 Look up this order"}).click();
      await pause(1500);
      assert.equal(page.asked.length, asked, "looking it up sent something");
      await quiet();
      await fine(page, "waiting");
      await picture(page, article, "waiting-" + size);
      await since(before, k.contract, 2, 0, 0, String(order.payment.asked), "waiting");
      // Another question gets no order, no place and no window of the wallet.
      await k.refused(page);
      await since(before, k.contract, 2, 0, 0, String(order.payment.asked), "another question");
      await quiet();
      await rpc("evm_setNextBlockTimestamp", Number((await rpc("eth_getBlockByNumber", "latest", false)).timestamp) + 5);  // before the quote has run out, however long this took
    } finally { await blocks(true); }
    await page.reload();
    await tab(page, k.tab);
    const article = page.locator(k.card + order.order);
    await article.locator(".payment[data-state=confirmed]").waitFor({timeout: 30000});
    await article.getByRole("button", {name: k.read}).click();
    await article.getByText("已交付，待你决定").first().waitFor({timeout: 30000});
    await quiet();
    const now = await since(before, k.contract, 2, 1, 1, "0", "the block came");
    assert.equal(now.paid.at(-1), order.order, "the same order");
    assert.equal(before.balance - now.balance, BigInt(order.payment.asked));
    await fine(page, "found again");
    await picture(page, article, "found-" + size);
    await page.context().close();
  }

  // The payment is in a block, but its answer is lost and the chain stays silent. The hall and the wallet are killed and started again, which
  // needs the chain for a moment, and then nothing gets through once more. So it is the button that finds the payment after the line is mended.
  async function lost(kind, width, question) {
    const k = KINDS[kind], page = await open(width), before = await books(k.contract), size = width > 1000 ? "wide" : "narrow";
    const all = () => page.evaluate(list => api(list).then(s => s.orders), k.list), quiet = async () => assert.equal((await page.evaluate(() => api("wallet"))).wallet.pending, null, "the wallet asks again");
    const paid = async (answers, what) => {
      const now = await since(before, k.contract, 2, 1, answers, "0", what);
      return now.paid.at(-1);
    };
    // What the page says about this order while nobody can know, and that the button sends nothing.
    const unknown = async (order, what) => {
      const article = page.locator(k.card + order), card = article.locator(".payment[data-state=unknown]");
      await card.getByText("Look up this order. Do not order again").waitFor({timeout: 60000});
      const words = await card.innerText();
      assert.match(words, /付款未知[\s\S]*Payment unknown[\s\S]*查询原单，不要重新下单/, what);
      assert.ok(words.includes(order.slice(0, 6)) && words.includes(order.slice(-4)), what + ": the order number");
      assert.match(words, /实扣\s+Really taken\s+未知\s+unknown/, what);
      assert.match(await article.innerText(), /待核实/, what);
      assert.doesNotMatch(await article.innerText(), /失败|没有付款|未入账|[Nn]othing was paid/, what + ": not known, and yet told as a no");
      const asked = page.asked.length;
      await article.getByRole("button", {name: "查询原单 Look up this order"}).click();
      await pause(1500);
      assert.equal(page.asked.length, asked, what + ": looking it up sent something");
      await quiet();
      await fine(page, what);
      return article;
    };
    let order;
    await line("lose", {nth: 2, cut: true});
    try {
      await k.press(page, question);
      await sign(page);
      await until("the payment is in a block", async () => (await books(k.contract)).paid.length === before.paid.length + 1);
      order = await paid(0, "the answer is lost");
      await tab(page, k.tab);
      await unknown(order, "before the program ends");
      await page.goto("about:blank");  // so that this page cannot find out in between
      await line("mend");
      urls.hall = (await line("restart", {kill: true})).hall;
      await line("cut");
      await page.goto(urls.hall);
      await tab(page, k.tab);
      await picture(page, await unknown(order, "after the start"), "lost-" + size);
      assert.equal(await paid(0, "started again"), order);
    } finally { await line("mend"); }
    const article = page.locator(k.card + order);
    assert.equal(await article.locator(".payment").getAttribute("data-state"), "unknown", "still not known before somebody looks");
    await article.getByRole("button", {name: "查询原单 Look up this order"}).click();
    await article.locator(".payment[data-state=confirmed]").waitFor({timeout: 30000});
    await quiet();
    assert.equal(await paid(0, "found"), order);
    await until("nothing on the page still doubts it", async () => await page.locator(".doubt").count() + await page.locator("main section:not([hidden]) .failed").count() === 0);
    await connect(page);  // looking needed no check. Whatever has an effect does, and so do the sellers' offers
    if (kind === "use") await page.locator("#s-text").waitFor();
    await picture(page, page.locator("body"), "page-" + size);
    await article.getByRole("button", {name: k.read}).click();
    await article.getByText("已交付，待你决定").first().waitFor({timeout: 30000});
    await quiet();
    assert.equal(await paid(1, "read"), order, "the same order");
    const [now] = (await all()).filter(o => o.order === order);
    assert.equal(before.balance - (await books(k.contract)).balance, BigInt(now.payment.asked));
    await fine(page, "found after a lost answer");
    await page.context().close();
  }

  // Two halls with one wallet that cannot agree. The first one has signed when the second one gets into the chain with the same number.
  // With one folder only one of the two may order by use (requests.lock), here always the second hall.
  async function clash(kind, width) {
    const k = KINDS[kind], other = KINDS[kind === "use" ? "fixed" : "use"], before = await books(k.contract), size = width > 1000 ? "wide" : "narrow";
    const [mine, theirs] = kind === "use" ? [urls.second, urls] : [urls, urls.second], one = await open(width, mine.hall), two = await open(width, theirs.hall);
    await line("hold", {}, mine);
    await k.press(one, "示例问题：第一个程序 " + size);
    await sign(one);
    await until("the first one is held", async () => (await (await fetch(mine.line)).json()).held === 1);
    await other.press(two, "示例问题：第二个程序 " + size);
    await sign(two);
    await until("the second one is paid", async () => (await books(k.contract)).paid.length === before.paid.length + 1);
    await line("release", {}, mine);
    const all = (page, of) => page.evaluate(list => api(list).then(s => s.orders), of.list);
    let article;
    if (kind === "fixed") {
      const order = await until("a certain no", async () => { const [now] = await all(one, k); return now && now.payment.state !== "unknown" && now.payment.next !== "wait" && now; });
      await one.reload();
      await tab(one, k.tab);
      article = one.locator(k.card + order.order);
    } else article = one.locator("#s-live");  // where the answer would be; an order by use that was refused is not kept in the list
    const card = article.locator(".payment");
    await card.getByText("已拒绝").waitFor({timeout: 30000});
    const words = await card.innerText(), told = await article.innerText();
    assert.match(words, /另一个程序同时用了这个模拟钱包/, words);
    assert.match(words, /不是价格问题。[\s\S]*没有付款[\s\S]*Another program used this simulated wallet[\s\S]*The price was not the reason\.[\s\S]*[Nn]othing was paid/);
    assert.match(words, /由你重新下单。页面不会自动重付\s+Let the other program finish, then order again yourself/);
    assert.match(words, /订单号\s+Order\s+0x/);
    assert.match(words, /实扣\s+Really taken\s+0 模拟 USDC/);
    assert.doesNotMatch(told, /通过价格核对|失败|换个卖家/);
    assert.equal(told.split("另一个程序同时").length, 2, "said once");
    await fine(one, "refused");
    await picture(one, article, "refused-" + size);
    const bought = (await books(k.contract)).paid.at(-1), paid = (await all(two, other)).find(o => o.order === bought);
    assert.equal(paid.payment.state, "confirmed", "the other one is not touched by it");
    await until("the answer for the second one", async () => (await books(k.contract)).runs === before.runs + 1);
    await since(before, k.contract, 2, 1, 1, "0", "one paid, one refused");

    // Nothing happens by itself. A new order by hand is a new one, and goes through.
    await pause(3000);
    await since(before, k.contract, 2, 1, 1, "0", "nothing by itself");
    await one.reload();
    await k.press(one, "示例问题：第一个程序 " + size);
    await sign(one);
    await until("the answer for the first one", async () => (await books(k.contract)).runs === before.runs + 2, 60);
    const now = await since(before, k.contract, 4, 2, 2, "0", "ordered again by hand");
    assert.equal(new Set(now.paid).size, now.paid.length, "an order was paid twice");
    for (const page of [one, two]) await page.context().close();
  }
  // Two halls over one folder: only one of them may order by use until it is closed, and the other one says so and sends nothing.
  async function taken() {
    const before = await books(KINDS.use.contract), page = await open(390);
    await KINDS.use.press(page, "示例问题：第三个");
    const box = page.locator("#s-live .original");
    await box.getByText("这个文件夹里已有另一个程序在处理按量订单").waitFor({timeout: 30000});
    assert.match(await box.innerText(), /没有付款。请在那个程序里按量下单，或先关闭它[\s\S]*Another program already works on the orders by use of this folder[\s\S]*Nothing was done here/);
    assert.equal(await wallet(page).count(), 0);
    await fine(page, "folder taken");
    await since(before, KINDS.use.contract, 0, 0, 0, "0", "folder taken");
    await page.context().close();
  }
  // The other hall has a folder of its own, with a copy of the test key. What it paid is not recorded here, and this one stops before it pays.
  async function apart(width) {
    const k = KINDS.fixed, before = await books(k.contract), one = await open(width), two = await open(width, urls.second.hall);
    await KINDS.use.press(two, "示例问题：在另一个文件夹里");
    await sign(two);
    await until("the second one is paid", async () => (await books(k.contract)).runs === before.runs + 1, 60);
    await since(before, k.contract, 2, 1, 1, "0", "paid from the other folder");
    await tab(one, "找算力");
    const box = one.locator(".original"), offer = one.locator('.offer[data-price="0.25"]').first();
    await offer.getByRole("button", {name: "获取报价"}).click();
    await box.getByText("这个文件夹里没有记录").waitFor({timeout: 30000});
    assert.match(await box.innerText(), /先不下新单，这次没有付款。请运行 buyer reconcile[\s\S]*not recorded in this folder[\s\S]*nothing was paid now\. Run buyer reconcile to see which\. Then close .* reconcile --accept/);
    await pause(10000);  // longer than a short message stays
    assert.equal(await box.isVisible(), true);
    assert.equal(await one.getByRole("button", {name: "预留名额"}).count() + await wallet(one).count(), 0);
    await fine(one, "older records");
    await picture(one, box, "folder-" + (width > 1000 ? "wide" : "narrow"));
    await since(before, k.contract, 2, 1, 1, "0", "nothing from this folder");
    await one.context().close();
    await two.context().close();
  }
  // Two halls that agree about their wallet: different orders at the same moment, and both are paid.
  async function together(width) {
    const [a, b] = [KINDS.fixed, KINDS.use], before = await books(a.contract), one = await open(width), two = await open(width, urls.second.hall);
    for (const [page, k] of [[one, a], [two, b]]) { await k.press(page, "示例问题：同时下单 " + k.list + width); await wallet(page).getByText("模拟钱包：确认付款").waitFor({timeout: 30000}); }
    await Promise.all([one, two].map(page => page.locator("#w-yes").click()));
    await until("both answers", async () => (await books(a.contract)).runs === before.runs + 2, 60);
    await since(before, a.contract, 4, 2, 2, "0", "both");
    for (const [page, k] of [[one, a], [two, b]]) {
      await page.reload();
      await tab(page, k.tab);
      await page.locator("#" + (k.list === "orders" ? "orders" : "s-list") + " article .payment").first().getByText("已确认").waitFor({timeout: 30000});
      await fine(page, "both");
      await page.context().close();
    }
  }

  const cases = urls.second ? urls.apart ? {
    "two programs that cannot agree, a fixed price is refused, wide": () => clash("fixed", 1280),
    "two programs that cannot agree, an order by use is refused, narrow": () => clash("use", 390)
  } : urls.second.home !== urls.home ? {"a folder of its own": () => apart(1280)} : {"two programs that agree, wide": () => together(1280), "two programs that agree, narrow": () => together(390), "one folder, and only one program by use": taken} : {
    "a fixed price waits for its block, wide": () => waits("fixed", 1280, "示例问题：什么是区块？"),
    "an order by use waits for its block, narrow": () => waits("use", 390, "示例问题：什么是哈希？"),
    "the answer about a fixed price is lost, wide": () => lost("fixed", 1280, "示例问题：什么是账本？"),
    "the answer about an order by use is lost, narrow": () => lost("use", 390, "示例问题：什么是签名？")
  };
  for (const [name, work] of Object.entries(cases)) if (!only || name.includes(only)) {
    const started = Date.now();
    await work();
    console.log("ok " + ((Date.now() - started) / 1000).toFixed(1) + " s  " + name);
  }
  assert.deepEqual(errors, []);
  await browser.close();
  console.log("ok");
}
main().catch(async error => {
  console.error(error);
  for (const [i, page] of pages.entries()) if (!page.isClosed()) {
    console.error(i, await page.locator("#toast").textContent().catch(() => ""));
    if (folder) await page.screenshot({path: path.join(folder, "failed-" + i + ".png"), fullPage: true}).catch(() => {});
  }
  process.exit(1);
});
