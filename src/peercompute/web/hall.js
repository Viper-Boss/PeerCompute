"use strict";
const STATES = {available:["可开工","green"], busy:["槽位已满","amber"], full:["订单已满","amber"], paused:["已暂停",""],
  unreachable:["连不上","red"], "capacity unknown":["容量未知",""], "differs from listing":["与挂牌不符","red"]};
const DONE = {None:["未入账","amber"], Funded:["已锁款，待交付","amber"], Delivered:["已交付，待你决定","green"], Settled:["已验收付款",""],
  Rejected:["已拒收",""], Refunded:["已全额退款",""], unknown:["状态未知","red"], unusable:["记录不可用","red"], unpaid:["没有付款",""]};
let rows = [], draft = null, quoteTimer = null, open = new Set();

// -- market -----------------------------------------------------------------------------------------
async function loadMarket() {
  $("found").textContent = "正在询问卖家…";
  try {
    rows = (await api("market")).rows;
  } catch (error) { $("found").textContent = "没有取到挂牌。"; throw error; }
  showMarket();
}
function priceSource(p) {
  if (!p || p.mode === "fixed") return "卖家挂牌的固定价";
  const push = p.demand_bps ? "，供需调整 " + (p.demand_bps > 0 ? "+" : "") + p.demand_bps / 100 + "%" : "，供需无调整";
  if (p.mode === "anchor") return "卖家锚价 " + usd(p.base) + push;
  return p.base == null ? "市场成交不足，暂无自动价" : "市场成交中位价 " + usd(p.base) + push;
}
function showMarket() {
  const limitText = $("f-budget").value.trim(), limit = limitText ? units(limitText) : null;
  $("f-budget").setAttribute("aria-invalid", String(Boolean(limitText && !limit)));
  const model = $("f-model").value.trim().toLowerCase(), sort = $("f-sort").value;
  const found = rows.filter(r => r.terms.model.toLowerCase().includes(model) && (!limit || BigInt(r.price) <= BigInt(limit))
    && (!$("f-free").checked || r.state === "available"));
  if (sort === "price") found.sort((a, b) => BigInt(a.price) < BigInt(b.price) ? -1 : 1);
  if (sort === "score") found.sort((a, b) => (b.new ? -1 : b.score) - (a.new ? -1 : a.score));
  $("found").textContent = limitText && !limit ? "预算格式不对，例如 0.3，最多 6 位小数。" : "符合条件 " + found.length + " 家，共 " + rows.length + " 家";
  const box = $("offers");
  box.replaceChildren();
  for (const r of found) {
    const card = el("article", "panel offer", null, box), top = el("div", "row spread", null, card);
    el("h3", "said", r.terms.model, top);
    top.append(pill(...(STATES[r.state] || ["状态未知", ""])));
    el("div", "big num", usd(r.price), card);
    pairs(card, [
      ["卖家", r.name + " · " + brief(r.seller), "said"],
      ["价格来源", priceSource(r.pricing)],
      ["评分", r.new ? "暂无成交" : r.score.toFixed(1) + " / 100"],
      ["卖家身份", !r.verified ? "无认证" : r.identity_mode === "verified" ? "World ID 已验证" : "模拟认证"],
      ["拒收／退款", r.rejections + " ／ " + r.refunds],
      ["名额", r.load.slots ? "占用 " + (r.load.running + (r.load.reserved || 0)) + " / " + r.load.slots + "（卖家自报）" : "未知"],
      ["输入／输出上限", r.terms.max_prompt_chars + " 字符 ／ " + r.terms.max_output_tokens + " token"]]);
    const get = button(card, "获取报价（免费）", "do", () => getQuote(r));
    get.disabled = r.state !== "available";
  }
  if (!found.length) note(box, rows.length ? "没有符合条件的挂牌。可以放宽预算，或取消“只看现在能开工的”。" : "市场上还没有挂牌。", "wide");
}

