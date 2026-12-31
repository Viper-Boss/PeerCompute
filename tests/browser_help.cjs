// What several tests in a browser need.
"use strict";
const assert = require("node:assert/strict");
// Shows the details of one offer, if they are not shown yet.
exports.unfold = async card => {
  const more = card.locator('[data-act="more"]');
  await more.waitFor();
  if (await more.getAttribute("aria-expanded") === "false") await more.click();
};
// One part of the page, however long: the strip that stays in sight does not lie over it meanwhile.
exports.piece = async (part, path) => {
  const stick = how => part.page().evaluate(how => { document.querySelector(".strip").style.position = how; }, how);
  await stick("static");
  await part.screenshot({path}).finally(() => stick(""));
};
// The whole page, seen from its top: what stays in sight while scrolling is drawn where one is.
exports.whole = async (page, path) => { await page.evaluate(() => scrollTo(0, 0)); await page.screenshot({path, fullPage: true}); };
// The chain is back: the page stays read only until the user has it checked (web/offline.js). Does nothing if the page never noticed that it was away.
exports.connect = async page => {
  const before = [];
  if (await page.evaluate(() => readLink().then(() => link)) === "online") return;
  const note = r => { if (r.method() === "POST") before.push(new URL(r.url()).pathname); };
  page.on("request", note);
  await page.locator("#link-check").click();
  await page.locator('#link-box[data-state="opened"]').waitFor({timeout: 60000});
  page.off("request", note);
  const sent = before.filter(p => !/\/(link\/check|pick|exposure)$/.test(p));
  if (sent.length) throw new Error("the check sent " + sent);
};
// Every text that is on a page now, against what is really behind it: at least 4.5 to 1, large text 3 to 1 (WCAG 2.2 AA).
exports.contrast = (page, where = "body") => page.evaluate(where => {
  const parse = c => { const n = c.match(/[\d.]+/g).map(Number); return n.length < 4 ? [...n, 1] : n; };
  const over = (top, under) => top.slice(0, 3).map((c, i) => c * top[3] + under[i] * (1 - top[3]));
  const light = c => { const [r, g, b] = c.map(v => (v /= 255) <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4); return .2126 * r + .7152 * g + .0722 * b; };
  const behind = node => {
    const layers = [];
    for (let n = node; n; n = n.parentElement) { const c = parse(getComputedStyle(n).backgroundColor); if (c[3]) layers.push(c); if (c[3] === 1) break; }
    return layers.reverse().reduce((under, c) => over(c, under), [255, 255, 255]);
  };
  const found = [], seen = new Set();
  const look = (node, style, text) => {
    const ground = behind(node), ink = over(parse(style.color), ground), [a, b] = [light(ink), light(ground)];
    const ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05), size = parseFloat(style.fontSize), large = size >= 24 || size >= 18.66 && Number(style.fontWeight) >= 700;
    const name = node.tagName + "." + node.className + " " + ratio.toFixed(2);
    if (ratio < (large ? 3 : 4.5) && !seen.has(name)) { seen.add(name); found.push(name + " “" + text.trim().slice(0, 20) + "”"); }
    return ratio;
  };
  let texts = 0, lowest = 99;
  const root = document.querySelector(where), walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) {
    const node = walk.currentNode.parentElement;
    if (!walk.currentNode.data.trim() || ["SCRIPT", "STYLE", "OPTION"].includes(node.tagName) || !node.checkVisibility() || node.closest(":disabled")) continue;
    texts++;
    lowest = Math.min(lowest, look(node, getComputedStyle(node), walk.currentNode.data));
  }
  for (const node of root.querySelectorAll("input:not([type=checkbox]),select,textarea")) if (node.checkVisibility() && !node.disabled) {
    look(node, getComputedStyle(node), node.value);
    if (node.placeholder) lowest = Math.min(lowest, look(node, getComputedStyle(node, "::placeholder"), node.placeholder));
  }
  return {found, texts, lowest: Number(lowest.toFixed(2))};
}, where);
/** A picture without order numbers and addresses, which are back on the page afterwards. */
exports.masked = async (page, part, path) => {
  await page.locator("#toast").waitFor({state: "hidden", timeout: 15000});
  await part.evaluate(root => {
    const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (window.covered = []; walk.nextNode();) { const node = walk.currentNode; covered.push([node, node.data]); node.data = node.data.replace(/0x[0-9a-fA-F]{2,}(…[0-9a-fA-F]+)?/g, "0x…"); }
  });
  await exports.piece(part, path);
  await page.evaluate(() => { for (const [node, data] of covered) node.data = data; });
};

