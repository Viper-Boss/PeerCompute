"use strict";
const STATES = {available:["可开工","green"], busy:["槽位已满","amber"], full:["订单已满","amber"], paused:["已暂停",""],
  unreachable:["连不上","red"], "capacity unknown":["容量未知",""], "differs from listing":["与挂牌不符","red"],
  "cut off":["模拟断网，联系不上","red"], unconfirmed:["未确认，不接新单","amber"]};
const DONE = {None:["未入账","amber"], Funded:["已锁款，待交付","amber"], Delivered:["已交付，待你决定","green"], Settled:["已结算",""],
  Rejected:["已拒收",""], Refunded:["已全额退款",""], unknown:["待核实","amber"], unusable:["记录不可用","red"], unpaid:["没有付款",""]};
let rows = [], picked = null, draft = null, quoteTimer = null, open = new Set(), openCases = new Set(), openWhy = new Set();
let replacing = null;  // the ended order whose question may go to another seller

// -- market -----------------------------------------------------------------------------------------
const NOT_READY = {stale:"状态已超过 15 秒没有更新", unchecked:"没有询问过这个卖家", "capacity unknown":"卖家没有报告容量"};
// Why the simulated passing on of listings allows no new order.
const NOT_CONFIRMED = {"cut off":"模拟断网，联系不上这个网段", "no statement":"还没有收到有效声明", old:"声明超过 15 秒没有更新", expired:"声明已过期",
  withdrawn:"卖家声明已撤下", "not listed":"声明与测试链上的挂牌不一致", unconfirmed:"卖家无法确认空位", contradictory:"卖家的声明互相矛盾", unreachable:"连不上卖家"};
const REFUSED = {expired:"过期", "older than known":"比已知的旧", "bad signature":"签名不对", contradictory:"互相矛盾", "from the future":"时间不对", "valid for too long":"有效期过长",
  "does not fit together":"内容不符", "another market":"属于别的市场", "no room":"超出容量", unreadable:"无法识别"};
const AHEAD = {certified:"有有效的自愿认证", measured:"有实测时延", score:"评分更高", price:"价格更低", tie:"条件相同，按固定顺序排列"};
const FINDINGS = {no_history:"没有成交记录，47.5 是中性起始分，不是好评", little_history:"成交太少，评分还不可靠",
  linked:"有买家与卖家反向买卖过，或收过卖家的转账。这些成交不加分，但不代表作弊",
  concentrated:"近一周成交集中在一个地址，值得复核", reciprocal:"近一周与多个地址互相买卖，值得复核",
  rejections:"有拒收记录。拒收由买家单方面决定，不能证明卖家有错", above_capacity:"独立计量显示产出多次超过保守产能，评分已下调",
  contradicted:"有计量声明互相矛盾，矛盾的小时不计入", corrected:"计量方更正过自己的声明，评分已重算", rejection_corrected:"有按量订单的拒收已经更正，不再计入评分，记录仍保留"};
const REASONS = {"wrong benchmark":"基准速度用错", "output counted twice":"重复计量", "cached output counted":"误计缓存结果",
  "wrong pool":"设备池认错", "other mistake":"其他错误", "the measurement is wrong":"认为计量有误",
  "other hardware or pool":"认为硬件或设备池不符", "the answer was as agreed":"认为已按约定交付", other:"其他"};
