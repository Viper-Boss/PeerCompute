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
  older: ["较早版本的记录", "Record of an earlier version"], differs: ["本机有两份不同的记录，金额来自测试链", "Two different records here. The amounts come from the test chain"]};
const NOT_KNOWN = ["未知", "unknown"], NOT_YET = ["未结", "open"];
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

// -- the three sums -----------------------------------------------------------------------------------
const billOrders = n => [n + " 单", n + (n === 1 ? " order" : " orders")];
/** `scope`: which orders these figures are about, in both languages. */
function billSum(parent, id, name, scope, s) {
  const old = $(id), unfolded = old ? old.querySelector("details").open : innerWidth > 760, box = el("section", "panel stack", null, null), title = el("h3", "", null, box);
  box.id = id;
  box.setAttribute("aria-label", name.join(" "));
  both(title, name);
  both(box, scope, "scope");
  const paid = el("div", "", null, box);
  both(paid, ["已结清的订单，你一共付出", "Settled orders: what you paid in all"], "small");
  el("div", "big num", money(s.settled.cost) + " " + COIN, paid);
  el("small", "dim num", inUnits(s.settled.cost), paid);
  const [n, inAll] = billOrders(s.settled.orders);
  both(paid, [n + "已结清", inAll + " settled"], "small");
  // What the figure above does not contain. Each line says so by its own words, and stays in sight when there is nothing.
  const rest = el("dl", "rest", null, box), line = (label, count, value, says, warn) => {
    both(el("dt", "", null, rest), label);
    const room = el("dd", "num" + (warn && count ? " warn" : ""), null, rest);
    both(room, count ? billOrders(count) : ["没有", "none"]);
    if (count && value) room.append(value);
    if (count && says) both(room, says, "small");
  };
  line(["未结", "Open"], s.open.orders, amount(s.open.locked), ["锁在合约里，还没定给谁，没算进上面", "Locked and not decided yet. Not in the figure above"], true);
  const least = s.unknown.without_amount, most = s.unknown.at_most;
  const ceiling = most == null ? null : el("span", "sum");
  if (ceiling) { both(ceiling, ["最多", "at most"], "small"); ceiling.append(...amount(most).childNodes); }
  line(["未知", "Unknown"], s.unknown.orders, ceiling, least ? [(most == null ? "" : "另有 ") + least + " 单连上限也不知道。不是 0，也不是已付款，没算进上面", (most == null ? "" : "For ") + least + (most == null ? " without" : " more there is not even") + " an upper bound. Neither zero nor paid. Not in the figure above"]
    : ["不是 0，也不是已付款，没算进上面", "Neither zero nor paid. Not in the figure above"], true);
  line(["没有付款", "Not paid"], s.unpaid.orders, null, null);
  line(["本机记录有缺", "Record missing or damaged"], s.gaps, null, ["已包含在上面各类里，不另外计数", "Already counted in the lines above, not once more"], true);
  const fold = el("details", "", null, box), inside = el("dl", "", null, (both(el("summary", "", null, fold), ["已结清的钱去了哪里", "Where the settled money went"]), fold));
  fold.open = unfolded;
  const part = (label, value, cls) => { both(el("dt", "", null, inside), label); el("dd", "num " + (cls || ""), null, inside).append(amount(value)); };
  part(["锁入", "Locked"], s.settled.locked);
  part(["− 退回你的钱包", "− Came back to you"], s.settled.back);
  if (BigInt(s.settled.kept)) part(["− 在合约里等你领取", "− Kept by the contract for you"], s.settled.kept, "warn");
  part(["= 你付出", "= You paid"], s.settled.cost, "total");
  part(["其中卖家净得", "Of that, the sellers' net"], s.settled.seller_net);
  part(["其中维护费（市场 1%）", "Of that, maintenance (market 1%)"], s.settled.fee);
  for (const [way, label] of [["market", ["市场", "Market"]], ["direct", ["直连，不收维护费", "Direct, no maintenance"]]]) {
    const [count, counted] = billOrders(s[way].orders);
    part([label[0] + "，" + count, label[1] + ", " + counted], s[way].cost);
  }
  parent.append(box);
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
  const kind = BILL_KINDS[r.kind] || ["计价未知", "price unknown"], way = BY[r.way] || ["渠道未知", "way unknown"];  // a damaged record cannot tell
  both(what, [way[0] + "，" + kind[0], way[1] + ", " + kind[1]], "small");
  const state = cell(2, "how"), look = {open: ["未结", "Open", "amber"], unpaid: ["没有付款", "Not paid", ""], settled: BILL_PILLS[r.chain] || BILL_PILLS.Settled}[r.state] || ["未知", "Unknown", "amber"];
  const mark = pill("", look[2]);
  mark.append(look[0] + " · ", el("span", "", look[1]));
  mark.lastChild.lang = "en";
  state.append(mark);
  const says = r.state === "open" ? BILL_WAITS[r.chain] : BILL_WHY[r.why];
  if (says) both(state, says, "small");
  if (BILL_RECORDS[r.record] && !(r.record === "unreadable" && r.why === "unreadable") && !(r.record === "differs" && r.why === "listed_twice")) both(state, BILL_RECORDS[r.record], "small" + (r.record === "older" ? "" : " warn"));
  const none = r.state === "open" ? NOT_YET : NOT_KNOWN;
  cell(3, "r num").append(amount(r.locked));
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
  const top = el("div", "panel stack", null, root), head = el("div", "row spread", null, top), title = el("div", "", null, head);
  both(el("h2", "", null, title), ["账单", "Bill"]).parentNode.id = "b-title";
  $("b-title").tabIndex = -1;
  el("p", "dim small num", null, title).id = "b-as-of";
  button(head, BILL_AGAIN, "plain", () => loadBill({page: "1"}, true)).id = "b-again";
  both(top, ["金额以" + COIN + "计，小字是最小单位的整数，1 个最小单位 = 0.000001。金额来自本机测试链。本页只读，不付款、不授权、不改动订单。",
    "Amounts are in the simulated coin. The small figures are whole numbers of its smallest unit, 0.000001. They come from the test chain. This page only reads: it pays, allows and changes nothing."], "small");
  el("div", "", null, root).id = "b-sums";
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
  both($("b-as-of"), ["截至区块 " + said.block + "，" + moment(said.as_of) + "。买家 " + brief(said.address), "Up to block " + said.block + ". What happens later is here after “Load again”"]);
  const sums = $("b-sums"), old = [...sums.children];
  const picked = i => BILL_PICKS.filter(([name]) => f[name] !== "all").map(([name, , words]) => words[f[name]][i]).join(i ? ", " : "，");
  billSum(sums, "b-all", ["全部历史", "Everything"], ["全部 " + all.orders + " 单，截至区块 " + said.block, "all " + all.orders + " orders up to block " + said.block], all);
  billSum(sums, "b-filter", ["当前筛选", "This filter"], plain ? ["没有筛选，和全部历史相同，" + some.orders + " 单", "no filter: the same " + some.orders + " orders"] : [picked(0) + "，" + some.orders + " 单", picked(1) + ", " + some.orders + " of " + all.orders + " orders"], some);
  billSum(sums, "b-page", ["本页", "This page"], to ? ["只有第 " + from + "–" + to + " 单", "only orders " + from + "–" + to + " of the " + some.orders + " in this filter"] : ["没有订单", "no orders"], said.sums.page);
  old.forEach(n => n.remove());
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
/** Below a list that shows only the newest orders: that there are more, and the way to all of them. `total` may be missing. */
function moreInBill(parent, shown, total) {
  const box = el("div", "note row spread", null, parent);
  both(box, total == null ? ["只显示最近 " + shown + " 单。更早的在账单里。", "Only the newest " + shown + " orders are shown. Earlier ones are in the bill."]
    : ["只显示最近 " + shown + " 单，共 " + total + " 单。其余在账单里。", "The newest " + shown + " of " + total + " orders are shown. The others are in the bill."]);
  button(box, "看完整账单 See the whole bill", "plain", () => show("bill"));
  return box;
}
