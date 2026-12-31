"use strict";
// The banner above the page while the program is not connected to the test chain: what can still be seen, how old it is, and the one
// button that has everything checked again. Nothing here connects, orders, pays or signs by itself, and nothing is sent a second time.
const LINK_FRESH = 600;  // seconds, as FRESH in offline.py: a page that stays open notices by itself that the kept bill gets old
const LINK_CHECK = "重新连接并核对 Connect and check";
const LINK_STEPS = {chain: ["同一条测试链", "The same test chain"], contracts: ["合约与部署文件一致", "The right contracts"], wallet: ["同一个测试钱包", "The same test wallet"], orders: ["订单和付款对得上", "Orders and payments agree"]};
const LINK_ENDS = [["通过", "passed", "✓"], ["没有通过", "did not pass", "✕"], ["没有核对到", "not reached", "–"]];
const LINK_OLD = {fresh: ["10 分钟内", "Recent", "green"], stale: ["已过期", "Out of date", "amber"], unclear: ["时间不清楚", "Age unclear", "amber"]};
const LINK_WORDS = {
  kept: ["下面是最后一次读到的账单，之后的变化这里看不到。未知就是未知，不是 0。", "Below is the last bill that was read here. Later changes are not in it. Unknown means unknown, not 0."],
  lost: ["页面上的内容可能已经变了。读不到的写“未知”，不是 0。", "What the page shows may have changed. What cannot be read is called unknown, not 0."],
  closed: ["现在不能下单、付款、签名或改动订单，也不会自动重连或重试。", "No order, payment, signature or change now. Nothing connects or tries again by itself."],
  nothing: ["没有重复付款，没有签名，也没有自动重试。断开前没做完的操作已经停止，需要时请重新操作。", "Nothing was paid again, signed or tried again. What was not finished before that has stopped. Do it again yourself if you still want it."],
  unknown: ["付款未知的订单要按订单号逐单核对。弄清之前，不要重新下单。", "Look up the unknown ones by their order numbers. Do not order again before that is clear."]};
// What the program said last, when that was, and what the page shows of a check that just passed.
let linkSaid = null, linkSaidAt = 0, linkOpened = false, linkBusy = false;
const linkKept = () => link === "offline";  // the bill on the page is the kept one

const linkAge = s => s < 90 ? [Math.round(s) + " 秒前", Math.round(s) + " s ago"] : s < 5400 ? [Math.round(s / 60) + " 分钟前", Math.round(s / 60) + " min ago"]
  : s < 172800 ? [(s / 3600).toFixed(1) + " 小时前", (s / 3600).toFixed(1) + " h ago"] : [Math.floor(s / 86400) + " 天前", Math.floor(s / 86400) + " days ago"];
function linkCache() {  // as the program said it, and older by the time that the page has been open since
  const c = linkSaid && linkSaid.cache;
  if (!c || c.old === "unclear") return c;
  const age_s = c.age_s + Math.max(0, (Date.now() - linkSaidAt) / 1000);
  return {...c, age_s, old: age_s > LINK_FRESH ? "stale" : c.old};
}
const linkKeptAt = c => c.old === "unclear" ? [moment(c.saved_at) + "，晚于本机时钟", "later than the clock of this computer"] : [moment(c.saved_at) + "，" + linkAge(c.age_s)[0], linkAge(c.age_s)[1]];

