"use strict";
// The buyer's own orders: what waits for a decision, how far each one is, and the way to an objection.
const PHASES = {paying: "正在提交付款，请勿重复下单。", working: "正在等卖家返回结果。可以关闭页面，稍后再取回。"};
const ENDED = ["Settled", "Rejected", "Refunded", "unpaid"];
const GROUPS = {all: ["全部", () => true], decide: ["等你决定", o => o.state === "Delivered"],
  running: ["进行中", o => !ENDED.includes(o.state) && o.state !== "Delivered"], ended: ["已结束", o => ENDED.includes(o.state)]};
let orderTimer = null, lastOrders = "", group = "all", unfolded = new Set(), folded = new Set();
async function loadOrders(force) {
  clearTimeout(orderTimer);
  const root = $("orders");
  let pace = 6000;
  try {
    ghosts(root);
    const [said, streams] = await Promise.all([api("orders"), api("streams").catch(() => null)]), text = JSON.stringify([streams && streams.used, said.orders.map(o =>
      ({...o, deliver_in: o.deliver_in && Math.ceil(o.deliver_in / 20), review_in: o.review_in && Math.ceil(o.review_in / 20)}))]);
    recovered(root);
    if (force || text !== lastOrders) redraw(root, () => showOrders(said, streams));
    lastOrders = text;
    if (said.orders.some(o => PHASES[o.phase])) pace = 1500;
  } catch (error) {
    failed(root, error, () => loadOrders(true));
  } finally {
    if (!root.hidden) orderTimer = setTimeout(() => loadOrders(), pace);
  }
}
async function showCase(o, root) {
  const c = await api("orders/" + o.order + "/dispute");
  openCases.add(o.order);
  root.className = "why stack";
  root.replaceChildren();
  const top = el("div", "row spread", null, root), has = kind => c.entries.some(e => e.entry === kind);
  el("h3", "", "争议演练", top);
  top.append(pill(...STATUS[c.status]));
  const original = {paid: "买家锁款", delivered: "卖家交付", rejected: "买家拒收"};
  table(root, [{name: "登记"}, {name: "谁"}, {name: "链上位置"}], [
    ...c.original_events.map(e => [original[e.event], "原订单", "区块 " + e.block + " · " + e.index]),
    ...c.entries.map(e => [ENTRIES[e.entry] + (e.position ? "：" + {"against the rejection": "支持申诉", "for the rejection": "支持拒收", unclear: "无法判断", "taken back": "撤回"}[e.position] : ""),
      {buyer: "你", seller: "卖家", "trusted reviewer": "你信任的复核方", "unknown reviewer": "其他复核方，不采信"}[e.by], "区块 " + e.event.block + " · " + e.event.index])]);
  if (c.use) pairs(root, [["卖家上报", c.use.reported[1] + " 字符"], ["你已确认", c.use.confirmed[1] + " 字符"], ["你结算时认可", c.use.counted_by_buyer ? c.use.counted_by_buyer[1] + " 字符" : null]]);
  if (c.review_by && ["appealed", "answered"].includes(c.status)) el("p", "small dim", "说明和复核的截止时间：" + moment(c.review_by), root);
  note(root, "登记只公开订单号、类型和摘要，正文留在各自电脑里。这里不判定谁有错，也不改变已经分配的款项。" + (c.use ? "按量订单的拒收一旦更正，就不再影响卖家评分，历史记录仍保留。" : ""));
  const row = el("div", "row", null, root), enter = async (entry, words) => {
    const said = await ask({...words, lines: [["订单号", brief(o.order)], ["款项", "不变"]], extra: o.answer === "ready" ? "把收到的结果一起存进本机文件，便于以后交给复核方" : null});
    if (!said) return;
    const done = await api("orders/" + o.order + "/dispute", {entry, text: said.text, with_answer: said.extra, agreed: true});
    toast(done.already ? "之前已经登记过，没有重复登记。" : "已登记。正文只保存在本机。");
    await showCase(o, root);
  };
  if (c.review_by >= c.as_of && !has("answer") && !has("appeal-withdrawal") && !has("rejection-withdrawal"))
    button(row, "登记我的说明", "plain", () => enter("answer", {title: "回应卖家的申诉", write: "你的说明（只留在本机）", yes: "登记说明", agree: "公开这次登记的摘要。", warn: "每单只能登记一次。不回应也不等于承认。"}));
  if (!has("rejection-withdrawal"))
    button(row, "更正：我拒收错了", "danger", () => enter("rejection-withdrawal", {title: "更正拒收", write: "更正原因（只留在本机）", yes: "确认更正", danger: true, agree: "我确认当时的拒收是误操作。",
      warn: "更正不能撤回，款项也不会重新分配。原来的拒收记录会保留。"}));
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
  const said = await api("orders/" + o.order + "/" + action, {amount: o.amount, agreed: true, without_answer: missing});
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
  const written = v.counted ? v.counted.output + " 字符" : null, list = [step("锁款", v.state === "None" ? "ahead" : "done", usd(v.cap))];
  list.push(step("边写边收", open ? late ? "bad" : "now" : v.state === "Refunded" ? "bad" : v.state === "None" ? "ahead" : "done", late ? "卖家逾期" : written));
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
function buyerFigures(root, orders, total, streams) {
  const sum = (list, of) => list.reduce((n, o) => n + BigInt(of(o)), 0n), decide = orders.filter(GROUPS.decide[1]), used = streams && streams.used;
  const kept = orders.filter(o => ["Funded", "Delivered"].includes(o.state)), way = {Settled: "confirm", Rejected: "reject"}, gone = orders.filter(o => way[o.state]);
  const soonest = decide.reduce((least, o) => least == null || o.review_in < least ? o.review_in : least, null), known = total <= orders.length;
  const box = tiles(root, [
    ["等你决定", String(decide.length), decide.length ? "最早的还剩 " + span(soonest) + "，过后卖家可自行收款" : "没有要处理的固定价订单"],
    ["固定价锁定中", money(sum(kept, o => o.amount)), COIN + "，" + kept.length + " 单"],
    ["按量最多还会花", used ? money(used.held) : "未知", used ? COIN + (BigInt(used.held) ? "，未结订单" : "，没有未结订单") : "暂时读不到"],
    ["已付出", used || !gone.length ? money(sum(gone, o => BigInt(o.amount) - BigInt(o.outcomes[way[o.state]].back)) + BigInt(used ? used.spent : 0)) : "未知", COIN + (known ? "，已扣除退款" : "，固定价只计最近 " + orders.length + " 单")]]);
  box.id = "o-figures";
  if (used && BigInt(used.held)) button(box.children[2], "去看或停止", "link", () => show("streams"));
}
function showOrders({orders, total}, streams) {
  const root = $("orders");
  root.replaceChildren();
  const top = el("div", "panel stack", null, root);
  el("h2", "", "我的订单", top);
  buyerFigures(top, orders, total, streams);
  if (!orders.length) {
    const none = el("div", "empty", null, top);
    el("p", "", "还没有固定价订单。下单前不付款，每一步都会先问你。", none);
    button(none, "去找算力", "do", () => show("market"));
    return;
  }
  const bar = el("div", "row", null, top);
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", "只看");
  for (const [name, [text, fits]] of Object.entries(GROUPS)) {
    const pick = button(bar, text + " " + orders.filter(fits).length, "chip", () => { group = name; redraw(root, () => showOrders({orders, total}, streams)); });
    pick.id = "o-" + name;
    pick.setAttribute("aria-pressed", String(group === name));
  }
  const shown = orders.filter(GROUPS[group][1]);
  if (!shown.length) el("p", "empty", "这一类现在没有订单。", root);
  for (const o of shown) showOrder(root, o, o === shown[0]);
  if (total > orders.length) note(root, "只显示最近 " + orders.length + " 单，共 " + total + " 单。其余可用命令行 buyer orders 查看。");
}
function showOrder(root, o, first) {
  const card = el("article", "panel stack", null, root), top = el("div", "row spread", null, card), name = o.model || "订单 " + brief(o.order);
  card.id = "order-" + o.order;
  el("h3", "said", name, top);
  const side = el("div", "row", null, top);
  side.append(pill(...(o.phase === "paying" ? ["正在付款", "amber"] : DONE[o.state] || DONE.unknown)));
  if (o.state === "unusable") { note(card, o.trouble, "red"); return; }
  // An order that is over takes one line, except the latest one or if it was opened.
  const over = ENDED.includes(o.state) && !PHASES[o.phase], closed = over && (first ? folded.has(o.order) : !unfolded.has(o.order));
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
  pairs(card, [["金额", usd(o.amount)], ["卖家", brief(o.seller)], ["订单号", brief(o.order)], ["替换原单", o.instead_of && brief(o.instead_of)], ["方式", o.way === "direct" ? "直连，零维护费" : null],
    ["退给你", out && usd(out.back)], ["卖家净得", out && usd(out.seller)], ["维护费", out && usd(out.fee)]]);
  if (PHASES[o.phase]) note(card, PHASES[o.phase]);
  else if (o.trouble) note(card, o.trouble, "amber");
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
  if (["None", "unpaid", "Refunded", "Rejected", "Settled"].includes(o.state) && !PHASES[o.phase]) button(row, "换个卖家", "plain", () => startSwitch(o));
  else if (o.state === "Funded") note(card, "这一单还没有结束。在它结束之前，只查询原单，不会再次付款，也不会把问题发给别的卖家。");
  if (o.actions.includes("refund")) button(row, "全额退款", "do", () => act(o, "refund"));
  if (o.state === "Rejected") {
    const box = el("div", "", null, card), shut = () => { openCases.delete(o.order); box.className = ""; box.replaceChildren(); };
    button(track.end, "争议与更正", "plain", () => openCases.has(o.order) ? shut() : showCase(o, box));
    if (openCases.has(o.order)) showCase(o, box).catch(e => toast(e.message, true));
  }
}