const LINKED = {"bought from this customer":"卖家也向对方买过", "sent this customer coins":"卖家给对方转过测试币"};
const INDEPENDENT = {independent:"已更正，恢复加分", "not independent":"维持不加分", "reviewers disagree":"复核意见不一，不恢复"};
let asking = 0;
async function loadMarket(fresh = true) {
  const limitText = $("f-budget").value.trim(), waitText = $("f-wait").value.trim(), limit = limitText ? units(limitText) : null;
  const wait = /^[1-9]\d{0,4}$/.test(waitText) && Number(waitText) <= 86400 ? Number(waitText) : null, mine = ++asking;
  $("f-budget").setAttribute("aria-invalid", String(Boolean(limitText && !limit)));
  $("f-wait").setAttribute("aria-invalid", String(Boolean(waitText && !wait)));
  if (limitText && !limit || waitText && !wait) {
    picked = null; rows = [];
    showMarket();
    $("found").textContent = limitText && !limit ? "预算格式不对，例如 0.3，最多 6 位小数。" : "最长等待请填整秒数，1 至 86400。";
    return;
  }
  $("found").textContent = "正在询问卖家…";
  if (!rows.length) showWaiting();
  try {
    const said = await api("pick", {model: $("f-model").value.trim(), budget: limit, max_seconds: wait,
      allow_unmeasured: $("f-unmeasured").checked, prefer_certified: $("f-verified").checked, instead_of: replacing && replacing.order, fresh});
    if (mine !== asking) return;  // the wish has changed meanwhile
    picked = said;
    rows = said.rows;
  } catch (error) { if (mine === asking) { $("found").textContent = "没有取到挂牌。"; if (!rows.length) showFailed(error); } throw error; }
  showMarket();
}
let typing = null;
function wishChanged() {
  clearTimeout(typing);
  typing = setTimeout(() => loadMarket(false).catch(e => toast(e.message, true)), 250);
}
function priceSource(p) {
  if (!p || p.mode === "fixed") return "卖家挂牌的固定价";
  const push = p.demand_bps ? "，供需调整 " + (p.demand_bps > 0 ? "+" : "") + p.demand_bps / 100 + "%" : "，供需无调整";
  if (p.mode === "anchor") return "卖家锚价 " + usd(p.base) + push;
  const why = NO_MARKET[p.status] || "行情不可用";
  if (p.source === "fallback") return why + "，暂用卖家自定的备用价 " + usd(p.base);
  return p.base == null ? why + "，暂无自动价" : "市场参考价 " + usd(p.base) + push;
}
// What stands behind a price that follows the market, and how old that is.
function marketLines(p) {
  const s = p && p.sample;
  if (!s) return [["定价方式", p && p.mode === "anchor" ? "上下浮动，" + usd(p.floor) + " 至 " + usd(p.cap) : "固定价"]];
  return [["定价方式", "跟随市价" + (p.rule === 2 ? "，加强保护" : "") + "，" + usd(p.floor) + " 至 " + usd(p.cap)],
    ["行情样本", s.orders ? s.sellers + " 个卖家、" + s.buyers + " 个买家、" + s.orders + " 单" : "没有"],
    ["最近一笔成交", s.newest ? moment(s.newest) : null], ["行情截至", moment(p.as_of) + "，每小时更新"],
    ["正在跟上市价", p.source === "market" && p.seen !== p.base ? "成交中位价已到 " + usd(p.seen) + "，涨跌有限速" : null]];
}
function timeSource(t) {
  if (!t) return "未实测，不等于零";
  return "约 " + span(t.seconds) + (t.kind === "median" ? "（卖家自报中位数，至少 " + t.samples_at_least + " 个样本）" : "（卖家自报估算，偏慢值）");
}
function lastHeard(k) {
  if (!k || !k.at) return "";
  return "。最后声明于 " + moment(k.at).split(" ").pop() + "，" + (k.free == null ? "空位未知" : "当时空位 " + k.free + " / " + k.seats + "，不作为现在的空位");
}
function sourceOf(r) {
  const k = r.relay, chain = "测试链挂牌第 " + r.revision + " 版";
  if (!k) return chain + "，本机直接询问卖家";
  return chain + (k.source === "direct" ? "，直接询问卖家（没有签名声明）" : k.relayed ? "，声明经网段 A → B 转来（模拟）" : "，声明来自同一网段（模拟）");
}
// What is known about seats and pace: each time the figure, whose it is, and a word more.
function facts(r) {
  const k = r.relay && r.relay.source === "statement" ? r.relay : null, l = r.load, f = r.fleet, m = r.measured, s = r.streaming;
  const free = k ? k.free : f ? f.free : l.slots ? Math.max(0, l.slots - l.running - (l.reserved || 0)) : null, seats = k ? k.seats : f ? f.seats : l.slots;
  const within = k ? k.free_within_s : f ? f.free_within_s : l.free_within_s, from = k ? ["statement"] : ["seller"];
  if (f && f.simulated) from.push("simulated");
  const made = r.terms.backend === "simulated" ? ["simulated"] : [], pace = (mine, sold) =>
    mine != null ? [mine, timed(m.simulated), (m.simulated ? "模拟后端，本机计时 " : "本机 ") + m.answers + " 次" + (m.answers < 20 ? "，满 20 次才有 P95" : "")]
      : sold != null ? [sold, ["seller", ...made], "近一天，至少 " + s.samples_at_least + " 次"] : [null];
  const first = pace(m && firstChar(m), s && firstChar(s));
  const a = (m && m.first_ms_p50 != null ? m : s) || {}, b = (m && m.chars_per_s_p50 != null ? m : s) || {};  // the buyer's own figures before the seller's
  let flow = pace(m && flowOf(m), s && flowOf(s));
  if (flow[0] == null && l.request_output_tokens_per_s_p50) flow = [l.request_output_tokens_per_s_p50 + " token/秒", ["seller", ...made], "上一分钟，至少 " + l.samples_at_least + " 次"];
  return {at: k ? k.at : r.observed_at, free, seats, within, from, made, first, flow, ms: a.first_ms_p50, ms95: a.first_ms_p95, speed: b.chars_per_s_p50, speed5: b.chars_per_s_p5};
}
// Where a listing comes from, how old that is, and what is known.
function knownLines(r) {
  const x = facts(r);
  return [["挂牌来源", sourceOf(r)], ["更新时间", since(x.at, 15)], ["空位", figure(x.free == null ? null : x.free + " / " + x.seats, x.from)],
    ["排队估时", figure(wait(x.free, x.within), x.from)], ...queueLines(r.queue, x.made), ["首字延迟", figure(...x.first)], ["吞吐量", figure(...x.flow)], ...paceLine(r.pace), ...seatLines(r.fleet, true)];
}
function queueLines(q, made) {
  if (!q) return [];
  const from = ["seller", ...(q.simulated && !made.length ? ["simulated"] : made)], p = q.past;
  return [["开工预测", figure(startLine(q), from, "不是排位，也没有替你占位")],
    ["近一天等待", p ? figure(waitsLine(p, from.includes("simulated")), from, "至少 " + p.samples_at_least + " 次") : figure(null, [], "不足 20 次，或还没过整点")]];
}
// The buyer's own answers against what the seller says of the same day. A hint for this buyer, nothing more.
function paceLine(c) {
  if (!c || c.why === "no claim") return [];
  const said = c.status === "slower than said" ? "异常：多个时段的吞吐量低于卖家自报" : c.status === "as said" ? "与卖家自报相符"
    : c.why === "one slow window only" ? "证据不足：只有一个时段偏慢" : "证据不足：同一时段的样本太少";
  const late = c.waiting ? "首字偏慢，多为排队或换模型，不算产能异常。" : "";
  return [["产能核对", figure(said, [], late + "本机 " + c.answers + " 次，按 6 小时时段比较。原因未知，不影响评分")]];
}
function whyNot(c) {
  if (c.check === "model") return "模型不符：" + c.have;
  if (c.check === "budget") return c.have == null ? "暂无可确认的价格" : "超出预算：" + usd(c.have) + "，上限 " + usd(c.want);
  if (c.check === "available") return NOT_READY[c.have] || (STATES[c.have] || ["状态未知"])[0];
  if (c.check === "time") return c.have == null ? "没有实测时延，不能当作零" : "预计 " + span(c.have) + "，超过上限 " + span(c.want);
  return "原单的卖家";
}
function capacitySource(c) {
  return !c.hours ? "没有独立计量" : "独立计量 " + c.hours + " 小时" + (c.simulated ? "（模拟）" : "");
}
// -- the simulated passing on of listings -------------------------------------------------------------
function showSegments() {
  const root = $("segments"), n = picked && picked.relay;
  root.replaceChildren();
  if (!n) return;
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box), left = el("div", "row", null, top), c = n.capacity;
  el("h2", "", "挂牌转发", left);
  left.append(pill("进程内模拟", "amber"), pill(n.cut ? "两个网段已断开" : "两个网段相通", n.cut ? "red" : "green"));
  button(top, n.cut ? "恢复网络" : "模拟断网", n.cut ? "plain" : "danger", async () => {
    await api("relay", {cut: !n.cut});
    await loadMarket();
    toast(n.cut ? "已恢复。声明重新核对，只接受更新的。" : "已断开网段 A。那里的卖家暂停新单，旧订单照常查询和结算。", !n.cut);
  });
  const refused = Object.entries(n.refused);
  pairs(box, [["你所在的网段", "B，另一网段 A"], ["卖家分布", "A " + n.sellers.A + " 家，B " + n.sellers.B + " 家（随意分配，仅供演示）"],
    ["已确认空位", c.free + " / " + c.seats + "，共用同一批机器的只算一次" + (c.unknown_groups ? "；另有 " + c.unknown_groups + " 组未知" : "")],
    ["拒收的声明", refused.length ? refused.map(([why, count]) => (REFUSED[why] || "其他") + " " + count).join("，") : null]]);
  if (n.cut) note(box, "联系不上的卖家不能下新单，也不显示旧空位。已付款的订单不受影响，请在“我的订单”里处理。", "amber");
}

