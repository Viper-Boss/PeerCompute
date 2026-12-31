"use strict";
// The buyer's whole history in pages, with three sums that are never mixed up: everything, what the filter leaves, and this page.
// It only reads. All amounts are whole numbers in strings; null means "not known", which is written out and never becomes 0.
const BILL_STATES = {all: ["全部状态", "All states"], settled: ["已结清", "Settled"], open: ["未结", "Open"], unpaid: ["没有付款", "Not paid"], unknown: ["未知", "Unknown"], gaps: ["本机记录有缺", "Record missing or damaged"]};
const BILL_WAYS = {all: ["市场和直连", "Market and direct"], market: ["市场", "Market"], direct: ["直连", "Direct"]};
const BILL_BY = {all: ["固定价和按量", "Fixed and by use"], fixed: ["固定价", "Fixed price"], by_use: ["按量", "By use"]};
const BILL_SIZES = [10, 25, 50, 100], BILL_PICKS = [["state", ["状态", "State"], BILL_STATES], ["way", ["渠道", "Way"], BILL_WAYS], ["by", ["计价", "Price"], BILL_BY]];
const BILL_KINDS = {fixed: ["固定价", "fixed price"], metered: PAID_BY.by_use, staged: PAID_BY.staged};
const BILL_PILLS = {Settled: ["已结清", "Settled", "green"], Rejected: ["已拒收", "Rejected", ""], Refunded: ["已退款", "Refunded", ""]};  // settled orders, by how they ended
const BILL_WAITS = {Funded: ["等卖家交付", "waiting for the seller"], Delivered: ["等你验收", "waiting for your decision"]};
const BILL_WHY = {maybe_paid: ["付款已经发出，还不知道有没有成功", "The payment was sent. Nobody knows yet whether it got through"], not_on_the_chain: ["本机有记录，这条测试链上没有", "Recorded here, but not on this test chain"],
  unreadable: ["本机记录已损坏，测试链上也查不到", "The record here is damaged, and the test chain does not know the order"], other_contract: ["属于这条测试链以外的合约", "It belongs to a contract outside this test chain"],
  unreachable: ["测试链没有回应", "The test chain did not answer"], does_not_add_up: ["链上的金额互相对不上", "The amounts on the chain contradict each other"], listed_twice: ["本机有两份不同的记录", "There are two different records of it here"]};
const BILL_RECORDS = {missing: ["本机没有这一单的记录，金额来自测试链", "No record here. The amounts come from the test chain"], unreadable: ["本机记录已损坏", "The record here is damaged"],
  older: ["本机记录比测试链旧，金额以测试链为准", "The record here is behind the test chain. The amounts come from the chain"], differs: ["本机有两份不同的记录，金额来自测试链", "Two different records here. The amounts come from the test chain"]};
const NOT_KNOWN = ["未知", "unknown"], NOT_YET = ["未结", "open"], OPEN_THEN = ["当时未结", "open then"];  // then: when a kept bill was read, see offline.js
const billIsKept = () => link === "offline";
const BILL_AGAIN = "重新载入 Load again";
// What is on the page, what was asked for last, and the number of that question: an answer to an earlier one comes too late.
let bill = null, billWanted = {state: "all", way: "all", by: "all", size: "25", page: "1"}, billAsked = 0;

const inUnits = units => units + " 最小单位 units";
// An amount for people, and below it the same as the whole number that the chain keeps.
function amount(units, otherwise = NOT_KNOWN) {
  const node = el("span", "sum");
  if (units == null) { node.classList.add("unsure"); both(node, otherwise); return node; }
  el("span", "", money(units), node);
  el("small", "dim", String(BigInt(units)), node).title = inUnits(units);
  return node;
}