// -- one quote, up to the payment -------------------------------------------------------------------
async function getQuote(r) {
  const typed = $("f-budget").value.trim(), budget = typed ? units(typed) : r.price;
  if (!budget) throw new Error("请先把预算改成正确的数字，例如 0.3。");
  if (draft) await dropQuote(true);
  draft = await api("quotes", {listing: r.node, revision: r.revision, budget});
  showQuote();
  $("quote").scrollIntoView({behavior: "smooth", block: "start"});
}
async function dropQuote(silent) {
  const old = draft;
  draft = null;
  clearInterval(quoteTimer);
  $("quote").replaceChildren();
  if (!old) return;
  try {
    await api("quotes/" + old.id + "/cancel", {});
  } catch (error) { if (error.code !== "no_draft") throw error; }
  if (!silent) toast("已取消。没有锁款，没有链上交易，也没有费用。");
}
function showQuote() {
  clearInterval(quoteTimer);
  const root = $("quote"), d = draft, reserved = d.state === "reserved", started = Date.now();
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box);
  el("h2", "said", "报价明细 · " + d.model, top);
  const timer = el("span", "pill amber num", "", top), split = el("div", "split", null, box);
  timer.setAttribute("role", "timer");
  const left = el("div", "stack", null, split), right = el("div", "stack", null, split);
  el("small", "dim", "你一共支付", left);
  el("div", "big num", usd(d.price), left);
  pairs(left, [
    ["价格来源", priceSource(d.pricing)],
    ["价格上下限", d.pricing.floor ? usd(d.pricing.floor) + " 至 " + usd(d.pricing.cap) : null],
    ["计价区块", d.price_block],
    ["你的预算", usd(d.budget)],
    ["卖家", brief(d.seller) + "，挂牌第 " + d.revision + " 版"],
    ["名额", reserved ? "已为你预留" : "尚未预留"],
    ["交付期限", "付款后 " + span(d.delivery_window)],
    ["验收期", "交付后 " + span(d.review_window)]]);
  const r = d.if_rejected;
  el("h3", "", "这笔钱最后去哪里", right);
  table(right, [{name: "结果"}, {name: "退给你", right: true}, {name: "卖家净得", right: true}, {name: "维护费 1%", right: true}], [
    ["验收", "0", money(d.seller_net), money(d.fee)],
    ["交付后拒收", money(r.back_to_you), money(r.seller_net), money(r.maintenance_fee)],
    ["逾期未交付，退款", money(d.price), "0", "0"]]);
  note(right, "付款前取消不花钱，也没有链上交易。付款后不能随意取消，交付后拒收只退回一半。");
  if (!reserved) {
    const row = el("div", "row", null, box);
    button(row, "预留名额（还不付款）", "do", async () => { draft = await api("quotes/" + d.id + "/reserve", {}); showQuote(); });
    button(row, "取消", "plain", () => dropQuote());
  } else {
    const form = el("div", "stack", null, box);
    const label = el("label", "", "你的问题（最多 " + d.max_prompt_chars + " 字符）", form), prompt = el("textarea", "", null, label);
    prompt.id = "prompt";
    const small = el("div", "fields", null, form);
    const size = el("input", "", null, el("label", "", "最多输出 token（上限 " + d.max_output_tokens + "）", small));
    size.type = "number"; size.min = 1; size.max = d.max_output_tokens; size.value = Math.min(256, d.max_output_tokens);
    const row = el("div", "row", null, form);
    button(row, "核对并锁款 " + usd(d.price), "do", async () => {
      const text = prompt.value, most = Number(size.value);
      if (!text.trim()) throw new Error("请先填写问题。");
      if ([...text].length > d.max_prompt_chars) throw new Error("问题太长了。");
      if (!Number.isInteger(most) || most < 1 || most > d.max_output_tokens) throw new Error("输出上限不正确。");
      const yes = await ask({title: "确认锁款", yes: "确认锁款 " + usd(d.price),
        lines: [["锁定金额", usd(d.price)], ["其中维护费", usd(d.fee)], ["卖家", brief(d.seller)], ["模型", d.model, "said"]],
        warn: "锁款后不能随意取消。卖家逾期未交付，你可以全额退款。交付后拒收，退回 " + usd(r.back_to_you) + "。",
        agree: "我已核对金额和卖家，同意把测试币锁进合约。"});
      if (!yes) return;
      const paid = await api("quotes/" + d.id + "/pay", {amount: d.price, prompt: text, max_tokens: most, agreed: true});
      clearInterval(quoteTimer);
      draft = null;
      root.replaceChildren();
      open.add(paid.order);
      await show("orders");
    });
    button(row, "取消（不付款）", "plain", () => dropQuote());
  }
  const tick = () => {
    const gone = (Date.now() - started) / 1000, ends = Math.min(d.expires_in, reserved ? d.held_for : Infinity) - gone;
    timer.textContent = ends > 0 ? (reserved ? "名额保留 " : "报价有效 ") + Math.ceil(ends) + " 秒" : "已过期，请重新获取报价";
    if (ends <= 0) {
      clearInterval(quoteTimer);
      box.querySelectorAll("button.do").forEach(b => { b.disabled = true; });
      note(box, "报价或预留已过期，没有付款。请取消后重新获取报价。", "amber");
    }
  };
  tick();
  if (!timer.textContent.startsWith("已过期")) quoteTimer = setInterval(tick, 500);
}