// -- why this score ---------------------------------------------------------------------------------
const day = unix => new Date(unix * 1000).toLocaleString("zh-CN", {month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false});
const between = p => (typeof p.from === "number" ? day(p.from) : "第一单") + " 至 " + day(p.to);
function explainScore(root, v) {
  const box = el("div", "why stack", null, root), h = v.history, l = v.linked_trades, c = v.capacity, r = v.rejections, k = v.counting, x = k.linked;
  el("h3", "", "评分怎么来的", box);
  const names = {history: h.orders === "0" ? "中性起始分（没有成交）" : "按链上成交", "certified operator": "加上有效的自愿认证",
    "first measurements": "按最初的独立计量", "after corrections": "计量更正后"};
  table(box, [{name: "步骤"}, {name: "分数", right: true}], v.score.steps.map(s => [names[s.step], s.score.toFixed(1)]));
  for (const f of v.findings) note(box, FINDINGS[f], ["corrected"].includes(f) ? "green" : ["no_history", "little_history"].includes(f) ? "" : "amber");
  const s = c.statements;
  pairs(box, [
    ["计分规则", "第 " + k.rule + " 版：每个买家最多算 2 单"],
    ["按旧规则", h.orders === "0" ? null : k.earlier_rule.score.toFixed(1) + " 分（第 1 版，仅供对照）"],
    ["独立买家", h.orders === "0" ? null : k.independent_customers + " 个，可信度" + {none: "：无", low: "低", medium: "中", high: "高"}[k.confidence]],
    ["大致范围", h.orders === "0" ? null : k.range.map(n => n.toFixed(1)).join(" 至 ")],
    ["关联买家", x.customers === "0" ? null : x.customers + " 个，" + x.orders + " 单：" + x.reasons.map(w => LINKED[w]).join("，")],
    ["关联复核", x.statements.length ? x.statements.map(t => day(t.at) + (t.independent ? " 认为独立" : " 认为不独立")).join("；") + "。" + Object.entries(x.reviewed).map(([w, n]) => INDEPENDENT[w] + " " + n + " 个").join("，") : null],
    ["成交样本", h.orders + " 单，买家地址 " + h.buyer_addresses + " 个"],
    ["样本时段", h.orders === "0" ? "没有成交" : between(h.period)],
    ["近一周迹象", l.status === "insufficient" ? "样本不足，不作判断" : l.in_both_directions || l.mostly_one_address ? "有值得复核的迹象，本身不影响评分" : "未见异常"],
    ["迹象时段", between(l.period) + "，" + l.orders + " 单"],
    ["拒收", r.count + " 次" + (r.count ? "；不计拒收时为 " + r.score_if_not_counted.toFixed(1) + " 分" : "")],
    ["已更正的拒收", r.corrected.count ? r.corrected.count + " 次按量订单，不再扣分，记录保留（区块 " + r.corrected.events.map(e => e.block).join("、") + "）" : null],
    ["争议登记", r.count && r.disputes ? Object.entries(r.disputes.states).map(([k, n]) => STATUS[k][0] + " " + n).join("，") : null],
    ["更正后重算", r.disputes && r.disputes.left_out ? r.disputes.score_of_second_count.toFixed(1) + " 分（成交部分，仅供对照，不改变评分和排序）" : null],
    ["计量时段", v.scope === "node" ? between(c.period) : "挂牌没有绑定节点，无法计量"],
    ["完整／缺失小时", v.scope === "node" ? c.hours_complete + " ／ " + c.hours_missing : null],
    ["重复／矛盾声明", v.scope === "node" ? (s.repeated + s["claimed for two pools"]) + " ／ " + s.contradicted : null],
    ["产能系数", c.factor_before_corrections === c.factor ? "×" + c.factor : "×" + c.factor_before_corrections + "，更正后 ×" + c.factor],
    ["计量来源", !c.hours_complete && !v.corrections.length ? "没有独立计量" : c.simulated ? "模拟计量方" : "受信任的计量方"]]);
  const groups = (list, name) => Object.entries(Object.groupBy ? Object.groupBy(list, name) : list.reduce((all, x) =>
    { (all[name(x)] ||= []).push(x); return all; }, {}));
  for (const [reason, found] of groups(v.corrections, x => REASONS[x.reason])) note(box, "更正：原计量方撤回了 " + found.length + " 个小时的声明（"
    + found.map(x => day(x.hour)).join("、") + " 起）。原因：" + reason + "。原声明仍保留。", "green");
  for (const [words, found] of groups(v.objections, x => REASONS[x.reason] + "。" + (x.outcome.startsWith("open") ? "已登记，未裁决" : "计量方已撤回该声明")))
    note(box, "卖家异议 " + found.length + " 项：" + words + "。正文不公开，摘要 " + found.map(x => brief(x.text_digest)).join("、") + "。");
  el("p", "small dim", "这里只提示值得复核的地方，不认定欺诈。拒收和退款计入交付记录，独立计量异常会下调评分，关联买家的成交不加分，卖家自报不影响评分。这些都不能直接证明作弊。", box);
}