/** The parts are made once and stay, so that the keyboard stays where it is and what changes is read aloud. */
function linkFrame() {
  if ($("link-box")) return;
  const box = el("section", "", null, $("link"));
  box.id = "link-box"; box.setAttribute("aria-label", "与测试链的连接 Connection to the test chain");
  const said = el("div", "", null, box), title = el("h2", "", null, said), more = el("div", "", null, box);
  said.id = "link-said"; said.setAttribute("role", "status");
  title.id = "link-title"; title.tabIndex = -1;
  el("div", "", null, said).id = "link-words";
  more.id = "link-more"; more.hidden = true;
  const row = el("div", "row", null, more), one = (text, cls, id, act) => { button(row, text, cls, act).id = id; };
  one(LINK_CHECK, "do", "link-check", checkLink);
  one("看我的订单 See my orders", "do", "link-orders", () => show("orders"));
  one("", "plain", "link-unknown", async () => { await show("bill"); await loadBill({state: "unknown", way: "all", by: "all", page: "1"}); });
  one("知道了 Close", "plain", "link-close", () => { linkOpened = false; showLink(); $("main").focus({preventScroll: true}); });
  el("dl", "", null, more).id = "link-facts";
  el("ol", "", null, more).id = "link-steps";
  el("div", "", null, more).id = "link-notes";
}
function showLink() {
  linkFrame();
  if (linkMoved) linkMoved();
  const closed = linkClosed(), state = closed ? link : linkOpened ? "opened" : "", said = linkSaid || {}, cache = linkKept() ? linkCache() : null;
  const checked = said.checked, orders = checked && checked.orders, box = $("link-box"), title = $("link-title"), words = $("link-words"), facts = $("link-facts"), notes = $("link-notes"), list = $("link-steps");
  const line = (where, text, cls) => both(el("p", cls || "", null, where), text);
  box.className = state ? "panel" : "";
  box.dataset.state = state;
  for (const part of [title, words, facts, notes, list]) part.replaceChildren();
  $("link-more").hidden = !state;
  linkTabs();
  if (!state) return;

  // -- what is the matter
  both(title, state === "opened" ? ["已重新连接，核对通过", "Connected again, every check passed"] : state === "lost" ? ["连接已断开，现在只读", "Connection lost, read only"]
    : !linkSaid ? ["离线只读", "Offline, read only"] : !cache ? ["离线只读，没有账单缓存", "Offline, read only. No kept bill"] : {fresh: ["离线只读", "Offline, read only"], stale: ["离线只读，缓存已过期", "Offline, read only. The kept bill is out of date"],
      unclear: ["离线只读，缓存时间不清楚", "Offline, read only. The age of the kept bill is unclear"]}[cache.old]);
  const failed = closed && checked && !checked.passed, at = failed && moment(checked.at).split(" ").pop();
  if (linkBusy) line(words, ["正在核对测试链、合约、钱包和每一单的付款……", "Checking the chain, the contracts, the wallet and the payment of every order…"]);
  else if (closed) {
    if (said.why) line(words, failed ? [at + " 核对没有通过：" + said.why.message, at + ", the check did not pass. " + said.why.english] : [said.why.message, said.why.english], "link-why");
    if (link === "lost") line(words, LINK_WORDS.lost);
    else if (cache) line(words, LINK_WORDS.kept);
    else if (linkSaid) line(words, linkNothing());
    line(words, LINK_WORDS.closed);
  } else {
    if (orders) line(words, ["共 " + orders.all + " 单：未结 " + orders.open + " 单，付款未知 " + orders.unknown + " 单。" + (orders.new == null ? "之前没有账单可以比较。" : orders.new ? "其中 " + orders.new + " 单是上次没有读到的。" : ""),
      orders.all + " orders: " + orders.open + " open, " + orders.unknown + " with an unknown payment." + (orders.new == null ? " There was no earlier bill to compare them with." : orders.new ? " " + orders.new + " of them were not in what was read before." : "")], "link-count");
    line(words, LINK_WORDS.nothing);
    if (orders && orders.unknown) line(words, LINK_WORDS.unknown, "link-why");
  }

  // -- the kept bill: from when it is, and whose
  const fact = (name, text, mark) => { both(el("dt", "", null, facts), name); const dd = el("dd", "num", null, facts); both(dd, text); if (mark) { const p = pill(mark[0] + " ", mark[2]); el("span", "", mark[1], p).lang = "en"; dd.append(p); } };
  if (cache) {
    fact(["缓存保存于", "Kept at"], linkKeptAt(cache), LINK_OLD[cache.old]);
    fact(["内容截至", "Read up to"], ["区块 " + cache.block + "，链上时间 " + moment(cache.as_of), "block " + cache.block + ", by the clock of the chain"]);
    fact(["只属于", "Only for"], ["钱包 " + brief(said.address) + "，链 " + brief(cache.chain), "this wallet, this chain and its contracts"]);
  } else if (link === "lost" && linkSaid) fact(["断开于", "Lost at"], [moment(said.since) + " 发现", "when it was noticed"]);

  // -- each step of the last check
  if ((failed || state === "opened" && checked) && !linkBusy) for (const s of checked.steps) {
    const end = LINK_ENDS[s.ok === true ? 0 : s.ok === false ? 1 : 2], li = el("li", "", null, list);
    li.dataset.ok = String(s.ok);
    el("i", "", end[2], li).setAttribute("aria-hidden", "true");
    both(li, [LINK_STEPS[s.step][0] + "：" + end[0], LINK_STEPS[s.step][1] + ": " + end[1]]);
  }

  // -- what is here and not shown
  if (linkKept()) {
    if (said.other_caches) line(notes, ["另有 " + said.other_caches + " 份缓存属于别的钱包、链或合约，没有显示，也没有计入。", said.other_caches + " other kept " + (said.other_caches === 1 ? "bill belongs" : "bills belong") + " to another wallet, chain or contracts. Not shown and not counted."]);
    if (said.damaged_caches) line(notes, ["有 " + said.damaged_caches + " 份缓存已损坏，没有使用。", said.damaged_caches + " kept " + (said.damaged_caches === 1 ? "bill is" : "bills are") + " damaged and not used."], "amber");
    line(notes, ["离线时只能看账单，其他页面要连上才能打开。", "Offline only the bill can be seen. The other pages open once connected."]).parentNode.id = "link-tabs";
  }
  $("link-check").hidden = !closed;
  $("link-check").textContent = linkBusy ? "正在核对…… Checking…" : LINK_CHECK;
  $("link-orders").hidden = $("link-close").hidden = closed;
  $("link-unknown").hidden = closed || !orders || !orders.unknown;
  $("link-unknown").textContent = orders ? "看付款未知的 " + orders.unknown + " 单 See the unknown " + orders.unknown : "";
}
function linkNothing() {  // null: the folder cannot be read
  const n = linkSaid && linkSaid.records;
  return n == null ? ["没有账单缓存，不表示没有订单或没有花费。本机有多少单记录现在读不出来，不是 0。连上测试链才能核对。", "No kept bill does not mean no orders or nothing spent. How many orders are on record here cannot be read now. It is not 0. They can only be checked with the test chain."]
    : ["没有账单缓存，不表示没有订单或没有花费。本机记录里有 " + n + " 单，连上测试链才能核对。", "No kept bill does not mean no orders or nothing spent. Orders on record here: " + n + ". They can only be checked with the test chain."];
}
function linkTabs() {
  for (const tab of document.querySelectorAll('nav [role="tab"]')) if (tab.id !== "tab-bill") {
    tab.classList.toggle("link-shut", linkKept());
    if (linkKept()) { tab.setAttribute("aria-disabled", "true"); tab.setAttribute("aria-describedby", "link-tabs"); } else { tab.removeAttribute("aria-disabled"); tab.removeAttribute("aria-describedby"); }
  }
  if (linkKept()) $("who").textContent = "余额未知 Balance unknown" + (linkSaid ? " · 我的测试地址 " + brief(linkSaid.address) : "");
  if (link === "lost" && !$("who").textContent.startsWith("断开前")) $("who").textContent = $("who").textContent ? "断开前 Before that: " + $("who").textContent : "余额未知 Balance unknown";
}
/** In place of the bill if there is none: no sums at all, since a zero would say too much. */
function noBill(root) {
  root.replaceChildren();
  const box = el("div", "panel empty stack", null, root);
  box.id = "link-none";
  both(el("h2", "", null, box), ["没有可以显示的账单", "No bill to show"]);
  both(el("p", "", null, box), linkNothing());
}

