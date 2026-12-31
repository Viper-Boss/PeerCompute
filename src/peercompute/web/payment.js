"use strict";
// Whether an order was paid, for people who are not sure: one card for each order, and what allowances are still there.
// It only shows what the program read from the chain. Nothing here pays, orders or changes an allowance.
const PAYMENT = {  // Chinese, English, colour, what it means in both
  not_authorised: ["未授权", "Not authorised", "", "没有为这一单授权，也没有付款。", "Nothing was authorised for this order and nothing was paid."],
  authorised_unpaid: ["已授权未付款", "Authorised, not paid", "amber", "没有付款。为这一单做的授权还在。", "Nothing was paid. The allowance made for this order is still there."],
  unknown: ["付款未知", "Payment unknown", "amber", "没有收到回应，还不知道结果。先查原单，不要重新下单。", "There was no answer, so the result is not known yet. Look up this order first; do not order again."],
  confirmed: ["已确认", "Confirmed", "green", "付款已经写进区块。", "The payment is in a block."],
  refused: ["已拒绝", "Refused", "red", "没有付款，这一单也没有留下授权。", "Nothing was paid, and this order left no allowance."]};
const UNKNOWN_ABOUT = {authorisation: ["这一单还没有付款。授权交易已经发出，", "This order was not paid yet. The authorisation was sent."], payment: ["付款交易已经发出，", "The payment was sent."]};
const STOPPED = {over_loss_limit: ["超过你自己的损失限额。", "It was over your own loss limit."], loss_limit_unreadable: ["你的损失限额读不出来，或这一单的损失算不出。", "Your loss limit cannot be read, or the loss cannot be computed."],
  seller_loss_limit: ["超过卖家自己的损失限额。", "It was over the seller's own loss limit."], wallet_refused: ["你在模拟钱包里拒绝了签名。", "You refused to sign in the simulated wallet."],
  wallet_silent: ["模拟钱包里没有人确认。", "Nobody answered in the simulated wallet."], insufficient_balance: ["测试币余额不足。", "There are not enough test coins."],
  coin_paused: ["模拟 USDC 的发行方暂停了转账。", "The issuer of the simulated coin stopped transfers."], coin_blocked: ["有账户被模拟 USDC 的发行方冻结。", "The issuer of the simulated coin froze an account."],
  chain_refused: ["测试链没有接受交易，没有说明能识别的原因。", "The test chain did not take the transaction, for a reason that is not known here."], bad_price: ["卖家的报价没有通过价格核对。", "The seller's quote did not pass the check of the price."],
  no_gas: ["测试 ETH 不够付手续费。", "There is not enough test ETH for the fee of the chain."], expired: ["报价已过期。", "The quote is over."], reservation_over: ["预留已结束。", "The reservation is over."],
  unreachable: ["连不上卖家或测试链。", "The seller or the test chain could not be reached."], busy: ["卖家没有空位。", "The seller had no free place."], paused: ["卖家暂停了接单。", "The seller stopped taking orders."],
  interrupted: ["这一步是断开前开始的，已经停止，重连后不会自动继续。", "This step was begun before the connection was lost. It has stopped and does not go on by itself."],
  read_only: ["当时没有连上并核对过测试链。", "The test chain was not connected and checked at that moment."],
  listing_changed: ["卖家刚刚改了挂牌。", "The seller had just changed the listing."], price_changed: ["价格刚刚变了。", "The price had just changed."], bad_record: ["本机的订单记录已损坏。", "The record of this order on this computer is damaged."],
  records_unread: ["本机的订单文件夹读不了。", "A folder with the records of your orders cannot be read."], seller_changed: ["卖家的状态变了。", "The seller's state had changed."]};
// Two programs shared one wallet, see ui.js. The payment certainly did not happen, and the price had nothing to do with it.
const NOT_THE_PRICE = ["不是价格问题。", "The price was not the reason."];
for (const code in SHARED) STOPPED[code] = SHARED[code].map((words, i) => words + (i ? " " : "") + NOT_THE_PRICE[i]);
const AFTER_SHARED = ["等另一个程序做完，再由你重新下单。页面不会自动重付", "Let the other program finish, then order again yourself. The page never pays again on its own"];
const NEXT = {wait: ["等待，不用操作", "Wait. Nothing to do"], look: ["查询原单，不要重新下单", "Look up this order. Do not order again"], order_again: ["可以重新下单", "You can order again"],
  read: ["读取回答，不再付款", "Read the answer. Nothing more is paid"], decide: ["验收或拒收", "Accept or reject"], refund: ["可以全额退款", "You can take back all of it"], none: ["不用再做什么", "Nothing left to do"]};