// -- another seller, after the first order has ended ------------------------------------------------
async function startSwitch(o) {
  const said = await api("orders/" + o.order + "/switch");
  if (!said.allowed) throw new Error(said.message);
  replacing = said;
  $("f-model").value = said.model || "";
  $("f-budget").value = said.amount ? money(said.amount) : "";
  rows = [];
  quoteDue = false;
  quoteNote(null);
  if (draft) await dropQuote(true);
  await show("market");
}
function showReplacing() {
  const root = $("switching");
  root.replaceChildren();
  if (!replacing) return;
  const box = el("div", "panel stack", null, root);
  el("h2", "", "为已结束的订单另选卖家", box);
  pairs(box, [["原单", brief(replacing.order) + "，" + (DONE[replacing.state === "None" ? "unpaid" : replacing.state] || DONE.unknown)[0]],
    ["原卖家", replacing.seller && brief(replacing.seller)], ["原单已退给你", usd(replacing.back)]]);
  note(box, "这是一笔新的付款。新的卖家和价格需要你重新确认，在你确认锁款之前，问题不会发给任何人。");
  button(box, "不换了", "plain", async () => { replacing = null; if (draft) await dropQuote(true); await loadMarket(); });
}

// From the payment as the program read it: true, false or the reason once it is certain that it was not, null while nobody can say or it is still at work.
const wasPaid = ({payment, under_way, phase, trouble}) => payment.state === "confirmed" || (payment.state === "unknown" || payment.next === "wait" || under_way || phase === "paying" ? null : trouble || false);
async function checkFixedPayment(order) {
  // No local record can also mean a restarted hall or an incomplete restore. The lookup
  // keeps the doubt open on errors. Only a matching order can resolve it.
  const o = await api("orders/" + order);
  if (!o || o.order !== order) return null;
  if (o.payment) {
    if (o.payment.order && o.payment.order !== order || !Object.hasOwn(PAYMENT, o.payment.state)) return null;
    return wasPaid(o);
  }
  if (LOCKED.includes(o.state)) return true;
  return o.state === "unpaid" && !o.under_way && o.phase !== "paying" ? false : null;
}