// -- orders -----------------------------------------------------------------------------------------
const PHASES = {paying: "正在提交付款，请勿重复下单。", working: "正在等卖家返回结果。可以关闭页面，稍后再取回。"};
let orderTimer = null, lastOrders = "";
async function loadOrders(force) {
  clearTimeout(orderTimer);
  const said = await api("orders"), text = JSON.stringify(said.orders.map(o =>
    ({...o, deliver_in: o.deliver_in && Math.ceil(o.deliver_in / 20), review_in: o.review_in && Math.ceil(o.review_in / 20)})));
  if (force || text !== lastOrders) showOrders(said);
  lastOrders = text;
  if (!$("orders").hidden) orderTimer = setTimeout(() => loadOrders().catch(e => toast(e.message, true)),
    said.orders.some(o => PHASES[o.phase]) ? 1500 : 6000);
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
  toast(said.already ? "这一单之前已经处理过，没有重复扣款。" : "已完成：" + DONE[said.state][0]);
  await Promise.all([loadOrders(true), loadState()]);
}
function showOrders({orders, total}) {
  const root = $("orders");
  root.replaceChildren();
  if (!orders.length) note(root, "还没有订单。在“找算力”里选择卖家并获取报价。");
  for (const o of orders) {
    const card = el("article", "panel stack", null, root), top = el("div", "row spread", null, card);
    card.id = "order-" + o.order;
    el("h3", "said", o.model || "订单 " + brief(o.order), top);
    top.append(pill(...(o.phase === "paying" ? ["正在付款", "amber"] : DONE[o.state] || DONE.unknown)));
    if (o.state === "unusable") { note(card, o.trouble, "red"); continue; }
    const finished = {Settled: "confirm", Rejected: "reject", Refunded: "refund"}[o.state], out = finished && o.outcomes[finished];
    pairs(card, [["金额", usd(o.amount)], ["卖家", brief(o.seller)], ["订单号", brief(o.order)], ["方式", o.way === "direct" ? "直连，零维护费" : null],
      ["交付期限还剩", o.state === "Funded" ? (o.deliver_in ? span(o.deliver_in) : "已过期") : null],
      ["验收期还剩", o.state === "Delivered" ? (o.review_in ? span(o.review_in) : "已结束，不能再拒收") : null],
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
      });
      if (open.has(o.order)) reveal().catch(e => toast(e.message, true));
    } else if (o.actions.includes("fetch")) {
      button(row, "取回结果（不再付款）", "do", async () => { await api("orders/" + o.order + "/fetch", {}); open.add(o.order); await loadOrders(true); });
    }
    if (o.actions.includes("confirm")) button(row, "验收并付款", "do", () => act(o, "confirm"));
    if (o.actions.includes("reject")) button(row, "拒收（退回一半）", "danger", () => act(o, "reject"));
    if (o.actions.includes("refund")) button(row, "全额退款", "do", () => act(o, "refund"));
  }
  if (total > orders.length) note(root, "只显示最近 " + orders.length + " 单，共 " + total + " 单。其余可用命令行 buyer orders 查看。");
}

// -- the page ---------------------------------------------------------------------------------------
async function loadState() {
  const said = await api("state");
  $("who").textContent = "余额 " + usd(said.balance) + " · 我的测试地址 " + brief(said.address);
  return said;
}
async function show(name) {
  $("toast").hidden = true;
  for (const tab of ["market", "orders", "fees"]) {
    $(tab).hidden = tab !== name;
    $("tab-" + tab).setAttribute("aria-selected", String(tab === name));
  }
  clearTimeout(orderTimer);
  await Promise.all([loadState(), {market: async () => rows.length ? showMarket() : loadMarket(), orders: () => loadOrders(true), fees: loadFees}[name]()]);
}
$("limits").textContent = LIMITS;
for (const tab of ["market", "orders", "fees"]) $("tab-" + tab).addEventListener("click", () => show(tab).catch(e => toast(e.message, true)));
for (const id of ["f-model", "f-budget", "f-sort", "f-free"]) $(id).addEventListener("input", showMarket);
button($("again"), "刷新挂牌", "plain", loadMarket);
show("market").then(async () => {
  const kept = (await loadState()).drafts.find(d => d.state === "reserved" || d.state === "quoted");
  if (kept && !draft) { draft = kept; showQuote(); }
}).catch(e => toast(e.message, true));