const ENDS = {quote: ["报价到期", "The quote ends"], delivery: ["交付期限", "Delivery is due"], review: ["验收期结束", "The review ends"]};
const NOT_A_PAYMENT = ["授权不是付款。它只允许合约在你下单时取走这么多，自己不会扣钱。同一合约的下一单会用掉它，或改成新的金额。",
  "An allowance is not a payment. It only lets the contract take this much when you place an order, and takes nothing by itself. The next order with the same contract uses it or sets a new amount."];
const BY = {direct: ["直连", "direct"], market: ["市场", "market"]}, PAID_BY = {"": ["固定价", "fixed price"], nodes: ["固定价，绑定机器", "fixed price, bound to machines"], by_use: ["按量，旧规则", "by use, earlier rule"], staged: ["按量，分段确认", "by use, confirmed in steps"]};

// Both languages, one below the other. A screen reader is told which is which.
function both(parent, [chinese, english], cls) {
  const node = el("span", "two " + (cls || ""), null, parent);
  el("span", "", chinese, node);
  el("small", "dim", english, node).lang = "en";
  return node;
}
const inBoth = units => units == null ? ["未知", "unknown"] : [usd(units), "simulated USDC"];  // unknown is never zero
async function copyWhole(order, shown) {
  try { await navigator.clipboard.writeText(order); } catch {
    shown.textContent = order;  // to be marked by hand
    throw new Error("浏览器不允许复制。完整订单号已显示，请手动选取。");
  }
  toast("已复制完整订单号。");
}
function orderNumber(parent, order) {
  const row = el("span", "row", null, parent), shown = el("span", "num", brief(order), row);
  shown.title = order;
  button(row, "复制 Copy", "link", () => copyWhole(order, shown)).setAttribute("aria-label", "复制完整订单号 Copy the whole order number " + brief(order));
}

