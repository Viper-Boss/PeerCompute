"use strict";
// The buyer's own orders: what waits for a decision, how far each one is, and the way to an objection.
const PHASES = {paying: "正在提交付款，请勿重复下单。", working: "正在等卖家返回结果。可以关闭页面，稍后再取回。"};
const UNREAD = "unknown";  // the chain did not say anything about it
const unreadOrder = o => o.state === UNREAD || o.state === "unusable";  // a damaged record may also hide a paid order
const ENDED = ["Settled", "Rejected", "Refunded", "unpaid"];
const unclear = o => Boolean(o.payment) && o.payment.state === "unknown";  // nobody can say yet whether it was paid
const ended = o => (ENDED.includes(o.state) || Boolean(o.payment) && o.payment.final) && !unclear(o);
const GROUPS = {all: ["全部", () => true], decide: ["等你决定", o => o.state === "Delivered"],
  running: ["进行中", o => !ended(o) && o.state !== "Delivered"], ended: ["已结束", ended]};
let orderTimer = null, underWay = false, lastOrders = "", group = "all", unfolded = new Set(), folded = new Set();
// The same quote can be open in two windows. "already" alone cannot tell us whether the chain accepted it.
let repeatedOrder = null;
function repeatedPayment(parent, orders) {
  if (!repeatedOrder) return;
  const o = orders.find(item => item.order === repeatedOrder);
  const id = brief(repeatedOrder);
  const confirmed = o && (o.payment ? o.payment.state === "confirmed" : LOCKED.includes(o.state));
  const status = confirmed ? ["原单已有锁款记录。", "The original payment is on record."]
    : o && o.state === "unpaid" && !unclear(o) && !o.under_way && o.phase !== "paying"
      ? ["原单未付款。", "The original order was not paid."]
      : ["原单付款状态待核实，请勿重新下单。", "Check the original payment before ordering again."];
  both(parent, ["订单 " + id + " 已提交过。本次没有再次锁款，也没有重新发送问题。" + status[0],
    "Order " + id + " was already submitted. No second payment or question was sent. " + status[1]],
    "note").setAttribute("role", "status");
}
// The orders first and the money after them: whatever is over in the orders is paid in the sums then. The other way round an order that ends in
// between would be missing in both. What still can differ is an order that ended after the orders were read, so they are read again.
// While the page is read only it asks for both at once and only once, so that nothing is left to ask for when the chain is back. Then either of
// the two can be the older one. If the connection is lost in between, the money is not asked for any more: it is unknown.
async function ordersAndMoney() {
  const live = o => ["Funded", "Delivered"].includes(o.state), over = o => ["Settled", "Rejected", "Refunded"].includes(o.state), money = () => api("streams").catch(() => null);
  const turn = linkTurn, shut = () => linkClosed() || turn !== linkTurn;
  for (let left = 2; ; left--) {
    const asked = api("orders"), once = shut() ? money() : null, said = await asked, streams = once ? await once : shut() ? null : await money();
    const open = streams && streams.used && streams.used.open;
    const apart = Boolean(open) && said.orders.some(o => o.counted && (live(o) && !open.includes(o.order) || once && over(o) && open.includes(o.order)));
    if (shut()) return [said, streams, apart && "shut"];
    if (!apart || !left) return [said, streams, apart];
  }
}
// A payment at a fixed price goes on after "my orders" was opened, so the balance that was read with that page is from before it. Once an order
// whose payment was not certain is seen to be paid, the balance is read, once. If that fails, the page says that it was paid all the same.
const paying = new Set(), locked = new Set(), LOCKED = ["Funded", "Delivered", "Settled", "Rejected", "Refunded"];
// A reload can lose the answer to /pay. Keep only the last few order numbers in this tab,
// never the question or anything that can send it again. Storage is optional.
const fixedKey = "pending-fixed", fixedMax = 4, fixedNumber = id => typeof id === "string" && /^0x[0-9a-f]{64}$/.test(id);
const pendingFixed = new Set();
try {
  const text = sessionStorage.getItem(fixedKey);
  if (text && text.length <= fixedMax * 67 - 1) {  // 66 characters each, separated by commas
    const ids = text.split(",");
    if (ids.length <= fixedMax && ids.every(fixedNumber)) for (const id of ids) pendingFixed.add(id);
  }
} catch { /* this tab cannot keep anything */ }
const fromLastPage = new Set(pendingFixed);
function rememberFixed(order, keep) {
  if (!fixedNumber(order) || pendingFixed.has(order) === keep) return;
  if (keep) {
    if (pendingFixed.size === fixedMax) pendingFixed.delete(pendingFixed.values().next().value);
    pendingFixed.add(order);
  } else pendingFixed.delete(order);
  try {
    if (pendingFixed.size) sessionStorage.setItem(fixedKey, [...pendingFixed].join(","));
    else sessionStorage.removeItem(fixedKey);
  } catch { /* a storage error must not change the payment */ }
}
const paymentHints = new Map();
function priorPayment(order, known) {
  if (!$("orders").hidden || paymentHints.has(order)) return;
  const box = el("div", "note amber row spread");
  const text = el("span", "", "请在“我的订单”核实之前的付款请求" + (known ? " " + brief(order) : "") + "，不要重复付款。", box);
  text.setAttribute("role", "status");
  paymentHints.set(order, text);
  button(box, "查看原单", "plain", async () => {
    needLink();
    group = "all"; folded.delete(order); unfolded.add(order);
    await show("orders");
    if ($("orders").hidden) return;
    const card = $("order-" + order);
    if (!card) return toast("当前列表中没找到原单，无法据此判断是否付款。请在原大厅核对。", true);
    card.tabIndex = -1;
    card.focus({preventScroll: true});
    card.scrollIntoView({block: "start"});
  });
  $("main").prepend(box);
}
// A new tab can see work in progress in the hall's state. A reload can also find a payment
// that has already left the drafts. Ask once by number, without waiting on the order history.
let checkedFixed = null;
function recoverFixed(drafts = []) {
  if (linkClosed()) return;
  for (const {state, order, may_be_paid} of drafts) {
    if (state !== "paying" && state !== "paid" && !may_be_paid) continue;
    if (!fixedNumber(order) || locked.has(order) || paying.has(order) || doubts.has(order)) continue;
    priorPayment(order, true);
    paying.add(order);
  }
  if (paying.size) followBalance();
  if (!$("orders").hidden) return;
  const checked = checkedFixed === linkTurn;
  const turn = checkedFixed = linkTurn;
  for (const order of fromLastPage) {
    if (!pendingFixed.has(order) || locked.has(order)) continue;
    priorPayment(order, paying.has(order));
    if (checked || paying.has(order)) continue;
    api("orders/" + order).then(o => {
      if (linkClosed() || turn !== linkTurn || !paymentHints.has(order) || !pendingFixed.has(order) || paying.has(order)) return;
      if (!o || o.order !== order || typeof o.state !== "string") return;
      paying.add(order);
      balanceAfter([o]);
    }, () => {});  // a missing record is not evidence of nonpayment
  }
}
let paidSeen = 0, paidCounted = 0, balanceBox = null;  // payments that became certain here, how many of them are in the balance at the top, and the notice
const balanceOld = () => paidCounted < paidSeen;
function balanceAfter(orders) {
  let paid = false;
  for (const {order, state, phase, payment} of orders) {
    if (phase === "paying" || unclear({payment})) { if (!locked.has(order)) paying.add(order); }  // while the chain is silent every payment is unknown, also the old ones
    else if (LOCKED.includes(state)) { locked.add(order); paid = paying.delete(order) || paid; }
    else if (state !== UNREAD) paying.delete(order);
    if (!paying.has(order) && (locked.has(order) || state === "unpaid" || payment && payment.final)) {
      rememberFixed(order, false);
      const hint = paymentHints.get(order);
      if (hint) hint.textContent = "已查到原单 " + brief(order) + "，请查看付款详情。";
    }
  }
  if (paid) readBalance();
  followBalance();  // the first list may have arrived after the buyer left the tab
}
// Away from "my orders", look only for payments that were still in doubt. Share one bounded
// series of reads across tabs. Going back or losing the connection retires even an answer in flight.
let balanceWatch = null;
function followBalance() {
  if (linkClosed() || !$("orders").hidden) {
    for (const hint of paymentHints.values()) hint.parentNode.remove();
    paymentHints.clear();
  }
  if (!paying.size || linkClosed() || !$("orders").hidden) {
    if (balanceWatch) {
      clearTimeout(balanceWatch.timer);
      if (balanceWatch.note) balanceWatch.note.remove();
      balanceWatch = null;
    }
    return;
  }
  if (balanceWatch) return;
  const watch = balanceWatch = {}, delays = [1500, 3000, 6000, 12000, 24000, 48000, 96000];
  const active = () => balanceWatch === watch && !linkClosed() && $("orders").hidden;
  const check = async () => {
    if (!active()) return;
    let orders;
    try {
      orders = paying.size === 1 ? [await api("orders/" + paying.values().next().value)] : (await api("orders")).orders;
    } catch { /* no answer yet: keep the payment in doubt */ }
    if (!active()) return;
    if (Array.isArray(orders)) balanceAfter(orders.filter(o => o && paying.has(o.order) && typeof o.state === "string"));
    if (!active()) return;
    if (delays.length) watch.timer = setTimeout(check, delays.shift());
    else if ([...paying].some(order => !paymentHints.has(order))) {
      watch.note = el("p", "note amber", "有付款待核实，顶部余额可能已变。请到“我的订单”查看原单，不要重复付款。");
      watch.note.setAttribute("role", "status");
      $("main").prepend(watch.note);
    }
  };
  watch.timer = setTimeout(check, delays.shift());
}
async function readBalance() {
  paidSeen++;
  $("who").textContent = balanceWaits($("who").textContent);
  if (linkClosed()) return;  // it comes with the check
  try { await loadState(); } catch { /* said below, in its own words: the payment did not fail */ }
  if (balanceOld() && !linkClosed()) balanceNote();
}
const balanceWaits = text => text.replace(/余额 [^·]*/, "余额待更新 ");
/** What was read, and whether that was asked for after the last payment. */
function balanceRead(counted) {
  paidCounted = Math.max(paidCounted, counted);
  if (balanceOld()) $("who").textContent = balanceWaits($("who").textContent);
  else if (balanceBox) { balanceBox.remove(); balanceBox = null; }
}
function balanceNote() {
  if (balanceBox) return;
  const box = balanceBox = el("section", "panel stack", null, null);
  box.id = "balance-late";
  note(box, "已付款，不用再付。只是顶部余额还没更新。", "amber").setAttribute("role", "status");
  button(el("div", "row", null, box), "只更新余额", "do", async () => {
    needLink();
    $("toast").hidden = true;
    await loadState().catch(() => {});
    if (balanceOld()) throw new Error("余额还是没读到。已付款，不用再付，请稍后再更新余额。");
  });
  $("orders").before(box);
}
// Two of these can be under way at once: the timer's, and one after a click. What was asked for later counts, so an answer that comes after a later
// one was shown is dropped, with its error and its pace. One that comes before that is shown: so there is always something, however slow it is.
// One from before the last check of the connection does not count either: that check has the page asked for anew.
let ordersAsked = 0, ordersShown = 0, redrawDue = false;
async function loadOrders(force) {
  clearTimeout(orderTimer);
  const root = $("orders"), mine = ++ordersAsked, turn = linkTurn, late = () => mine < ordersShown || turn !== linkTurn;
  let pace = 6000;
  redrawDue ||= Boolean(force);  // whichever answer comes first, or a click would be lost with an answer that is dropped
  try {
    ghosts(root);
    const [said, streams, apart] = await ordersAndMoney(), text = JSON.stringify([apart, streams && [streams.offered, streams.used], said.allowances, said.orders.map(o =>
      ({...o, payment: still(o.payment), deliver_in: o.deliver_in && Math.ceil(o.deliver_in / 20), review_in: o.review_in && Math.ceil(o.review_in / 20)}))]);
    if (late()) return;
    ordersShown = mine;
    recovered(root);
    if (redrawDue || text !== lastOrders) redraw(root, () => showOrders(said, streams, apart));
    redrawDue = false;
    lastOrders = text;
    balanceAfter(said.orders);
    underWay = said.orders.some(o => PHASES[o.phase]);
    if (underWay || apart || said.orders.some(unclear)) pace = 1500;
    if (!linkClosed() && said.orders.some(o => o.state === UNREAD)) await readLink().catch(() => {});  // was it the connection?
  } catch (error) {
    if (late()) return;
    ordersShown = mine;
    failed(root, error, () => loadOrders(true));
  } finally {
    if (!late()) {
      clearTimeout(orderTimer);  // of one that was asked for before
      if (!root.hidden && !linkClosed()) orderTimer = setTimeout(() => loadOrders(), pace);
    }
  }
}
// What is left of the time changes with every answer. The page counts that by itself and is not drawn anew for it.
const still = p => p && {...p, until: p.until && {...p.until, left_s: 0}};
/** Shows one order, wherever it is listed. It only reads. */
async function findOrder(order) {
  const fixed = (await api("orders")).orders.some(o => o.order === order);
  group = "all"; folded.delete(order); unfolded.add(order);
  await show(fixed ? "orders" : "streams");
  const card = $((fixed ? "order-" : "stream-") + order) || $(fixed ? "orders" : "s-list");
  card.tabIndex = -1;
  card.focus({preventScroll: true});
  card.scrollIntoView({block: "start"});
}
// Whether an order ended the way somebody asked for: null while nobody can say.
async function endedAs(asked, action) {
  const now = await asked;
  return now.state === {confirm: "Settled", dispute: "Rejected", reject: "Rejected", refund: "Refunded"}[action] || (now.under_way || now.state === "unknown" ? null : false);
}
async function act(o, action) {
  const out = o.outcomes[action], missing = action === "confirm" && o.answer !== "ready";
  const words = {
    confirm: {title: "验收并付款", yes: "确认验收", agree: "我已查看结果，同意把款项付给卖家。", warn: "验收后不能撤回。"},
    reject: {title: "拒收已交付的结果", yes: "确认拒收", danger: true, agree: "我明白拒收只退回一半，且不能撤回。",
      warn: "这不是取消付款。卖家已经交付，按演示规则双方各得一半，卖家那一半再扣 1% 维护费。"},
    refund: {title: "全额退款", yes: "确认退款", agree: "卖家逾期未交付，我要求全额退款。"}}[action];
  if (missing) {
    words.warn = "你还没有收到通过校验的结果。现在验收，钱会付给卖家，且不能撤回。";
    words.agree = "我没有可用的结果，仍然同意付款。";
  }
  const yes = await ask({...words, lines: [["退给你", usd(out.back)], ["卖家净得", usd(out.seller)], ["维护费", usd(out.fee)]]});
  if (!yes) return;
  const said = await change("orders/" + o.order + "/" + action, {amount: o.amount, agreed: true, without_answer: missing}, {name: words.yes, about: o.order,
    happened: () => endedAs(api("orders/" + o.order), action), again: () => Promise.all([loadOrders(true), loadState()])});
  rows = [];  // the seller's record has changed: ask again, and do not show the old score until then
  for (const id of ["offers", "excluded"]) $(id).replaceChildren();
  toast(said.already ? "这一单之前已经处理过，没有重复扣款。" : "已完成：" + DONE[said.state][0]);
  await Promise.all([loadOrders(true), loadState()]);
}
// The steps of an order with a fixed price. `at`: by the clock of the test chain.
function orderSteps(o) {
  const t = o.times || {}, step = (name, state, at, text) => ({name, state, at, text});
  const paid = o.state !== "None" && o.state !== "unknown";
  const list = [step("锁款", paid ? "done" : o.phase === "paying" ? "now" : "ahead", t.locked, paid ? usd(o.amount) : null)];
  if (o.state === "Funded") list.push(o.deliver_in ? step("交付", "now", null, "交付期限还剩 " + span(o.deliver_in)) : step("交付", "bad", null, "已逾期，可以全额退款"));
  else if (o.state === "Refunded") list.push(step("交付", "bad", null, "没有交付"));
  else list.push(step("交付", t.delivered ? "done" : "ahead", t.delivered));
  const late = t.closed > t.review_by;
  list.push({
    Delivered: step("你来决定", "now", null, o.review_in ? "验收期还剩 " + span(o.review_in) : "验收期已结束，不能再拒收"),
    Settled: step(late ? "付款" : "验收", "done", t.closed, late ? "验收期已过，款项付给卖家" : null),
    Rejected: step("拒收", "done", t.closed, "双方分账，款项已定"),
    Refunded: step("退款", "done", t.closed, "全额退回")}[o.state] || step("你来决定", "ahead"));
  if (["Delivered", "Rejected"].includes(o.state)) list.push(step("申诉与更正", o.state === "Rejected" ? "open" : "ahead", null, o.state === "Rejected" ? "只登记，不改变款项" : "拒收后可以登记"));
  return list;
}
// The same for an answer that is paid by use. stream.js draws its order and puts its own button into the last step.
function streamSteps(v) {
  const step = (name, state, text) => ({name, state, text}), open = v.state === "Funded", late = open && v.deliver_in === 0 && !v.writing;
  // Delivered by the seller does not mean received here.
  const missing = v.answer == null && ["Delivered", "Settled", "Rejected"].includes(v.state), written = v.counted ? (missing ? "没有收完，已有 " : "") + v.counted.output + " 字符" : null, list = [step("锁款", v.state === "None" ? "ahead" : "done", usd(v.cap))];
  list.push(step("边写边收", open ? late ? "bad" : "now" : missing && v.state !== "Rejected" ? "now" : v.state === "Refunded" ? "bad" : v.state === "None" ? "ahead" : "done", late ? "卖家逾期" : written));
  list.push({Delivered: step("你来决定", "now", v.review_in == null ? null : "还有 " + span(v.review_in)), Settled: step("结算", "done", usd(v.cost)),
    Rejected: step("拒收", "done", "款项已定"), Refunded: step("退款", "done", "全额退回")}[v.state] || step("你来决定", "ahead"));
  if (["Delivered", "Rejected"].includes(v.state)) list.push(step("申诉与更正", v.state === "Rejected" ? "open" : "ahead", v.state === "Rejected" ? "只登记，不改变款项" : "拒收后可以登记"));
  return list;
}
// How much of the locked money is used. Only what the buyer confirmed is certain to be paid.
function spentBar(parent, v) {
  const sure = v.confirmed ? BigInt(v.confirmed.cost) : 0n, used = BigInt(v.cost) > sure ? BigInt(v.cost) : sure;
  gauge(parent, {label: "已用 " + usd(used) + "，最高 " + usd(v.cap), max: v.cap, parts: [[sure, "teal", "已确认收到"], [used - sure, "amber", v.confirmed ? "已写出，未确认" : "已写出"]],
    stop: v.budget && [v.budget, "花到这里就停"], rest: "未用，结算时退回"});
}
// Why a sum cannot be told yet. Nothing is read again while the page is read only, so these words change with the connection and not only with an answer.
const partWords = () => linkClosed() ? "现在只读，金额待核对，不是 0。重新连接并核对后更新" : "有订单刚结束，正在重新读取，不是 0";
let partHints = [];
const statementMoved = linkMoved;
linkMoved = () => {
  if (linkClosed()) followBalance();
  if (statementMoved) statementMoved();
  for (const hint of partHints) hint.textContent = partWords();
};
function buyerFigures(root, orders, total, streams, apart, missing = 0) {
  const sum = (list, of) => list.reduce((n, o) => n + BigInt(of(o)), 0n), decide = orders.filter(GROUPS.decide[1]), used = streams && streams.used;
  const kept = orders.filter(o => ["Funded", "Delivered"].includes(o.state)), way = {Settled: "confirm", Rejected: "reject"}, gone = orders.filter(o => way[o.state]);
  const unread = orders.filter(unreadOrder).length + missing, blind = unread + " 单读不到，不是 0", silent = orders.some(o => o.state === UNREAD);
  const soonest = decide.reduce((least, o) => least == null || o.review_in < least ? o.review_in : least, null), known = total <= orders.length;
  const more = gone.filter(o => !(used && o.counted));  // `spent` has those that a program asked for by `market api`
  const byUse = used ? gone.some(o => o.counted === null) ? null : used.spent : streams && !streams.offered ? 0 : null;  // null: nobody can say, which is not nothing
  const later = partWords();  // the orders and the sums are not of one moment
  const never = streams && !streams.offered, open = never ? "0" : useOf(used).held;  // no contract for it: a real zero
  const box = tiles(root, [
    ["等你决定", unread ? "未知" : String(decide.length), unread ? blind : decide.length ? "最早的还剩 " + span(soonest) + "，过后卖家可自行收款" : "没有要处理的固定价订单"],
    ["固定价锁定中", unread ? "未知" : apart ? "待更新" : money(sum(kept, o => o.amount)), unread ? blind : apart ? later : COIN + "，" + kept.length + " 单"],
    ["按量最多还会花", open != null && !silent ? money(open) : "未知", silent ? blind : never ? "这条测试链没有按量计费合约" : open != null ? COIN + (BigInt(open) ? "，按量未结订单" : "，没有按量未结订单") : "暂时读不到，不是 0"],
    ["已付出", unread || byUse == null ? "未知" : apart ? "待更新" : money(sum(more, o => BigInt(o.amount) - BigInt(o.outcomes[way[o.state]].back)) + BigInt(byUse)), unread ? blind : byUse == null ? "按量花费暂时读不到，不是 0" : apart ? later : COIN + (known ? "，已扣除退款" : "，固定价只计最近 " + orders.length + " 单")]]);
  box.id = "o-figures";
  partHints = apart ? [...box.children].map(tile => tile.lastChild).filter(hint => hint.textContent === later) : [];
  if (used && !silent) amounts(root, [["按量订单已花费", usd(useOf(used).spent)]], used).id = "o-budget";
  if (open && BigInt(open)) button(box.children[2], "去看或停止", "link", () => show("streams"));
}
function showOrders({orders, total, allowances}, streams, apart) {
  const root = $("orders");
  root.replaceChildren();
  const top = el("div", "panel stack", null, root);
  el("h2", "", "我的订单", top);
  repeatedPayment(top, orders);
  const missing = [...pendingFixed].filter(id => !orders.some(o => o.order === id));
  if (missing.length) both(top, ["有 " + missing.length + " 笔付款在当前列表中查不到，仍待核实。请到原大厅查看原单，不要重复付款。",
    "An earlier payment is missing from this list. Check the original hall before paying again."], "note amber").setAttribute("role", "status");
  buyerFigures(top, orders, total, streams, apart, missing.length);
  const left = el("div", "", null, top);
  left.id = "o-allowances";
  allowanceNote(left, allowances);
  if (!orders.length) {
    if (missing.length) return;
    const none = el("div", "empty", null, top);
    el("p", "", "还没有固定价订单。下单前不付款，每一步都会先问你。", none);
    button(none, "去找算力", "do", () => show("market"));
    return;
  }
  const bar = el("div", "row", null, top);
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", "只看");
  for (const [name, [text, fits]] of Object.entries(GROUPS)) {
    const pick = button(bar, text + " " + (name !== "all" && (missing.length || orders.some(unreadOrder)) ? "未知" : orders.filter(fits).length), "chip", () => { group = name; redraw(root, () => showOrders({orders, total, allowances}, streams, apart)); });
    pick.id = "o-" + name;
    pick.setAttribute("aria-pressed", String(group === name));
  }
  const shown = orders.filter(GROUPS[group][1]);
  if (!shown.length) el("p", "empty", "这一类现在没有订单。", root);
  for (const o of shown) showOrder(root, o, o === shown[0]);
  if (total > orders.length) moreInBill(root, orders.length, total);
}
function showOrder(root, o, first) {
  if (linkClosed() && PHASES[o.phase]) o = {...o, phase: null, payment: unclear(o) ? {...o.payment, next: "look"} : o.payment};  // the page asks no more by itself, so it must not say "wait"
  const card = el("article", "panel stack", null, root), top = el("div", "row spread", null, card), name = o.model || "订单 " + brief(o.order);
  card.id = "order-" + o.order;
  el("h3", "said", name, top);
  const side = el("div", "row", null, top);
  side.append(pill(...(unclear(o) ? DONE.unknown : o.phase === "paying" ? ["正在付款", "amber"] : DONE[o.state] || DONE.unknown)));
  const reconcile = row => moneyPart(row, "orders", o.order, [o.state, o.phase, o.payment && o.payment.state], card);
  if (o.state === "unusable") { note(card, o.trouble, "red"); reconcile(el("div", "row", null, card)); return; }
  // An order that is over takes one line, except the latest one or if it was opened.
  const over = ended(o) && !PHASES[o.phase], closed = over && (first ? folded.has(o.order) : !unfolded.has(o.order));
  if (over) {
    if (closed) el("span", "num dim", (o.times && o.times.closed ? day(o.times.closed) + " · " : "") + usd(o.amount), side);
    const more = button(side, closed ? "展开" : "收起", "link", () => {
      (closed ? unfolded : folded).add(o.order); (closed ? folded : unfolded).delete(o.order);
      return loadOrders(true);
    });
    more.setAttribute("aria-expanded", String(!closed));
    more.setAttribute("aria-label", (closed ? "展开" : "收起") + "：" + name + "，" + brief(o.order));
    if (closed) { card.classList.add("shut"); return; }
  }
  const finished = {Settled: "confirm", Rejected: "reject", Refunded: "refund"}[o.state], out = finished && o.outcomes[finished];
  const track = o.outcomes && steps(card, orderSteps(o));
  const paid = paymentCard(card, o.payment), shared = paid && SHARED[o.payment.code];
  pairs(card, [["金额", usd(o.amount)], ["卖家", brief(o.seller)], ["订单号", paid ? null : brief(o.order)], ["替换原单", o.instead_of && brief(o.instead_of)], ["方式", o.way === "direct" ? "直连，零维护费" : null],
    ["退给你", out && usd(out.back)], ["卖家净得", out && usd(out.seller)], ["维护费", out && usd(out.fee)]]);
  if (PHASES[o.phase]) note(card, PHASES[o.phase]);
  else if (o.trouble && !shared) note(card, o.trouble, "amber");  // the card has said it in both languages
  if (o.state === "Delivered") note(card, "请先查看结果，再选择验收或拒收。程序不会替你自动验收。验收期过后，卖家可以自行收款。");
  const answer = el("div", "", null, card), row = el("div", "row", null, card);
  const reveal = async () => {
    const a = await api("orders/" + o.order + "/answer");
    open.add(o.order);
    answer.className = "stack";
    answer.replaceChildren();
    el("small", "dim", "你的问题", answer);
    el("pre", "", a.prompt, answer);
    el("small", "dim", "卖家返回的结果（输出 " + a.tokens_out + " token，卖家自报）", answer);
    el("pre", "", a.output, answer);
  };
  if (o.answer === "ready") {
    button(row, open.has(o.order) ? "收起结果" : "查看结果", "plain", async () => {
      if (open.has(o.order)) { open.delete(o.order); await loadOrders(true); } else { await reveal(); await loadOrders(true); }
    }).setAttribute("aria-expanded", String(open.has(o.order)));
    if (open.has(o.order)) reveal().catch(e => toast(e.message, true));
  } else if (o.actions.includes("fetch")) {
    button(row, "取回结果（不再付款）", "do", async () => { await api("orders/" + o.order + "/fetch", {}); open.add(o.order); await loadOrders(true); });
  }
  if (o.actions.includes("confirm")) button(row, "验收并付款", "do", () => act(o, "confirm"));
  if (o.actions.includes("reject")) button(row, "拒收（退回一半）", "danger", () => act(o, "reject"));
  if (unclear(o)) button(row, LOOK, "plain", () => loadOrders(true));
  else if (shared) button(row, "重新下单 Order again", "plain", () => show("market"));  // the same seller too: the quote was fine
  else if (["None", "unpaid", "Refunded", "Rejected", "Settled"].includes(o.state) && !PHASES[o.phase]) button(row, "换个卖家", "plain", () => startSwitch(o));
  else if (o.state === "Funded") note(card, "这一单还没有结束。在它结束之前，只查询原单，不会再次付款，也不会把问题发给别的卖家。");
  if (o.actions.includes("refund")) button(row, "全额退款", "do", () => act(o, "refund"));
  if (["Funded", "Delivered", "Settled", "Rejected", "Refunded"].includes(o.state) && !PHASES[o.phase]) {
    const box = el("div", "", null, card), shut = () => { openCases.delete(o.order); box.className = ""; box.replaceChildren(); };
    button(o.state === "Rejected" ? track.end : row, "争议中心", "plain", () => openCases.has(o.order) ? shut() : showCase(o, box));
    if (openCases.has(o.order)) showCase(o, box).catch(e => toast(e.message, true));
  }
  reconcile(row);
}