// -- the three sums, side by side -------------------------------------------------------------------------
// One line for each kind of money, one column for each range: whatever is not in the first line is named below it and never added to it.
const billOrders = n => n ? n + " 单" + (n === 1 ? " order" : " orders") : "没有 none";
const BILL_LINES = [  // name, what it means, amount, orders. `warn`: money about which something is still open
  {name: ["你付出", "You paid"], says: ["只算已结清的订单，已扣除退回的钱", "Settled orders only, without what came back"], units: s => s.settled.cost, orders: s => s.settled.orders, main: true},
  {name: ["未结", "Open"], says: ["锁在合约里，还没定给谁。没有算进“你付出”", "Locked, not decided yet. Not part of “You paid”"], then: ["缓存时锁在合约里，之后可能变了。没有算进“你付出”", "Locked as of then. It may have changed. Not part of “You paid”"], units: s => s.open.locked, orders: s => s.open.orders, warn: true},
  {name: ["未知", "Unknown"], says: ["付没付、付了多少还不能确定。不是 0，也不算已付款。没有算进“你付出”", "Not certain whether or how much was paid. Neither zero nor paid. Not part of “You paid”"], units: s => s.unknown.at_most, orders: s => s.unknown.orders, warn: true, most: true},
  {name: ["没有付款", "Not paid"], says: ["确定没有扣钱", "Nothing was taken, that is certain"], orders: s => s.unpaid.orders},
  {name: ["本机记录有缺", "Record missing or damaged"], says: ["已经在上面各行里，不是另外的订单", "Already in the lines above, no further orders"], orders: s => s.gaps, warn: true}];
const BILL_PARTS = [  // where the money of the settled orders went
  {name: ["锁入", "Locked"], units: s => s.settled.locked}, {name: ["− 退回你的钱包", "− Came back to you"], units: s => s.settled.back},
  {name: ["− 在合约里等你领取", "− Kept by the contract for you"], units: s => s.settled.kept, warn: true}, {name: ["= 你付出", "= You paid"], units: s => s.settled.cost, total: true},
  {name: ["其中卖家净得", "of that, the sellers' net"], units: s => s.settled.seller_net}, {name: ["其中维护费，市场 1%，直连 0", "of that, maintenance: market 1%, direct 0"], units: s => s.settled.fee},
  {name: ["市场订单，你付出", "Market orders, you paid"], units: s => s.market.cost, orders: s => s.market.orders}, {name: ["直连订单，你付出", "Direct orders, you paid"], units: s => s.direct.cost, orders: s => s.direct.orders}];
let billParts = null;  // whether these lines are shown: at first only where there is room
function billSums(root, columns) {
  root.replaceChildren();
  const table = el("table", "sums", null, root), top = el("tr", "", null, el("thead", "", null, table));
  table.setAttribute("aria-labelledby", "b-title");
  el("td", "", null, top);
  for (const c of columns) {
    const head = el("th", "r", null, top);
    head.scope = "col"; head.dataset.of = c.id;
    both(head, c.name); both(head, c.range, "range");
  }
  const lines = (list, cls) => {
    const body = el("tbody", cls, null, table);
    for (const l of list) {
      const tr = el("tr", l.main ? "main" : l.total ? "total" : "", null, body), name = el("th", "", null, tr);
      name.scope = "row";
      both(name, l.name, "name");
      if (l.says) both(name, l.then && billIsKept() ? l.then : l.says, "says");
      for (const c of columns) {
        const td = el("td", "r num", null, tr), n = l.orders ? l.orders(c.sums) : c.sums.settled.orders ? null : 0, units = l.units ? l.units(c.sums) : null;
        td.dataset.of = c.id;
        if (l.warn && (n || n == null && BigInt(units))) td.classList.add("warn");
        const count = n == null ? null : el("span", "count", billOrders(n));
        if (count && l.warn) td.append(count);  // that there are such orders comes first, and then how much it is about
        if (l.units && n !== 0) {  // no order at all is said in words: a 0 next to unknown orders would look as if they had cost nothing
          if (l.most) el("small", "", units == null ? "上限也不知道 no upper bound" : "最多 at most", td);
          if (units != null) td.append(amount(units));
          if (l.most && units != null && c.sums.unknown.without_amount) el("small", "", "另 " + c.sums.unknown.without_amount + " 单连上限也不知道 more, no upper bound", td);
        }
        if (count && !l.warn) td.append(count);
      }
    }
    return body;
  };
  lines(BILL_LINES, "");
  lines(BILL_PARTS, "parts").id = "b-parts";
  unfoldParts();
}
function unfoldParts() {
  const more = $("b-more");
  $("b-parts").hidden = !billParts;
  more.textContent = billParts ? "收起明细 Hide the details" : "已结清的钱去了哪里 Where the settled money went";
  more.setAttribute("aria-expanded", String(billParts));
}