// -- one quote, up to the payment -------------------------------------------------------------------
async function getQuote(r, haggle) {
  const typed = $("f-budget").value.trim(), budget = typed ? units(typed) : r.price;
  if (!budget) throw new Error("请先把预算改成正确的数字，例如 0.3。");
  if (draft) await dropQuote(true);
  const due = quoteDue;
  quoteDue = false;  // what is chosen now counts, unless nothing comes of it
  try {
    draft = await api("quotes", {listing: r.node, revision: r.revision, budget, haggle: Boolean(haggle),
      instead_of: replacing && replacing.order});
  } catch (error) { quoteDue = due; return refusedDraft(error); }
  showQuote();
  $("quote").scrollIntoView({behavior: "smooth", block: "start"});
}
async function dropQuote(silent) {
  needLink();  // the quote stays in sight then
  const old = draft;
  draft = null;
  clearInterval(quoteTimer);
  $("quote").replaceChildren();
  if (!old) return;
  let result;
  try { result = await api("quotes/" + old.id + "/cancel", {}); }
  catch (error) { if (error.code !== "no_draft") throw error; }
  if (!result || result.cancelled !== true || result.paid !== false) {
    if (pendingFixed.has(old.order) || doubts.has(old.order)) throw new Trouble("unsure", "无法确认这份报价是否已付款，请先核实原单。");
    if (!silent) toast("本机已找不到这份报价。如曾提交付款，请到“我的订单”核实。", true);
    return;
  }
  rememberFixed(old.order, false);
  doubts.get(old.order)?.over();
  if (!silent) toast("已取消。没有锁款，没有链上交易，也没有费用。");
}
// Refused because of a limit, by this program or by the seller: the draft is not worth anything any more, but the reason is.
async function refusedDraft(error) {
  $("switching").querySelectorAll(".original").forEach(n => n.remove());
  if (error.order || ALSO[error.code]) {  // the earlier order comes first. The seller gets the place back, and the question is not lost
    if ($("prompt")) $("quote").question = $("prompt").value;
    if (draft) await dropQuote(true).catch(() => {});
    (error.order ? originalOrder : stopped)($("switching"), error).scrollIntoView({block: "center"});
    return;
  }
  if (!REFUSED_FOR[error.code]) throw error;
  const old = draft, root = $("quote");
  draft = old && await api("quotes/" + old.id).catch(() => null);
  if (draft && draft.limit && !draft.limit.fits) showQuote();  // with what would help
  else {
    if (old) await dropQuote(true).catch(() => {});
    draft = null;
    clearInterval(quoteTimer);
    root.replaceChildren();
    refusedBy(el("div", "panel", null, root), error, false).setAttribute("role", "alert");
  }
  root.querySelector(".refused").focus({preventScroll: true});
  root.scrollIntoView({behavior: "smooth", block: "start"});
}
// After the own limit was changed on this page, what is on it is looked at anew.
async function limitChanged() {
  if ($("s-form").again) $("s-form").again();
  if (!draft) return;
  const old = draft, root = $("quote");
  draft = await api("quotes/" + old.id).catch(() => null);
  if (draft && ["quoted", "reserved"].includes(draft.state)) return showQuote();
  draft = null;
  clearInterval(quoteTimer);
  root.replaceChildren();
  const r = rows.find(r => r.node === old.listing), box = el("div", "panel stack", null, root);
  note(box, "之前的报价已经作废，没有付款。").setAttribute("role", "status");
  if (r) button(el("div", "row", null, box), "重新获取报价", "do", () => getQuote(r));
}
function showQuote() {
  clearInterval(quoteTimer);
  const root = $("quote"), d = draft, reserved = d.state === "reserved", started = Date.now();
  root.typed = root.shown !== d.id ? root.question ?? null : $("prompt") ? $("prompt").value : root.typed;  // drawn anew, for example with another limit
  root.shown = d.id;
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box);
  el("h2", "said", "报价明细 · " + d.model, top);
  const timer = el("span", "pill amber num", "", top), split = el("div", "split", null, box);
  timer.setAttribute("role", "timer");
  if (d.instead_of) note(top.parentNode, "替换原单 " + brief(d.instead_of.order) + "。原卖家 " + brief(d.instead_of.seller || "未知") + "，新卖家 "
    + brief(d.seller) + "。原价 " + usd(d.instead_of.amount) + "，新价 " + usd(d.price) + "。", "amber");
  const left = el("div", "stack", null, split), right = el("div", "stack", null, split);
  el("small", "dim", "你一共支付", left);
  el("div", "big num", usd(d.price), left);
  pairs(left, [
    ["价格来源", priceSource(d.pricing)],
    ...marketLines(d.pricing),
    ["议价结果", d.list_price && d.list_price !== d.price ? "原价 " + usd(d.list_price) + "，谈成 " + usd(d.price) : null],
    ["成交后", "付款金额按这份报价锁定，之后涨跌都不改"],
    ["计价区块", d.price_block],
    ["报价有效期", "还剩 " + span(d.expires_in) + "，到期后不能付款"],
    ["你的预算", usd(d.budget)],
    ["卖家", brief(d.seller) + "，挂牌第 " + d.revision + " 版"],
    ["名额", reserved ? "已为你预留，付款前再核对一次" : "尚未预留"],
    ...seatLines(d.schedule.machines),
    ["交付期限", "付款后 " + span(d.delivery_window)],
    ["验收期", "交付后 " + span(d.review_window)]]);
  const r = d.if_rejected;
  el("h3", "", "这笔钱最后去哪里", right);
  table(right, [{name: "结果"}, {name: "退给你", right: true}, {name: "卖家净得", right: true}, {name: "维护费 1%", right: true}], [
    ["验收", "0", money(d.seller_net), money(d.fee)],
    ["交付后拒收", money(r.back_to_you), money(r.seller_net), money(r.maintenance_fee)],
    ["逾期未交付，退款", money(d.price), "0", "0"]]);
  note(right, "付款前取消不花钱，也没有链上交易。付款后不能随意取消，交付后拒收只退回一半。");
  if (d.exposure) pairs(right, [["最高支出（会锁定）", usd(d.exposure.locked)]]);
  showCost(right, d);
  const blocked = blockedBy(box, d, {cheaper: async n => { $("f-budget").value = money(n); await dropQuote(true); await loadMarket(false); if (!$("wish").classList.contains("all")) $("f-more").click(); $("wish").scrollIntoView(); }});
  if (blocked) {
    blocked.setAttribute("role", "alert");
    timer.hidden = d.state === "failed";
    if (timer.hidden) el("p", "", (d.trouble ? d.trouble.message : "") + "这份报价已经作废。调整之后，请重新获取报价。", blocked);
    button(el("div", "row", null, box), "取消（不付款）", "plain", () => dropQuote());
  } else if (!reserved) {
    const row = el("div", "row", null, box);
    button(row, "预留名额（还不付款）", "do", async () => { try { draft = await api("quotes/" + d.id + "/reserve", {}); } catch (error) { return refusedDraft(error); } showQuote(); });
    button(row, "取消", "plain", () => dropQuote());
  } else {
    const form = el("div", "stack", null, box);
    const label = el("label", "", "你的问题（最多 " + d.max_prompt_chars + " 字符）", form), prompt = el("textarea", "", null, label);
    prompt.id = "prompt";
    if (d.instead_of && replacing && replacing.order === d.instead_of.order) prompt.value = replacing.question || "";
    if (root.typed != null) prompt.value = root.typed;
    const small = el("div", "fields", null, form);
    const size = el("input", "", null, el("label", "", "最多输出 token（上限 " + d.max_output_tokens + "）", small));
    size.type = "number"; size.min = 1; size.max = d.max_output_tokens; size.value = Math.min(256, d.max_output_tokens);
    const row = el("div", "row", null, form);
    button(row, "核对并锁款 " + usd(d.price), "do", async () => {
      if (doubts.has(d.order)) {  // perhaps it is paid: not even the question whether to pay
        needLink();
        doubts.get(d.order).point();
        throw new Trouble("unsure", "这一单是否已经付款还不知道，现在不能再付。请先点“去核实”查询原单。");
      }
      const text = prompt.value, most = Number(size.value);
      if (!text.trim()) throw new Error("请先填写问题。");
      if ([...text].length > d.max_prompt_chars) throw new Error("问题太长了。");
      if (!Number.isInteger(most) || most < 1 || most > d.max_output_tokens) throw new Error("输出上限不正确。");
      const yes = await ask({title: "确认锁款", yes: "确认锁款 " + usd(d.price),
        lines: [["替换原单", d.instead_of && brief(d.instead_of.order)], ["锁定金额", usd(d.price)], ["其中维护费", usd(d.fee)], ["卖家", brief(d.seller)], ["模型", d.model, "said"],
          ...(d.exposure ? lossLines(d.exposure, d.limit) : [])],
        warn: "锁款后不能随意取消。卖家逾期未交付，你可以全额退款。交付后拒收，退回 " + usd(r.back_to_you) + "。",
        agree: d.instead_of ? "原单已经结束。我同意换到这个新卖家，并按新报价锁款。" : "我已核对金额和卖家，同意把测试币锁进合约。"});
      if (!yes) return;
      const paid = reply => {
        if (draft && draft.id === d.id) {
          replacing = root.question = null;
          clearInterval(quoteTimer);
          draft = null;
          root.replaceChildren();
        }
        // A different window may have submitted different text. Leave that result private.
        repeatedOrder = reply && reply.already ? d.order : null;
        if (reply && !reply.already) open.add(d.order);
        else open.delete(d.order);  // also when the reply was lost and we only know the order was paid
        group = "all"; folded.delete(d.order); unfolded.add(d.order);
        paying.add(d.order);
        return show("orders");
      };
      let reply;
      rememberFixed(d.order, true);
      try { reply = await change("quotes/" + d.id + "/pay", {amount: d.price, prompt: text, max_tokens: most, agreed: true, order: d.order,
        new_seller: d.instead_of ? d.seller : null}, {name: "锁款 " + usd(d.price), about: d.order, again: now => now ? paid() : rememberFixed(d.order, false),
        happened: () => checkFixedPayment(d.order)}); }
      catch (error) {
        if (error.code !== "unsure") rememberFixed(d.order, false);
        return refusedDraft(error);
      }
      await paid(reply);
    });
    button(row, "取消（不付款）", "plain", () => dropQuote());
  }
  const tick = () => {
    const gone = (Date.now() - started) / 1000, ends = Math.min(d.expires_in, reserved ? d.held_for : Infinity) - gone;
    timer.textContent = ends > 0 ? (reserved ? "名额保留 " : "报价有效 ") + Math.ceil(ends) + " 秒" : "已过期";
    if (ends <= 0) {
      clearInterval(quoteTimer);
      box.querySelectorAll("button.do").forEach(b => { b.disabled = true; });
      note(box, "报价或预留已过期。" + (doubts.has(d.order) || pendingFixed.has(d.order)
        ? "付款状态待核实，请查看原单，不要重新下单。" : "如果曾在其他窗口提交付款，请先核实原单。"), "amber");
    }
  };
  tick();
  if (!timer.textContent.startsWith("已过期")) quoteTimer = setInterval(tick, 500);
}

