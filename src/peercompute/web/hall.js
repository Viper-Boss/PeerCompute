"use strict";
const STATES = {available:["可开工","green"], busy:["槽位已满","amber"], full:["订单已满","amber"], paused:["已暂停",""],
  unreachable:["连不上","red"], "capacity unknown":["容量未知",""], "differs from listing":["与挂牌不符","red"],
  "cut off":["模拟断网，联系不上","red"], unconfirmed:["未确认，不接新单","amber"]};
const DONE = {None:["未入账","amber"], Funded:["已锁款，待交付","amber"], Delivered:["已交付，待你决定","green"], Settled:["已验收付款",""],
  Rejected:["已拒收",""], Refunded:["已全额退款",""], unknown:["状态未知","red"], unusable:["记录不可用","red"], unpaid:["没有付款",""]};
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
  try {
    const said = await api("pick", {model: $("f-model").value.trim(), budget: limit, max_seconds: wait,
      allow_unmeasured: $("f-unmeasured").checked, instead_of: replacing && replacing.order, fresh});
    if (mine !== asking) return;  // the wish has changed meanwhile
    picked = said;
    rows = said.rows;
  } catch (error) { if (mine === asking) $("found").textContent = "没有取到挂牌。"; throw error; }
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
// Where a listing comes from, how old that is, and what is known about seats and pace.
function knownLines(r) {
  const k = r.relay && r.relay.source === "statement" ? r.relay : null, l = r.load, f = r.fleet, m = r.measured, s = r.streaming;
  const free = k ? k.free : f ? f.free : l.slots ? Math.max(0, l.slots - l.running - (l.reserved || 0)) : null, seats = k ? k.seats : f ? f.seats : l.slots;
  const within = k ? k.free_within_s : f ? f.free_within_s : l.free_within_s, from = k ? ["statement"] : ["seller"];
  if (f && f.simulated) from.push("simulated");
  const made = r.terms.backend === "simulated" ? ["simulated"] : [], pace = (mine, sold) =>
    mine != null ? [mine, timed(m.simulated), (m.simulated ? "模拟后端，本机计时 " : "本机 ") + m.answers + " 次" + (m.answers < 20 ? "，满 20 次才有 P95" : "")]
      : sold != null ? [sold, ["seller", ...made], "近一天，至少 " + s.samples_at_least + " 次"] : [null];
  const first = pace(m && firstChar(m), s && firstChar(s));
  let flow = pace(m && flowOf(m), s && flowOf(s));
  if (flow[0] == null && l.request_output_tokens_per_s_p50) flow = [l.request_output_tokens_per_s_p50 + " token/秒", ["seller", ...made], "上一分钟，至少 " + l.samples_at_least + " 次"];
  return [["挂牌来源", sourceOf(r)], ["更新时间", since(k ? k.at : r.observed_at, 15)], ["空位", figure(free == null ? null : free + " / " + seats, from)],
    ["排队估时", figure(wait(free, within), from)], ...queueLines(r.queue, made), ["首字延迟", figure(...first)], ["吞吐量", figure(...flow)], ...paceLine(r.pace), ...seatLines(f, true)];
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
function showMarket() {
  const found = [...rows], sort = $("f-sort").value, box = $("offers"), out = $("excluded");
  if (sort === "price") found.sort((a, b) => BigInt(a.price) < BigInt(b.price) ? -1 : 1);
  if (sort === "score") found.sort((a, b) => (b.new ? -1 : b.score) - (a.new ? -1 : a.score));
  box.replaceChildren();
  out.replaceChildren();
  showReplacing();
  showSegments();
  if (!picked) return;
  $("found").textContent = "符合条件 " + found.length + " 家，排除 " + picked.excluded.length + " 家，共 " + picked.total + " 家 · 数据取自区块 " + picked.block;
  for (const r of found) {
    const card = el("article", "panel offer", null, box), top = el("div", "row spread", null, card), from = r.pick.sources;
    el("h3", "said", r.terms.model, top);
    top.append(pill(...(STATES[r.state] || ["状态未知", ""])));
    el("div", "big num", usd(r.price), card);
    if (sort === "rank") {
      const next = found[r.pick.rank];
      note(card, "推荐第 " + r.pick.rank + " 位" + (next ? "。排在下一位之前，因为" + (r.pick.ahead_because === "certified" ? "" : "前面的条件相同，而它")
        + AHEAD[r.pick.ahead_because] : "") + "。", "green");
    }
    pairs(card, [
      ["卖家", r.name + " · " + brief(r.seller), "said"],
      ["价格来源", priceSource(r.pricing) + "，区块 " + from.price.block],
      ...marketLines(r.pricing),
      ["评分", r.risk.factor < 1 ? r.score.toFixed(1) + " / 100，按独立计量下调" + (r.new ? "，暂无成交" : "") : r.new ? "暂无成交，不是好评" : r.score.toFixed(1) + " / 100，按链上记录" + (r.range ? "，大致在 " + r.range.map(n => Math.round(n)).join("–") : "")],
      ["卖家身份", !r.verified ? "无认证（自愿项）" : r.identity_mode === "verified" ? "World ID 已验证" : "模拟认证"],
      ["预计耗时", timeSource(r.pick.time)],
      ["产能计量", capacitySource(from.capacity)],
      ["拒收／退款", r.rejections + " ／ " + r.refunds + (r.corrected ? "，另有 " + r.corrected + " 次拒收已更正" : "")],
      ...knownLines(r),
      ["按量计费", r.metered ? unitPrice(r.metered) + "，单价固定，不随市价变" : null],
      ["交付期限", "付款后 " + span(r.delivery_window) + "，逾期可全额退款"],
      ["输入／输出上限", r.terms.max_prompt_chars + " 字符 ／ " + r.terms.max_output_tokens + " token"]]);
    const row = el("div", "row foot", null, card);
    button(row, "获取报价（免费）", "do", () => getQuote(r));
    if (r.pricing && r.pricing.negotiable) button(row, "自动议价（免费）", "plain", () => getQuote(r, true));
    if (r.metered) button(row, "流式提问（按量）", "plain", () => { streamSeller = r.node; return show("streams"); });
    const more = el("div", "", null, card), explain = async () => {
      const said = await api("review", {listing: r.node});
      if (openWhy.has(r.node)) { more.replaceChildren(); explainScore(more, said); }
    };
    const why = button(row, "为什么是这个分数", "plain", async () => {
      if (openWhy.delete(r.node)) more.replaceChildren();
      else { openWhy.add(r.node); await explain().catch(e => { openWhy.delete(r.node); throw e; }); }
      why.setAttribute("aria-expanded", String(openWhy.has(r.node)));
    });
    why.setAttribute("aria-expanded", String(openWhy.has(r.node)));
    if (openWhy.has(r.node)) explain().catch(e => toast(e.message, true));  // drawn anew, for example after a new filter
  }
  if (!found.length) note(box, picked.total ? "没有符合条件的挂牌。下面写明了每一家的原因。" : "市场上还没有挂牌。", "wide");
  if (picked.excluded.length) {
    const fold = el("details", "panel", null, out);
    fold.open = !found.length;
    el("summary", "", "被排除的 " + picked.excluded.length + " 家和原因", fold);
    table(fold, [{name: "卖家"}, {name: "模型"}, {name: "原因"}], picked.excluded.map(e => {
      const [seller, name] = e.node.split("/"), failed = e.checks.filter(c => !c.ok);
      const cell = (text, cls) => { const s = document.createElement("span"); s.className = cls || ""; s.textContent = text; return s; };
      return [cell(name + " · " + brief(seller), "said"), cell(e.model || "未知", "said"),
        (failed.map(c => c.check === "available" && NOT_CONFIRMED[e.relay && e.relay.why] || whyNot(c)).join("；") || (e.price_status ? "暂无自动价：" + (NO_MARKET[e.price_status] || "行情不可用") : "暂无可确认的价格"))
          + (e.relay && !e.relay.may_order ? lastHeard(e.relay) : "") + (e.queue && e.queue.start_within_s ? "。卖家预测" + startLine(e.queue) + "可开工，不是排位" : "")];
    }));
    el("p", "small dim", "未知的数据按未知处理，不会当成零或满足条件。", fold);
  }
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

// -- one quote, up to the payment -------------------------------------------------------------------
async function getQuote(r, haggle) {
  const typed = $("f-budget").value.trim(), budget = typed ? units(typed) : r.price;
  if (!budget) throw new Error("请先把预算改成正确的数字，例如 0.3。");
  if (draft) await dropQuote(true);
  draft = await api("quotes", {listing: r.node, revision: r.revision, budget, haggle: Boolean(haggle),
    instead_of: replacing && replacing.order});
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
  if (!reserved) {
    const row = el("div", "row", null, box);
    button(row, "预留名额（还不付款）", "do", async () => { draft = await api("quotes/" + d.id + "/reserve", {}); showQuote(); });
    button(row, "取消", "plain", () => dropQuote());
  } else {
    const form = el("div", "stack", null, box);
    const label = el("label", "", "你的问题（最多 " + d.max_prompt_chars + " 字符）", form), prompt = el("textarea", "", null, label);
    prompt.id = "prompt";
    if (d.instead_of && replacing && replacing.order === d.instead_of.order) prompt.value = replacing.question || "";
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
        lines: [["替换原单", d.instead_of && brief(d.instead_of.order)], ["锁定金额", usd(d.price)], ["其中维护费", usd(d.fee)], ["卖家", brief(d.seller)], ["模型", d.model, "said"]],
        warn: "锁款后不能随意取消。卖家逾期未交付，你可以全额退款。交付后拒收，退回 " + usd(r.back_to_you) + "。",
        agree: d.instead_of ? "原单已经结束。我同意换到这个新卖家，并按新报价锁款。" : "我已核对金额和卖家，同意把测试币锁进合约。"});
      if (!yes) return;
      const paid = await api("quotes/" + d.id + "/pay", {amount: d.price, prompt: text, max_tokens: most, agreed: true,
        new_seller: d.instead_of ? d.seller : null});
      replacing = null;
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
    pairs(card, [["金额", usd(o.amount)], ["卖家", brief(o.seller)], ["订单号", brief(o.order)], ["替换原单", o.instead_of && brief(o.instead_of)], ["方式", o.way === "direct" ? "直连，零维护费" : null],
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
    if (["None", "unpaid", "Refunded", "Rejected", "Settled"].includes(o.state) && !PHASES[o.phase]) button(row, "换个卖家", "plain", () => startSwitch(o));
    else if (o.state === "Funded") note(card, "这一单还没有结束。在它结束之前，只查询原单，不会再次付款，也不会把问题发给别的卖家。");
    if (o.actions.includes("refund")) button(row, "全额退款", "do", () => act(o, "refund"));
    if (o.state === "Rejected") {
      const box = el("div", "", null, card), closed = () => { openCases.delete(o.order); box.className = ""; box.replaceChildren(); };
      button(row, "争议与更正", "plain", () => openCases.has(o.order) ? closed() : showCase(o, box));
      if (openCases.has(o.order)) showCase(o, box).catch(e => toast(e.message, true));
    }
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
  for (const tab of ["market", "orders", "streams", "fees", "checks"]) {
    $(tab).hidden = tab !== name;
    $("tab-" + tab).setAttribute("aria-selected", String(tab === name));
  }
  clearTimeout(orderTimer);
  clearTimeout(streamTimer);
  await Promise.all([loadState(), {market: async () => rows.length ? showMarket() : loadMarket(), orders: () => loadOrders(true), streams: loadStreams, fees: loadFees, checks: loadChecks}[name]()]);
}
$("limits").textContent = LIMITS;
for (const tab of ["market", "orders", "streams", "fees", "checks"]) $("tab-" + tab).addEventListener("click", () => show(tab).catch(e => toast(e.message, true)));
for (const id of ["f-model", "f-budget", "f-wait", "f-unmeasured"]) $(id).addEventListener("input", wishChanged);
$("f-sort").addEventListener("input", showMarket);
button($("again"), "刷新挂牌", "plain", () => loadMarket());
show("market").then(async () => {
  const kept = (await loadState()).drafts.find(d => d.state === "reserved" || d.state === "quoted");
  if (kept && !draft) { draft = kept; showQuote(); }
}).catch(e => toast(e.message, true));