// -- the orders of this page --------------------------------------------------------------------------
const BILL_HEADS = [["时间", "When"], ["订单", "Order"], ["状态", "State"], ["锁入", "Locked"], ["退回", "Came back"], ["卖家净得", "Seller's net"], ["维护费", "Maintenance"], ["你付出", "You paid"]];
function billRow(body, r) {
  const tr = el("tr", "", null, body), cell = (i, cls) => { const td = el(i === 1 ? "th" : "td", cls, null, tr); td.dataset.k = BILL_HEADS[i].join(" "); if (i === 1) td.scope = "row"; return td; };
  tr.dataset.order = r.order; tr.dataset.state = r.state;
  const when = cell(0, "num when"), [day_, hour] = r.at == null ? NOT_KNOWN : moment(r.at).split(" ");
  both(when, [day_, hour]);
  if (r.at_is === "quote_until") both(when, ["报价到这时为止", "end of the quote"], "small");
  const what = cell(1, "what");
  el("span", "said", r.model || "没有记下模型", what);
  orderNumber(what, r.order);
  moneyPart(what.lastChild, "bill", r.order, [r.state, r.chain, r.kept, r.why], tr);
  const kind = BILL_KINDS[r.kind] || ["计价未知", "price unknown"], way = BY[r.way] || ["渠道未知", "way unknown"];  // a damaged record cannot tell
  both(what, [way[0] + "，" + kind[0], way[1] + ", " + kind[1]], "small");
  const state = cell(2, "how"), look = {open: billIsKept() ? ["当时未结", "Open then", "amber"] : ["未结", "Open", "amber"], unpaid: ["没有付款", "Not paid", ""], settled: BILL_PILLS[r.chain] || BILL_PILLS.Settled}[r.state] || ["未知", "Unknown", "amber"];
  const mark = pill("", look[2]);
  mark.append(look[0] + " · ", el("span", "", look[1]));
  mark.lastChild.lang = "en";
  state.append(mark);
  const says = r.state === "open" ? BILL_WAITS[r.chain] : BILL_WHY[r.why];
  if (says) both(state, r.state === "open" && billIsKept() ? ["缓存时" + says[0] + "，之后可能变了", says[1] + " as of then. It may have changed"] : says, "small");
  if (BILL_RECORDS[r.record] && !(r.record === "unreadable" && r.why === "unreadable") && !(r.record === "differs" && r.why === "listed_twice")) both(state, BILL_RECORDS[r.record], "small" + (r.record === "older" ? "" : " warn"));
  const none = r.state === "open" ? billIsKept() ? OPEN_THEN : NOT_YET : NOT_KNOWN;
  cell(3, "r num locked").append(amount(r.locked));
  const back = cell(4, "r num");
  back.append(amount(r.back, none));
  if (r.kept != null && BigInt(r.kept)) { const more = el("span", "sum warn", null, back); both(more, ["另在合约里等你领取", "and kept by the contract"], "small"); more.append(...amount(r.kept).childNodes); }
  cell(5, "r num").append(amount(r.seller_net, none));
  const fee = cell(6, "r num");
  fee.append(amount(r.fee, none));
  if (r.way === "direct" && r.fee != null) both(fee, ["直连不收", "direct: none"], "small");
  const cost = cell(7, "r num paid");
  cost.append(amount(r.cost, none));
  if (r.state === "unknown" && r.at_most != null) { const more = el("span", "sum", null, cost); both(more, ["最多", "at most"], "small"); more.append(...amount(r.at_most).childNodes); }
}
function billList(root, orders) {
  root.replaceChildren();
  if (!orders.length) { both(el("div", "panel empty", null, root), ["这里没有订单。", "No orders here."]); return; }
  const table = el("table", "bill", null, root), top = el("tr", "", null, el("thead", "", null, table));
  table.setAttribute("aria-labelledby", "b-where");
  BILL_HEADS.forEach((h, i) => { const th = el("th", i > 2 ? "r" : "", null, top); th.scope = "col"; both(th, h); });
  const body = el("tbody", "", null, table);
  for (const r of orders) billRow(body, r);
}