// -- the quote from before the page was opened anew -------------------------------------------------
// The program still has it. It is due until the program was asked once with success, or until the user chose something else. It is asked for anew
// before it is shown: it may have ended or been cancelled since. This only shows it: nothing is reserved, signed or paid here.
let quoteDue = true;
const quoteTurns = newest(), quoteOpen = d => d.expires_in > 0 && (d.state === "quoted" || d.state === "reserved" && d.held_for > 0);
async function bringBack(drafts) {
  const waits = () => quoteDue && !draft && !linkClosed();
  if (!waits()) return;
  const mine = quoteTurns.ask(), left = drafts.filter(d => d.state === "quoted" || d.state === "reserved");
  let ended = false;
  for (const d of left) {
    if (fromLastPage.has(d.order)) continue;
    let now;
    try { now = await api("quotes/" + d.id); } catch (error) {
      if (!waits() || mine.late()) return;
      if (error.code === "no_draft") continue;
      mine.show();
      return quoteUnread();
    }
    if (!waits() || mine.late()) return;
    if (quoteOpen(now)) { quoteDue = false; draft = now; return showQuote(); }
    recoverFixed([now]);  // it may have been taken for payment since the state was read
    ended ||= now.state === "quoted" || now.state === "reserved";
  }
  quoteDue = false;
  quoteNote(ended ? "上次的报价或预留已过期。如果曾提交付款，请先核实原单。" : null);
}
function quoteUnread() {
  if (!quoteDue || draft || linkClosed()) return;
  quoteNote("没能读到上次的报价。可能还有一份没付款的报价或预留。读取失败不会取消它，也不会自动付款。", async () => {
    needLink();
    $("toast").hidden = true;
    await loadState();
    if (quoteDue && !draft) throw new Error("还是没能读到上次的报价，请稍后再试。");
  });
}
/** Where the quote would be, but never in place of a quote or of a refusal. Without a text it goes. */
function quoteNote(text, again) {
  const root = $("quote"), old = root.querySelector(".unread");
  if (!old && root.childElementCount || old && old.said === text) return;
  root.replaceChildren();
  if (!text) return;
  const box = el("div", "panel stack unread", null, root);
  box.said = text;
  note(box, text, again && "amber").setAttribute("role", again ? "alert" : "status");
  if (again) button(el("div", "row", null, box), "重新读取报价", "do", again);
}