// -- the state, and the way back -------------------------------------------------------------------------------
async function readLink() { return takeLink(await api("link")); }
async function takeLink(said) {
  const was = link, before = linkSaid;
  linkSaid = said; linkSaidAt = Date.now();
  if (said.state !== "online") {
    if (was === "online" && before) linkStops();
    link = said.state; linkOpened = false;
    showLink();
    return;
  }
  if (was === "online") return;
  linkTurn++;  // answers that are still on their way are from before
  if (was === "offline") {  // behind the door there is a hall now, which this page has never asked anything
    sessionStorage.setItem("link-opened", String(said.checked && said.checked.at));
    location.reload();
    return new Promise(() => {});
  }
  link = "online"; linkOpened = true;
  showLink();
  $("link-title").focus({preventScroll: true});
  $("link").scrollIntoView({block: "nearest"});
  const name = document.querySelector('nav [aria-selected="true"]').id.slice(4), old = name === "market" && rows.length;
  await show(name);  // looks again at what is open. A quote or a question that was begun stays as it is and waits for the user
  if (old) await loadMarket();
}
async function checkLink() {
  linkBusy = true;
  showLink();
  let said;
  try { said = await api("link/check", {}); } catch (error) {
    if (error.code === "busy") throw new Trouble("busy", "另一个窗口正在核对，请稍等。 Another window is checking just now. Please wait.");
    throw error;
  } finally { linkBusy = false; if (!said) showLink(); }
  await takeLink(said);
}
/** What the page asks by itself ends, and begins again with the check. An order that is under way is looked at once more, as one that nobody knows about. */
function linkStops() {
  for (const timer of [orderTimer, streamTimer]) clearTimeout(timer);
  setTimeout(() => { if (linkClosed()) Promise.all([underWay && !$("orders").hidden && loadOrders(true), watching && watch(watching)]).catch(() => {}); });
}
linkHeard = state => {
  if (state === link) return;
  if (state !== "online") { linkStops(); link = state; linkOpened = false; showLink(); }
  readLink().catch(() => {});  // the reason; or that it was opened in another window
};
linkKnown = (async () => {
  const opened = sessionStorage.getItem("link-opened");
  sessionStorage.removeItem("link-opened");
  try { await readLink(); } catch { return; }  // an earlier program has no such door
  linkOpened = Boolean(opened) && link === "online";
  showLink();  // also without anything to say: the place that is read aloud has to be there before its words
  if (linkOpened) $("link-title").focus({preventScroll: true});
})();
const linkFirst = () => linkKept() || linkOpened ? "bill" : link === "lost" ? "orders" : "market";
setInterval(() => {
  const now = linkKept() && !linkBusy && linkCache(), mark = now && $("link-facts").querySelector(".pill");
  if (!mark || now.old === "unclear") return;
  if (now.old === "stale" && mark.classList.contains("green")) return showLink();
  [...mark.parentNode.firstElementChild.children].forEach((node, i) => { node.textContent = linkKeptAt(now)[i]; });
}, 15000);