// What ends next, by this computer's clock. The program says how much is left; asked again a moment later, that is a little off,
// and the clock on the page must not jump because of it.
const endings = new Map();
function endOf(order, until) {
  const name = order + until.what + until.at, ends = Date.now() + 1000 * until.left_s, before = endings.get(name);
  if (before != null && Math.abs(before - ends) < 3000) return before;
  endings.set(name, ends);
  return ends;
}
const two = n => String(n).padStart(2, "0");
function countDown(node) {
  const left = Math.max(0, Math.ceil((Number(node.dataset.ends) - Date.now()) / 1000)), h = Math.floor(left / 3600), m = Math.floor(left % 3600 / 60), s = left % 60;
  const [chinese, english] = node.children, local = new Date(Number(node.dataset.ends)).toLocaleString("zh-CN", {hour12: false, month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit"});
  chinese.textContent = left ? "还剩 " + (h ? h + ":" + two(m) : m) + ":" + two(s) : "已经到期，正在等测试链";
  english.textContent = (left ? "left, until " : "over since ") + local;
}
if (typeof setInterval === "function") setInterval(() => document.querySelectorAll("[data-ends]").forEach(countDown), 1000);

// `parent` may be a place that stays while everything around it is drawn anew. The same place in the page keeps the same card: it is drawn anew only if something is different, and the keyboard stays in it.
function kept(parent, cls, facts, draw) {
  const old = [...parent.children].find(n => n.classList.contains(cls)), text = JSON.stringify(facts);
  if (old && old.dataset.facts === text) return old;
  const root = el("section", cls + " stack", null, null);
  root.dataset.facts = text;
  draw(root);
  if (!old) { parent.append(root); return root; }
  const at = old.contains(document.activeElement) ? [...old.querySelectorAll("button")].indexOf(document.activeElement) : -1;
  old.replaceWith(root);
  if (at >= 0) { const next = root.querySelectorAll("button")[at]; if (next) next.focus({preventScroll: true}); }
  return root;
}
function paymentCard(parent, payment) {
  if (!payment || !PAYMENT[payment.state]) return null;  // an earlier program says nothing about it
  const p = payment, until = p.until && ENDS[p.until.what] ? p.until : null, card = kept(parent, "payment", {...p, until: until && [until.what, until.at]}, root => {
    const [chinese, english, colour, meaning, inEnglish] = PAYMENT[p.state], top = el("div", "row", null, root);
    root.setAttribute("aria-label", "付款状态 Payment");
    root.dataset.state = p.state;
    const mark = pill("", colour);
    mark.append(chinese + " · ", el("span", "", english));
    mark.lastChild.lang = "en";
    top.append(mark);
    const why = p.state === "unknown" && UNKNOWN_ABOUT[p.about] || STOPPED[p.code] || ["", ""];
    both(root, [why[0] + meaning, (why[1] && why[1] + " ") + inEnglish]);
    const facts = el("dl", "facts", null, root), fact = (name, value, cls) => {
      const box = el("div", cls, null, facts);
      both(el("dt", "", null, box), name);
      const room = el("dd", "num", null, box);
      if (typeof value === "function") value(room); else both(room, value);
    };
    fact(["订单号", "Order"], room => p.order ? orderNumber(room, p.order) : both(room, ["还没有", "none yet"]));
    fact(p.final || p.charged == null || p.charged === "0" ? ["实扣", "Really taken"] : ["实扣，还没有结清", "Really taken, not final"], inBoth(p.charged), "main");
    fact(["授权余额", "Allowance left"], inBoth(p.allowance));
    fact(["这一单最多", "At most, this order"], inBoth(p.asked));
    fact(["下一步", "Next step"], p.next === "order_again" && SHARED[p.code] ? AFTER_SHARED : NEXT[p.next] || NEXT.look);
    fact(until ? ENDS[until.what] : ["期限", "Time limit"], until ? room => { both(room, ["", ""]).dataset.ends = ""; } : ["没有", "none"]);
    if (p.allowance != null && BigInt(p.allowance) > 0n) both(root, NOT_A_PAYMENT, "small");
  });
  const clock = until && card.querySelector("[data-ends]");
  if (clock) { clock.dataset.ends = endOf(p.order, until); countDown(clock); }
  return card;
}
// A new order was refused because of an earlier one. That one is named, and the button only looks at it.
const LOOK = "查询原单 Look up this order";
function originalOrder(parent, error) {
  return kept(parent, "original", [error.code, error.order], root => {
    root.classList.add("payment");
    root.setAttribute("role", "alert");
    both(root, [error.message, "No new order was made and nothing was paid now. An earlier order comes first."]);
    const row = el("div", "row", null, root);
    orderNumber(row, error.order);
    button(row, LOOK, "do", () => findOrder(error.order));
  });
}
// Another program or folder is in the way and something has to be done outside this page. That stays to be read, unlike a short message.
function stopped(parent, error) {
  return kept(parent, "original", [error.code, error.message], root => {
    root.classList.add("payment");
    root.setAttribute("role", "alert");
    both(root, [error.message, ALSO[error.code]]);
  });
}
const contractName = name => {
  const [, way, kind] = /^(direct|market)_?(.*)$/.exec(name) || [];
  return way && PAID_BY[kind] ? [BY[way][0] + "，" + PAID_BY[kind][0], BY[way][1] + ", " + PAID_BY[kind][1]] : [name, name];
};
// Above the list: what a contract may still take, whichever order it was made for. null: the chain cannot be asked.
function allowanceNote(parent, allowances) {
  if (allowances === null) return kept(parent, "allowances", null, root => { both(root, ["授权余额未知：暂时读不到测试链。", "Allowances unknown: the test chain cannot be read now."]); });
  if (!allowances || !allowances.length) { for (const old of [...parent.children]) if (old.classList.contains("allowances")) old.remove(); return null; }
  return kept(parent, "allowances", allowances, root => {
    both(el("h3", "", null, root), ["还有没用掉的授权", "An allowance is left"]);
    const list = el("ul", "", null, root);
    for (const a of allowances) {
      const line = el("li", "row", null, list);
      both(line, inBoth(a.amount), "num");
      both(line, contractName(a.contract));
      if (a.order) orderNumber(line, a.order);
      if (a.at) both(line, [moment(a.at), "made at this time"]);
    }
    both(root, NOT_A_PAYMENT, "small");
  });
}