// -- the page ---------------------------------------------------------------------------------------
// Read with every page and after every payment, and never by itself: an old balance that came last would stay. So it is dropped if a later one is
// there or if the connection was checked since. An old failure is not told after a later answer of either kind, or its words would take the place of
// the later ones. A balance that arrives just after the connection was lost is from before that, and says so.
const stateTurns = newest(), stateTroubles = newest();
async function loadState() {
  const mine = stateTurns.ask(), trouble = stateTroubles.ask(), closed = linkClosed(), counted = paidSeen;
  let said;
  try { said = await api("state"); } catch (error) { if (trouble.late()) return null; trouble.show(); quoteUnread(); throw error; }
  if (mine.late()) return said;
  mine.show();
  if (!trouble.late()) trouble.show();
  $("who").textContent = "余额 " + usd(said.balance) + " · 我的测试地址 " + brief(said.address);
  balanceRead(counted);
  if (!closed && linkClosed()) linkTabs();
  recoverFixed(said.drafts);
  await bringBack(said.drafts);
  return said;
}
async function show(name) {
  const kept = link === "offline" && name === "bill";
  if (!kept) needLink(true);
  if (name !== "orders") repeatedOrder = null;
  $("toast").hidden = true;
  for (const tab of ["market", "orders", "streams", "bill", "fees", "checks"]) {
    $(tab).hidden = tab !== name;
    $("tab-" + tab).setAttribute("aria-selected", String(tab === name));
    $("tab-" + tab).tabIndex = tab === name ? 0 : -1;
  }
  clearTimeout(orderTimer);
  followBalance();
  clearTimeout(streamTimer);
  $("own").hidden = !["market", "streams"].includes(name);
  await Promise.all([kept || loadState(), $("own").hidden || loadOwn(), {market: async () => rows.length ? showMarket() : loadMarket(), orders: () => loadOrders(true), streams: loadStreams, bill: () => loadBill({page: "1"}, true), fees: loadFees, checks: loadChecks}[name]()]);
}
$("limits").textContent = LIMITS;
for (const tab of ["market", "orders", "streams", "bill", "fees", "checks"]) $("tab-" + tab).addEventListener("click", () => show(tab).catch(e => toast(e.message, true)));
document.querySelector("nav").addEventListener("keydown", event => {
  const all = [...event.currentTarget.children], at = all.indexOf(document.activeElement);
  const to = {ArrowRight: (at + 1) % all.length, ArrowLeft: (at + all.length - 1) % all.length, Home: 0, End: all.length - 1}[event.key];
  if (at < 0 || to == null) return;
  event.preventDefault();
  all[to].focus();
  all[to].click();
});
for (const id of ["f-model", "f-budget", "f-wait", "f-unmeasured", "f-verified"]) $(id).addEventListener("input", wishChanged);
button($("again"), "刷新挂牌", "plain", () => loadMarket());
linkKnown.then(() => show(linkFirst())).catch(e => toast(e.message, true));