// -- what a person does ------------------------------------------------------------------------------------------
/** Ticks whatever has to be ticked in the window of the page, and presses the button that does it. twice: a double click. */
exports.agree = async (page, twice) => { const box = page.locator("dialog:not(#wallet)"); await box.waitFor(); for (const tick of await box.getByRole("checkbox").all()) await tick.check(); await box.locator("button.do,button.danger").first()[twice ? "dblclick" : "click"](); };
/** Agrees to what the simulated wallet asks: a payment, or with 确认操作 the end of an order. */
exports.sign = async (page, {asks = "确认付款", twice} = {}) => { await page.locator("#wallet").getByText("模拟钱包：" + asks).waitFor({timeout: 30000}); await page.locator("#w-yes")[twice ? "dblclick" : "click"](); await page.locator("#wallet").waitFor({state: "detached"}); };

// -- requests ---------------------------------------------------------------------------------------------------------
/** For chromium.launch: no name leads anywhere, not even by way of a proxy, and nothing runs in the background. */
exports.ALONE = ["--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1", "--disable-background-networking", "--disable-component-update", "--disable-sync",
  "--disable-domain-reliability", "--no-pings", "--no-first-run", "--disable-default-apps"];
/** Notes where every page of this browser asks. known: origins, for example http://127.0.0.1:8000. All else but data: and blob: is outside. */
exports.watchRequests = (context, known) => {
  const seen = {local: 0, outside: []}, note = url => {
    const u = new URL(url), own = ["data:", "blob:"].includes(u.protocol);
    if (own || known.includes(u.origin.replace(/^ws/, "http"))) seen.local += !own;
    else if (!seen.outside.includes(u.host || u.protocol)) seen.outside.push(u.host || u.protocol);
  };
  context.on("request", r => note(r.url()));
  context.on("page", page => page.on("websocket", s => note(s.url())));
  return seen;
};

// -- the bill -----------------------------------------------------------------------------------------------------
const coins = n => { const v = BigInt(n), rest = String(v % 1000000n).padStart(6, "0").replace(/0+$/, ""); return v / 1000000n + (rest ? "." + rest : ""); };
const NAMES = {locked: "锁入", back: "退回", seller_net: "卖家净得", fee: "维护费", cost: "你付出"}, WHOLE = [...Object.keys(NAMES), "kept"];
exports.billReady = page => page.waitForFunction(() => bill && !document.querySelector("#bill").hasAttribute("aria-busy"), null, {timeout: 45000});
/** The whole bill, page by page, as the page shows it: its sums, and each order once. */
exports.readBill = async page => {
  await exports.billReady(page);
  await page.locator("#b-size").selectOption("100");
  await page.waitForFunction(() => bill.page.size === 100);
  const orders = new Map();
  let b;
  for (;;) {
    await exports.billReady(page);
    b = await page.evaluate(() => bill);
    const cells = await page.locator("table.bill tbody tr").evaluateAll(all => all.map(tr => Object.fromEntries([...tr.children].map(c => [c.dataset.k.split(" ")[0], c.innerText.replace(/\s+/g, " ").trim()]))));
    b.orders.forEach((o, i) => {
      assert.ok(!orders.has(o.order), "listed twice");
      orders.set(o.order, o);
      for (const [name, title] of Object.entries(NAMES)) assert.match(cells[i][title], o[name] == null ? /^(未知|未结|当时未结) / : new RegExp("^" + coins(o[name]).replace(".", "\\.") + " " + BigInt(o[name]) + "( |$)"), name);
    });
    if (b.page.number === b.page.pages) break;
    await page.locator('#b-pages [data-go="next"]').click();
    await page.waitForFunction(n => bill.page.number === n, b.page.number + 1);
  }
  assert.equal(orders.size, b.sums.all.orders);
  return {orders, all: b.sums.all, block: b.block};
};
/** Nothing about the earlier orders may be another way than it was, down to the last unit. */
exports.sameBill = (now, was) => {
  for (const name of WHOLE) assert.equal(BigInt(now.all.settled[name]), BigInt(was.all.settled[name]), "all settled orders, " + name);
  assert.deepEqual([now.all.orders, now.all.settled.orders, now.all.open, now.all.market, now.all.direct], [was.all.orders, was.all.settled.orders, was.all.open, was.all.market, was.all.direct]);
  for (const [order, o] of was.orders) {
    const n = now.orders.get(order);
    if (n.state !== o.state) assert.deepEqual([o.state, n.state, ...WHOLE.map(k => n[k])], ["unpaid", "unknown", ...WHOLE.map(() => null)], "may have been paid since: unknown, and no amount");
    else for (const name of WHOLE) assert.equal(n[name] == null ? null : BigInt(n[name]), o[name] == null ? null : BigInt(o[name]), order + " " + name);
  }
};