// -- the page -------------------------------------------------------------------------------------------
/** Everything that takes the keyboard is made once and stays: only words and numbers change around it. */
function billFrame(root) {
  if ($("b-where")) return;
  const head = el("div", "row spread", null, root), title = el("div", "", null, head);
  head.id = "b-head";
  both(el("h2", "", null, title), ["账单", "Bill"]).parentNode.id = "b-title";
  $("b-title").tabIndex = -1;
  el("p", "dim small num", null, title).id = "b-as-of";
  button(head, BILL_AGAIN, "plain", () => loadBill({page: "1"}, true)).id = "b-again";
  both(title, ["金额以" + COIN + " 计，来自本机测试链；小字是最小单位的整数，1 = 0.000001。账单只读，不会付款。",
    "Amounts in the simulated coin, from the test chain. Small figures: whole numbers of the smallest unit, 1 = 0.000001. The bill only reads and never pays."], "small");
  const others = el("div", "note amber", null, root);  // orders of another wallet in this folder
  others.id = "b-others"; others.hidden = true;
  const wish = el("div", "", null, root);
  wish.id = "b-wish"; wish.setAttribute("role", "group"); wish.setAttribute("aria-label", "筛选 Filter");
  const choose = (name, label, options) => {
    const field = el("label", "", null, wish), pick = (both(field, label), el("select", "", null, field));
    pick.id = "b-" + name;
    for (const [value, words] of options) el("option", "", words, pick).value = value;
    pick.value = billWanted[name];
    pick.addEventListener("change", () => loadBill({[name]: pick.value, page: "1"}).catch(e => toast(e.message, true)));
  };
  for (const [name, label, options] of BILL_PICKS) choose(name, label, Object.entries(options).map(([value, words]) => [value, words.join(" ")]));
  choose("size", ["每页", "Per page"], BILL_SIZES.map(n => [String(n), n + " 单 orders"]));
  const sums = el("section", "panel", null, root);
  sums.setAttribute("aria-label", "三种合计 Three sums");
  el("div", "", null, sums).id = "b-sums";
  const more = button(sums, "", "link", () => { billParts = !billParts; unfoldParts(); });
  more.id = "b-more"; more.setAttribute("aria-controls", "b-parts");
  if (billParts == null) billParts = innerWidth > 760;
  const pager = (above, id) => {
    const row = el("nav", "row pager", null, root);
    row.setAttribute("aria-label", "翻页 Pages"); row.id = id;
    if (above) { const where = el("p", "", null, row); where.id = "b-where"; where.setAttribute("role", "status"); }
    for (const [name, text, to] of [["first", "首页 First", () => 1], ["before", "上一页 Previous", p => p.number - 1], ["next", "下一页 Next", p => p.number + 1], ["last", "末页 Last", p => p.pages]]) {
      const go = el("button", "plain", text, row);
      go.type = "button"; go.dataset.go = name;
      go.addEventListener("click", async () => {  // stays enabled for the keyboard, which would be lost otherwise. aria-disabled says that there is nothing to do
        if (go.getAttribute("aria-disabled") === "true" || !bill) return;
        await loadBill({page: String(to(bill.page))});
        if (!above && bill) { $("b-pages").querySelector('[data-go="' + name + '"]').focus({preventScroll: true}); $("b-pages").scrollIntoView(); }
      });
    }
  };
  pager(true, "b-pages");
  el("div", "", null, root).id = "b-list";
  pager(false, "b-pages-below");
}
function showBill(said) {
  bill = said;
  const {number, pages, from, to} = said.page, f = said.filter, all = said.sums.all, some = said.sums.filter, plain = BILL_PICKS.every(([name]) => f[name] === "all");
  $("b-as-of").textContent = "";
  $("b-as-of").className = "small num " + (billIsKept() ? "warn" : "dim");
  both($("b-as-of"), billIsKept() ? ["缓存的账单，截至区块 " + said.block + "，" + moment(said.as_of) + "。买家 " + brief(said.address), "A kept bill, up to block " + said.block + ". What happened later is only here after “Connect and check”"] : ["截至区块 " + said.block + "，" + moment(said.as_of) + "。买家 " + brief(said.address), "Up to block " + said.block + ". What happens later is here after “Load again”"]);
  const picked = i => BILL_PICKS.filter(([name]) => f[name] !== "all").map(([name, , words]) => words[f[name]][i]).join(i ? ", " : "，");
  $("b-others").hidden = !said.other_wallets;
  $("b-others").textContent = "";
  if (said.other_wallets) both($("b-others"), ["本机文件夹里另有 " + said.other_wallets + " 单属于别的钱包地址，不在这份账单里，也没有计入任何合计。", said.other_wallets + (said.other_wallets === 1 ? " more order" : " more orders") + " in this folder belong to another wallet address. They are not in this bill and in none of its sums."]);
  billSums($("b-sums"), [
    {id: "all", name: ["全部历史", "Everything"], range: billIsKept() ? ["缓存：共 " + all.orders + " 单，到区块 " + said.block, "kept bill: all " + all.orders + ", up to block " + said.block] : ["共 " + all.orders + " 单，到区块 " + said.block, "all " + all.orders + ", up to block " + said.block], sums: all},
    {id: "filter", name: ["当前筛选", "This filter"], range: plain ? ["没有筛选，同全部历史", "no filter: everything"] : [picked(0) + "，共 " + some.orders + " 单", picked(1) + ", " + some.orders + " in all"], sums: some},
    {id: "page", name: ["本页", "This page"], range: to ? ["只有第 " + from + "–" + to + " 单", "only orders " + from + "–" + to] : ["没有订单", "no orders"], sums: said.sums.page}]);
  for (const [name] of BILL_PICKS) $("b-" + name).value = f[name];
  $("b-size").value = String(said.page.size);
  $("b-where").textContent = "";
  both($("b-where"), ["第 " + number + " / " + pages + " 页" + (to ? "，第 " + from + "–" + to + " 单，共 " + some.orders + " 单" : "，没有订单"), "Page " + number + " of " + pages + (to ? ", orders " + from + "–" + to + " of " + some.orders : ", no orders")]);
  document.querySelectorAll(".pager [data-go]").forEach(b => b.setAttribute("aria-disabled", String(["first", "before"].includes(b.dataset.go) ? number <= 1 : number >= pages)));
  $("b-pages-below").hidden = said.orders.length < 8;
  billList($("b-list"), said.orders);
}
/** Without `fresh` the pages stay those of the bill that is shown, so that no order is skipped or shown twice while new ones arrive. */
async function loadBill(change, fresh) {
  const root = $("bill"), mine = ++billAsked, held = document.activeElement;
  billWanted = {...billWanted, ...change};
  const over = () => mine !== billAsked;
  if (!bill) ghosts(root);
  root.setAttribute("aria-busy", "true");
  try {
    const wanted = new URLSearchParams(billWanted), old = bill && !fresh ? bill.snapshot : null;
    if (old) wanted.set("snapshot", old);
    const said = await api("bill?" + wanted);
    if (over()) return;
    const inBox = held && held.closest && held.closest(".failed");
    recovered(root);
    billFrame(root);
    showBill(said);
    billWanted = {...said.filter, size: String(said.page.size), page: String(said.page.number)};
    if (inBox) $("b-title").focus({preventScroll: true});
  } catch (error) {
    if (over()) return;
    if (error.code === "no_cache") { bill = null; noBill(root); return; }
    const gone = error.code === "snapshot_over", again = {...billWanted}, inBox = held && held.closest && held.closest(".failed");
    if (bill) {  // the fields say what is shown, not what was asked for. Trying again asks for that once more
      billWanted = {...bill.filter, size: String(bill.page.size), page: String(bill.page.number)};
      for (const name of ["state", "way", "by", "size"]) $("b-" + name).value = billWanted[name];
    }
    recovered(root);
    failed(root, {message: error.message + (gone ? " This bill was replaced by a newer one." : " The bill cannot be read completely now, so no new figures are shown. This says nothing about any payment.")}, () => loadBill(again, gone || !bill));
    const box = root.querySelector(":scope>.failed"), retry = box.querySelector("button");
    retry.textContent = gone ? BILL_AGAIN : "再试一次 Try again";
    if (inBox) retry.focus({preventScroll: true});
    box.scrollIntoView({block: "nearest"});
  } finally {
    if (!over()) root.removeAttribute("aria-busy");
  }
}
/** Below a list that shows only the newest orders: that there are more, and the way to all of them. `total` counts the records of
    this computer; the bill also has orders whose record is gone. An earlier program does not say it. */
function moreInBill(parent, shown, total) {
  const box = el("div", "note row spread", null, parent);
  both(box, total == null ? ["只显示最近 " + shown + " 单。更早的在账单里。", "Only the newest " + shown + " orders are shown. Earlier ones are in the bill."]
    : ["只显示最近 " + shown + " 单，本机记录共 " + total + " 单。完整历史在账单里。", "The newest " + shown + " of " + total + " orders recorded here are shown. The whole history is in the bill."]);
  button(box, "看完整账单 See the whole bill", "plain", () => show("bill"));
  return box;
}
