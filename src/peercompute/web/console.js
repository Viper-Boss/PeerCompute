"use strict";
const ORDER = {quoted: ["已报价，未付款", ""], reserved: ["已预留名额", "amber"], paid: ["已付款，待处理", "amber"], running: ["推理中", "green"],
  done: ["已出结果，待结算", "green"], failed: ["处理失败，退款中", "red"]};
const REASONS = {"no fresh signal": "没有新的电脑状态信号", "owner is active": "你正在使用电脑", "not idle for long enough": "空闲时间还不够",
  "other work on this computer": "有其他任务在运行", "too little graphics memory": "可用显存不足", "too much power": "功耗过高", "too hot": "温度过高",
  "outside the hours": "不在允许的时段", "waiting for a steady state": "条件已满足，正在等待稳定", "the shared hardware is in use": "共用的硬件正忙",
  "releasing previous reservations": "正在释放此前的预留", "paused by the owner": "你已手动暂停", "the chain cannot be reached": "测试链连不上",
  "the admin port has ended": "管理端口已断开", "paused by the owner, or the chain cannot be reached": "你已手动暂停，或测试链连不上", "starting": "正在启动",
  "the owner has not allowed it, or changed the configuration since": "你还没有授权，或授权后改过设置"};
const STATUS_REASONS = {
  not_allowed: "你还没有授权，或授权后改过设置",
  manual_pause: "你已手动暂停",
  chain_unreachable: "测试链连不上",
  owner_unreachable: "管理端口已断开",
  shared_pool_unavailable: "共享硬件状态不可读取",
  releasing: "正在释放此前的预留",
  shared_hardware_in_use: "共用的硬件正忙",
  outside_hours: "不在允许的时段",
  listing_budget_exhausted: "今日自动挂牌/下架次数已达上限",
  no_fresh_signal: "没有新的电脑状态信号",
  owner_active: "你正在使用电脑",
  not_idle_long_enough: "空闲时间还不够",
  other_work: "有其他任务在运行",
  low_vram: "可用显存不足",
  high_power: "功耗过高",
  high_temperature: "温度过高",
  settling: "条件已满足，正在等待稳定"
};
const idleHasOwn = (table, key) => typeof key === "string" && Object.prototype.hasOwnProperty.call(table, key);
function idleReasonLabels(idleState) {
  const hasStatus = Array.isArray(idleState.status_reasons);
  const budgetExhausted = idleState.listing_budget_exhausted === true || (hasStatus && idleState.status_reasons.includes("listing_budget_exhausted"));
  const raw = hasStatus ? idleState.status_reasons.filter(code => code !== "listing_budget_exhausted") : (Array.isArray(idleState.reasons) ? idleState.reasons : []);
  const table = hasStatus ? STATUS_REASONS : REASONS;
  const fallback = hasStatus ? "其他未识别条件" : "条件不满足";
  const blocking = [...new Set(raw.map(code => idleHasOwn(table, code) ? table[code] : fallback))];
  if (!idleState.open && !blocking.length) {
    const legacy = Array.isArray(idleState.reasons) ? [...new Set(idleState.reasons.map(r => idleHasOwn(REASONS, r) ? REASONS[r] : "条件不满足"))] : [];
    blocking.push(...(legacy.length ? legacy : ["条件不满足"]));
  }
  return {blocking, budgetExhausted};
}
function idleHandoffText(idleState, inference) {
  const pending = inference && Number.isInteger(inference.pending_releases) && inference.pending_releases > 0 ? inference.pending_releases : 0;
  if (idleState.releasing === true || pending > 0) return pending > 0 ? "释放中（待释放 " + pending + " 笔，尚未交还完成）" : "释放中（尚未交还完成）";
  if (idleState.open) return "空闲开放中";
  if (idleState.handoff_complete === false) return "交还未完成";
  if (idleState.handoff_complete === true) return "已停止接单，预约已释放。已付款的任务可能仍在运行。";
  return "未知（旧版卖家程序）";
}
function idleBudgetText(idleState, budgetExhausted) {
  const used = typeof idleState.listing_changes_today === "number" && Number.isFinite(idleState.listing_changes_today) && idleState.listing_changes_today >= 0 ? idleState.listing_changes_today : null;
  const limit = typeof idleState.listing_changes_limit === "number" && Number.isFinite(idleState.listing_changes_limit) && idleState.listing_changes_limit >= 0 ? idleState.listing_changes_limit : null;
  if (used === null) return "未知（旧版卖家程序）";
  const exhausted = budgetExhausted || (limit !== null && used >= limit);
  const suffix = exhausted ? "（已达上限，仅影响自动挂牌/下架）" : "（仅用于自动挂牌/下架）";
  return limit !== null ? used + " / " + limit + " 次" + suffix : used + " 次" + suffix;
}
function marketListingState(o, open) {
  if (o.market === false) return {kind: "direct", pill: "直连模式", cls: "", text: open ? "直连模式，无市场挂牌（可直连下单）" : "直连模式，无市场挂牌（暂不接单）"};
  if (!Array.isArray(o.listings)) return {kind: "unknown", pill: "市场挂牌未知", cls: "amber", text: open ? "暂无法核实市场挂牌状态；当前仍在接单，已知直连地址仍可下单" : "暂无法核实市场挂牌状态；当前暂不接单"};
  const active = o.listings.filter(l => l && l.state === "active");
  if (active.length) return {kind: "listed", count: active.length, pill: "已在市场挂牌", cls: "green", text: open ? "有效挂牌 " + active.length + " 项（市场可发现，也支持直连）" : "有效挂牌 " + active.length + " 项（当前暂不接单）"};
  return {kind: "unlisted", pill: "未在市场挂牌", cls: open ? "amber" : "", text: open ? "当前未在市场挂牌（市场列表不可见；已知直连地址仍可下单）" : "当前未在市场挂牌（当前暂不接单）"};
}
const METERED = {quoted: ["已报价，未付款", ""], running: ["正在回答", "green"], done: ["已写完，待结算", "green"], failed: ["处理失败，退款中", "red"],
  cancelled: ["已取消", ""], expired: ["已过期，未付款", ""], refunded: ["已全额退款", ""], closed: ["已结清", ""]};
let version = null, shown = null, known = null, held = null, timer = null, working = false, refreshSeq = 0, pendingForms = false;

async function refresh(forms) {
  const seq = ++refreshSeq;
  if (forms) pendingForms = true;
  clearTimeout(timer);
  timer = null;
  try {
    ghosts($("live"));
    const {status, owner} = await api("state");
    if (seq !== refreshSeq) return;
    incomeStale = false;
    recovered($("live"));
    $("who").textContent = "余额 " + usd(status.balance) + " · 卖家地址 " + brief(status.seller);
    showLive(status, owner);
    working = [status.metered, status.staged].some(k => k && k.orders.some(x => x.state === "running"));
    showListings(owner);
    if ($("cap-now")) redraw($("cap-now"), () => showCapNow(owner));  // a moving price moves these, too
    const inc = readIncomeSummary(owner.income);
    const rejected = inc ? inc.earned.rejected_orders : null;
    const open = inc ? inc.waiting.orders + "/" + inc.working.orders : null;
    // A new rejection can be answered at once. The other orders wait while one of them is being read.
    if (rejected !== null && (rejected !== known || open !== held && !shownCase)) { known = rejected; held = open; loadCases(); }
    const reloadForms = pendingForms || shown === null;
    pendingForms = false;
    if (reloadForms) {
      version = shown = owner.version;
      showPrice(owner);
      showIdle(owner, status);
      showCap(owner);
    } else if (owner.version !== shown) {
      shown = owner.version;
      toast("设置在别处改过。保存前请先刷新页面。", true);
    }
  } catch (error) {
    if (seq !== refreshSeq) return;
    pendingForms = false;
    markIncomeStale();
    failed($("live"), error, () => refresh());
  } finally {
    if (seq === refreshSeq) timer = setTimeout(() => refresh(), working ? 1200 : 4000);
  }
}
// What one sees afterwards if an action took effect. [state of the page, what was sent] -> true, false, or null for not known.
const same = (now, wanted) => Object.entries(wanted).every(([k, v]) => k === "version" || JSON.stringify(now[k]) === JSON.stringify(v));
const onBoard = (o, name) => (o.listings || []).find(l => l.name === name);
const SEEN = {
  pause: ["暂停接单", s => s.status.paused], resume: ["恢复接单", s => !s.status.paused],
  price: ["修改价格", (s, b) => b.pricing ? same(s.owner.pricing || {}, b.pricing) : s.owner.price === b.price],
  idle: ["修改闲时策略", (s, b) => same(s.owner.idle || {}, b)],
  "idle-allow": ["授权闲时出售", s => Boolean(s.owner.idle && s.owner.idle.allowed)], "idle-revoke": ["撤销闲时授权", s => !(s.owner.idle && s.owner.idle.allowed)],
  publish: ["更新挂牌", (s, b) => s.owner.listings && (onBoard(s.owner, b.name) || {revision: 0}).revision > b.revision],
  withdraw: ["下架", (s, b) => s.owner.listings && (onBoard(s.owner, b.name) || {}).state !== "active"],
  recover: ["退回没有记录的订单", s => !s.status.recovery || !Object.values(s.status.recovery.waiting).includes("not_here")],
  limits: ["修改损失限额", (s, b) => Boolean(s.owner.limits) && s.owner.limits.max_loss === b.max_loss],
  collect: ["领取待领款项", s => s.owner.income && s.owner.income.earned.kept === "0"]};
function send(path, body = {}) {
  if (!SEEN[path]) return api(path, body);
  const [name, seen] = SEEN[path];
  return change(path, body, {name, again: () => refresh(true), happened: async () => {
    const now = await api("state"), done = seen(now, body);
    return done || done !== null && !now.owner.sending && now.owner.sending !== null ? Boolean(done) : null;
  }});
}

let liveText = "", incomeText = "";
function showLive(s, o) {
  // The listing can change without a new payment. Account for this in both panels,
  // including an old active listing that no longer applies in direct mode.
  const open = Boolean(s.quotes.open && (!s.fleet || s.fleet.confirmed));
  const market = marketListingState(o, open);
  const orders = o.orders.map(x => ({...x, until: null}));
  const text = JSON.stringify([s.paused, s.quotes, s.recovery, s.capacity,
    s.fleet && {...s.fleet, as_of: Math.floor(s.fleet.as_of / 20)},
    s.idle && [s.idle.open, s.idle.reasons, s.idle.status_reasons, s.idle.releasing, s.idle.handoff_complete,
      s.idle.listing_changes_today, s.idle.listing_changes_limit, s.idle.listing_budget_exhausted],
    s.price.price, s.price.source, s.price.status, s.speed, s.queue,
    s.announced && s.announced.listings.map(x => ({...x, at: Math.floor(x.at / 10), valid_for_s: 0})),
    s.metered, s.staged, o.income && {...o.income, block: 0, as_of: 0}, o.idle, market, orders]);
  if (text !== liveText) {
    liveText = text;
    redraw($("live"), () => showState(s, o));
  }
  const incKey = JSON.stringify([o.income, s.staged, s.metered, orders, market.kind, open]);
  if (incKey !== incomeText) {
    incomeText = incKey;
    redraw($("income"), () => showIncome(s, o));
  }
}
function idleLine(s, i) {
  if (!i) return "只能手动接单";
  if (!i.enabled) return "关闭，手动接单";
  if (!i.allowed) return "开启，还没有授权";
  return s.idle && s.idle.open ? "条件满足，正在自动接单" : "已授权，条件还不满足";
}
function showState(s, o) {
  const root = $("live"), c = s.capacity;
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box), left = el("div", "row", null, top);
  el("h2", "", "接单状态", left);
  const alone = s.quotes.open && s.fleet && !s.fleet.confirmed, open = Boolean(s.quotes.open && !alone), marketInfo = marketListingState(o, open);
  left.append(pill(open ? "正在接单" : alone ? "断网，暂不接新单" : {paused: "已暂停", resuming: "正在恢复", checking: "对账中，暂不接新单", full: "订单已满"}[s.quotes.reason] || "未接单", open ? "green" : "amber"));
  left.append(pill(marketInfo.pill, marketInfo.cls));
  const buttons = el("div", "row", null, top);
  if (s.quotes.open || s.idle) button(buttons, "暂停接单", "danger", async () => {
    if (!await ask({title: "暂停接单", lines: [["在途订单", o.orders.filter(x => x.state !== "quoted").length + " 单"]], yes: "确认暂停", danger: true,
      warn: "已付款但未开始的订单会自动全额退款，正在推理的会照常完成。", agree: "我要停止接受新订单。"})) return;
    await send("pause"); await refresh(); toast("已暂停。");
  });
  if (s.paused) button(buttons, "恢复接单", "do", async () => {
    const said = await send("resume");
    await refresh(); toast(said.paused ? "已允许恢复。闲时条件满足后会自动开放。" : "已恢复接单。");
  });
  const kept = s.recovery ? Object.values(s.recovery.waiting) : [], missing = kept.filter(why => why === "not_here").length;
  if (s.recovery && !s.recovery.checked) note(box, "还没有和测试链核对完本机记录，核对后才接新单。旧单不受影响。", "amber");
  else if (kept.length) {
    note(box, (missing ? "链上有 " + missing + " 笔已付款的订单在本机没有记录，可能恢复了旧备份。" : "有 " + kept.length + " 笔已付款的订单在当前测试链上查不到。") + "处理前不接新单，旧单照常结算。", "amber");
    if (missing) button(el("div", "row", null, box), "全额退回并继续", "do", async () => {
      if (!await ask({title: "退回没有记录的订单", lines: [["订单", missing + " 笔"]], yes: "确认退回", warn: "款项全部退给买家，回答不会重做。", agree: "没有别的程序正在用同一把密钥处理这些订单。"})) return;
      await send("recover"); await refresh(); toast("已退回。");
    });
  }
  const idleInfo = s.idle ? idleReasonLabels(s.idle) : null;
  if (s.idle && !s.idle.open) {
    note(box, "闲时出售暂未开放：" + idleInfo.blocking.join("、") + "。", "amber");
    if (idleInfo.budgetExhausted) note(box, "今日自动挂牌/下架次数已达上限；该上限仅影响自动挂牌/下架，不决定是否暂停接单。", "amber");
  } else if (s.idle && idleInfo.budgetExhausted) {
    note(box, "自动接单已开放；今日自动挂牌/下架次数已达上限，仅暂停今天的自动挂牌/下架变更，不影响继续接单。", "amber");
  }
  tiles(box, [
    ["推理名额", c.inference.used + " / " + c.inference.limit, "运行中 / 上限"],
    ["已预留", String(c.inference.reserved), "为即将付款的买家保留"],
    ["空闲名额", String(c.inference.free), open ? "现在可以开工" : "暂未接单"],
    ["当前售价", s.price.price ? money(s.price.price) : "暂无", s.price.price ? COIN + "／次" + (s.price.source === "fallback" ? "，备用价：" + (NO_MARKET[s.price.status] || "行情不可用") : "") : NO_MARKET[s.price.status] || COIN + "／次"]]);
  const seats = c.inference, orders = c.open_orders;
  gauge(box, {label: "负载 " + (seats.limit ? Math.round((seats.used + seats.reserved) * 100 / seats.limit) : 0) + "%", max: seats.limit,
    parts: [[Math.min(seats.used, seats.limit), "teal", "推理 " + seats.used], [seats.reserved, "amber", "预留 " + seats.reserved]], rest: "空闲 " + seats.free});
  const more = el("a", "", "调整", null), idle = el("span", "", idleLine(s, o.idle) + " · ");
  more.href = "#idle";
  idle.append(more);
  const extraIdleRows = s.idle ? [["交还进度", idleHandoffText(s.idle, seats)], ["今日自动挂牌", idleBudgetText(s.idle, idleInfo.budgetExhausted)]] : [];
  pairs(box, [["未结订单", orders.used + " / 最多 " + orders.limit + " 单"], ["市场挂牌", marketInfo.text], ["闲时出售", idle], ...extraIdleRows]);
  if (s.announced) {
    const a = s.announced, p = s.speed, made = timed(p.simulated), count = p.answers ? (p.simulated ? "模拟后端，" : "") + "近一天 " + p.answers + " 次" + (p.answers < 20 ? "，满 20 次才有 P95" : "") : null;
    el("h3", "", "买家看到的挂牌声明", box);
    if (!a.offered) note(box, a.why === "direct" ? "直连不经过市场，没有挂牌。" : "没有开启 publish_load，所以不公开空位。买家仍可直接询问和下单。");
    else if (!a.listings.length) note(box, "现在没有有效挂牌。");
    else table(box, [{name: "挂牌"}, {name: "来源"}, {name: "更新时间"}, {name: "空位", right: true}, {name: "排队估时", right: true}], a.listings.map(x => [x.name,
      x.withdrawn ? "已撤下，正在告知买家" : "测试链第 " + x.revision + " 版，本机签名", since(x.at), x.withdrawn ? "—" : x.confirmed ? x.free + " / " + x.seats : pill("无法确认", "amber"),
      x.withdrawn ? "—" : wait(x.free, x.free_within_s) || "未知"]));
    pairs(box, [["首字延迟", figure(firstChar(p), made, count)], ["吞吐量", figure(flowOf(p), made, count)],
      ["是否告诉买家", p.published ? "是，按整点汇总" : "否，满 20 次并过整点后才公开"]]);
  }
  if (s.queue) showQueue(box, s.queue);
  if (s.fleet) {
    const f = s.fleet, whole = f.answering === f.machines, bar = el("div", "row spread", null, box);
    el("h3", "", "跨机容量", bar);
    button(bar, whole ? "模拟断网" : "恢复网络", whole ? "danger" : "plain", async () => {
      const said = await send("fleet", {cut: whole});
      await refresh();
      toast(!whole ? "网络已恢复，机器之间已重新核对空位。" : said.confirmed ? "已断开部分机器。这一侧仍是多数，继续接单。" : "已断开。这一侧不到半数，停止接新单。", whole && !said.confirmed);
    });
    pairs(box, seatLines(f));
    if (!f.confirmed) note(box, "联系不到超过半数的机器，不能确认空位，所以拒接新单。已占好位的订单照常完成。", "amber");
  }
}
const INCOME_SUMMARY_FORMAT = "peercompute.seller_income_summary";
const INCOME_SUMMARY_VERSION = 1;
const INCOME_DECIMALS = 6;
const MAX_UNIX_SECONDS = 8640000000000;
const INCOME_HEADING = "收益与待结算 · Earnings & Pending";
const INCOME_UNAVAILABLE_TEXT = "收益快照暂不可用（离线或加载失败），未知不以零替代 / Income snapshot unavailable (offline or load failed); unknown is not shown as 0.";
const INCOME_STALE_TEXT = "旧快照（离线或刷新失败）：当前数据可能已过期，已停用下载 / Stale snapshot (offline or refresh failed): data may be outdated; export disabled.";
const INCOME_EMPTY_TEXT = "暂无已结算收益记录 / No settled earnings yet";
const INCOME_FEE_RULE_TEXT = "市场单按 1% 向下取整扣维护费，直连免费 / Market 1% fee (floored per order), Direct 0% fee";
let incomeSummary = null, incomeStale = false, incomeHasSnapshot = false;

function readIncomeSummary(raw) {
  const own = (obj, k) => Object.prototype.hasOwnProperty.call(obj, k);
  const plainObj = v => Boolean(v) && typeof v === "object" && !Array.isArray(v);
  const safeUint = v => typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
  const unixSec = v => safeUint(v) && v <= MAX_UNIX_SECONDS;
  const microStr = v => typeof v === "string" && /^(0|[1-9]\d*)$/.test(v);
  if (!plainObj(raw) || !own(raw, "block") || !safeUint(raw.block) || !own(raw, "as_of") || !unixSec(raw.as_of)) return null;
  if (!own(raw, "earned") || !plainObj(raw.earned) || !own(raw, "waiting") || !plainObj(raw.waiting) || !own(raw, "working") || !plainObj(raw.working)) return null;
  const e = raw.earned, w = raw.waiting, k = raw.working;
  if (!own(e, "net") || !microStr(e.net) || !own(e, "last_day") || !microStr(e.last_day) || !own(e, "fee") || !microStr(e.fee) || !own(e, "kept") || !microStr(e.kept)) return null;
  if (!own(e, "orders") || !safeUint(e.orders) || !own(e, "rejected") || !safeUint(e.rejected) || !own(e, "refunded") || !safeUint(e.refunded)) return null;
  if (!own(w, "net") || !microStr(w.net) || !own(w, "orders") || !safeUint(w.orders) || !own(w, "claim_from") || !(w.claim_from === null || unixSec(w.claim_from))) return null;
  if (!own(k, "at_most") || !microStr(k.at_most) || !own(k, "orders") || !safeUint(k.orders)) return null;
  return {
    format: INCOME_SUMMARY_FORMAT,
    format_version: INCOME_SUMMARY_VERSION,
    asset: {
      name: COIN,
      simulated: true,
      decimals: INCOME_DECIMALS,
      amount_unit: "micro_unit",
      amount_encoding: "base10_integer_string",
    },
    snapshot: {
      as_of_unix: raw.as_of,
      as_of_iso: new Date(raw.as_of * 1000).toISOString(),
      block: raw.block,
    },
    earned: {
      net_micro: e.net,
      last_day_micro: e.last_day,
      fee_micro: e.fee,
      kept_owed_micro: e.kept,
      settled_orders: e.orders,
      rejected_orders: e.rejected,
      refunded_orders: e.refunded,
    },
    waiting: {
      net_micro: w.net,
      orders: w.orders,
      claim_from_unix: w.claim_from,
      claim_from_iso: w.claim_from === null ? null : new Date(w.claim_from * 1000).toISOString(),
    },
    working: {
      at_most_micro: k.at_most,
      orders: k.orders,
    },
    accounting_notes: {
      kept_owed_excluded_from_net: true,
      waiting_and_working_excluded_from_earned: true,
    },
  };
}
function renderIncomeHeader(box, summary) {
  const top = el("div", "row spread", null, box), head = el("div", "row", null, top);
  el("h2", "", INCOME_HEADING, head);
  const exportBtn = el("button", "plain", "下载收益摘要", head);
  exportBtn.type = "button";
  exportBtn.id = "export-income";
  exportBtn.disabled = !summary;
  exportBtn.addEventListener("click", downloadIncomeSummary);
  el("span", "small dim", summary ? "截至区块 #" + summary.snapshot.block + " · " + moment(summary.snapshot.as_of_unix) + " / As of block #" + summary.snapshot.block : "", top);
}
function renderIncomeUnavailable(root, bannerText, noteText) {
  incomeSummary = null;
  incomeHasSnapshot = false;
  root.replaceChildren();
  const box = el("div", "panel stack", null, root);
  renderIncomeHeader(box, null);
  note(box, bannerText, "amber").setAttribute("role", "status");
  el("p", "small dim", noteText || "暂无有效收益快照，暂不可下载收益摘要。 / No valid income snapshot; export disabled.", box).id = "export-income-note";
  return box;
}
function markIncomeStale() {
  incomeSummary = null;
  incomeStale = true;
  incomeText = "";
  const root = $("income");
  if (!incomeHasSnapshot) {
    if (root) renderIncomeUnavailable(root, INCOME_UNAVAILABLE_TEXT);
    return;
  }
  const btn = $("export-income");
  if (btn) btn.disabled = true;
  const noteNode = $("export-income-note");
  if (noteNode) noteNode.textContent = "连接已断开，当前显示的是旧快照，已停用下载以避免导出失效数据。恢复连接并刷新后再试。 / Disconnected: showing stale snapshot; export disabled.";
  if (root) {
    const target = root.firstElementChild || root;
    const first = target.firstElementChild;
    if (!first || first.id !== "income-stale-banner") {
      const banner = el("p", "note amber", INCOME_STALE_TEXT);
      banner.id = "income-stale-banner";
      banner.setAttribute("role", "status");
      target.prepend(banner);
    }
  }
}
function downloadIncomeSummary() {
  if (incomeStale || !incomeSummary) return;
  const payload = JSON.stringify(incomeSummary, null, 2) + "\n";
  const stamp = incomeSummary.snapshot.as_of_iso.replace(/[-:]/g, "").replace(/\.\d+Z$/, "Z");
  const filename = "peercompute-income-summary-b" + incomeSummary.snapshot.block + "-" + stamp + ".json";
  const url = URL.createObjectURL(new Blob([payload], {type: "application/json;charset=utf-8"}));
  const link = el("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  toast("已下载收益摘要（含金额汇总，请妥善保管）。");
}

// Three figures that are never added up: what arrived, what waits for the buyer, and what is still being worked on.
function showIncome(s, o) {
  const root = $("income"), raw = o.income, summary = incomeStale ? null : readIncomeSummary(raw);
  incomeSummary = summary;
  let box;
  if (incomeStale) {
    box = renderIncomeUnavailable(root, INCOME_STALE_TEXT, "连接已断开，当前显示的是旧快照，已停用下载以避免导出失效数据。恢复连接并刷新后再试。 / Disconnected: showing stale snapshot; export disabled.");
  } else if (raw == null) {
    box = renderIncomeUnavailable(root, "暂时读不到测试链上的收益记录。订单不受影响，会自动重试。 " + INCOME_UNAVAILABLE_TEXT);
  } else if (!summary) {
    box = renderIncomeUnavailable(root, "收益快照字段异常，暂不展示或下载，避免误报为零。请稍后刷新核对。 " + INCOME_UNAVAILABLE_TEXT, "当前快照字段异常，已停用收益摘要下载，不以零替代。 / Malformed snapshot; export disabled.");
  } else {
    incomeHasSnapshot = true;
    root.replaceChildren();
    box = el("div", "panel stack", null, root);
    renderIncomeHeader(box, summary);
    const e = summary.earned, w = summary.waiting, k = summary.working;
    const isEmpty = e.settled_orders === 0 && e.rejected_orders === 0 && e.refunded_orders === 0
      && w.orders === 0 && k.orders === 0
      && e.net_micro === "0" && e.last_day_micro === "0" && e.fee_micro === "0" && e.kept_owed_micro === "0"
      && w.net_micro === "0" && k.at_most_micro === "0";
    if (isEmpty) note(box, INCOME_EMPTY_TEXT).setAttribute("role", "status");
    tiles(box, [
      ["累计净收益 · Cumulative net", money(e.net_micro), COIN + "，已扣维护费 " + money(e.fee_micro)],
      ["最近 24 小时净收益 · Last 24h net", money(e.last_day_micro), COIN],
      ["待结算 · Pending", money(w.net_micro), COIN + "，" + w.orders + " 单等买家决定" + (w.claim_from_unix !== null ? "；最早 " + moment(w.claim_from_unix) + " 后可自行收款" : "")],
      ["处理中，最多可得 · In progress (max)", money(k.at_most_micro), COIN + "，" + k.orders + " 单"]]);
    const line = el("p", "small dim", "已结算 " + e.settled_orders + " 单 · 被拒收 " + e.rejected_orders + " 单 · 已退款 " + e.refunded_orders + " 单。待结算和处理中都不是收入：买家仍可能拒收，没交付会全额退款。", box);
    el("p", "small dim", INCOME_FEE_RULE_TEXT, box).id = "income-fee-rule";
    if (BigInt(e.kept_owed_micro)) {
      note(box, "有 " + usd(e.kept_owed_micro) + " 没能转给你（可能当时币被暂停，或账户被冻结），没有算进已到账。款项由合约替你留着，只能转到你的地址。", "amber");
      button(el("div", "row", null, box), "领取待领款项", "do", async () => { const said = await send("collect"); toast(said.collected.length ? "已领取。" : "没有待领款项，可能已经领取过。"); await refresh(); }).id = "collect";
    }
    if (e.rejected_orders) { const go = el("a", "", "去看拒收与申诉", null); go.href = "#cases"; line.append(" ", go); }
    el("p", "small dim", "收益摘要仅在本地生成 JSON，不含地址、节点、订单或提示词；文件含金额汇总，请妥善保管。", box).id = "export-income-note";
  }
  if (s.staged) {
    el("h3", "", "按量订单", box);
    const m = s.staged.offered;
    note(box, m ? "每千字符 输入 " + money(m.input_price) + "，输出 " + money(m.output_price) + " " + COIN + "。买家边收边确认，未确认的内容最多 " + m.step + " 字符；等 " + m.patience + " 秒没有确认就停止写。" : "已停止按量接单，未结订单继续处理。");
    if (s.staged.orders.length) table(box, [{name: "订单"}, {name: "状态"}, {name: "买家"}, {name: "输出 / 上限", right: true}, {name: "买家已确认", right: true}, {name: "已保住", right: true}, {name: "争议最多少收", right: true}, {name: "字符/秒", right: true}, {name: "已用 / 最高", right: true}],
      s.staged.orders.map(x => [brief(x.order), pill(...(METERED[x.state] || ["未知", ""])), x.buyer + "…", x.output_units + " / " + x.max_output, x.confirmed_units, money(x.secured), money(x.at_risk),
        x.chars_per_s ?? "—", money(x.charge) + " / " + money(x.cap)]));
  }
  if (s.metered && (!s.staged || s.metered.orders.length)) {
    el("h3", "", s.staged ? "按量订单（旧规则）" : "按量订单", box);
    const m = s.metered.offered;
    note(box, m ? "每千字符 输入 " + money(m.input_price) + "，输出 " + money(m.output_price) + " " + COIN + "。以字符计数，不超过买家锁定的最高支出。" + (s.staged ? "只用于不能分段确认的旧版买家，拒收时最多少收一半。" : "") : "已停止按量接单，未结订单继续处理。");
    if (s.metered.orders.length) table(box, [{name: "订单"}, {name: "状态"}, {name: "买家"}, {name: "输出 / 上限", right: true}, {name: "首字延迟", right: true}, {name: "字符/秒", right: true}, {name: "已用 / 最高", right: true}, {name: "维护费", right: true}],
      s.metered.orders.map(x => [brief(x.order), pill(...(METERED[x.state] || ["未知", ""])), x.buyer + "…", x.output_units + " / " + x.max_output,
        quick(x.first_ms), x.chars_per_s ?? "—", money(x.charge) + " / " + money(x.cap), money(x.fee)]));
  }
  el("h3", "", s.metered || s.staged ? "固定价在途订单" : "在途订单", box);
  if (o.orders.length) table(box, [{name: "订单"}, {name: "状态"}, {name: "买家"}, {name: "金额", right: true}, {name: "维护费", right: true}, {name: "预计净得", right: true}, {name: "截止时间"}],
    o.orders.map(x => [brief(x.order), pill(...(ORDER[x.state] || ["未知", ""])), x.buyer + "…", money(x.amount), money(x.fee), money(x.net), x.until ? moment(x.until) : "—"]));
  else {
    const alone = s.quotes.open && s.fleet && !s.fleet.confirmed, open = Boolean(s.quotes.open && !alone), marketInfo = marketListingState(o, open);
    const emptyText = {
      listed: open ? "没有在途订单。有买家付款后会出现在这里。" : "没有在途订单。当前暂不接新单。",
      unlisted: open ? "没有在途订单。当前未在市场挂牌，市场列表看不到你；但本机仍在接单，已知直连地址的买家仍可下单。" : "没有在途订单。当前未在市场挂牌，且暂不接新单。",
      unknown: open ? "没有在途订单。当前无法核实市场挂牌状态；本机仍在接单，已知直连地址的买家仍可下单。" : "没有在途订单。当前无法核实市场挂牌状态，且暂不接新单。",
      direct: open ? "没有在途订单。直连模式无市场挂牌，有买家通过直连付款后会出现在这里。" : "没有在途订单。直连模式无市场挂牌，当前暂不接新单。"
    }[marketInfo.kind];
    el("p", "empty", emptyText, box);
  }
}

function showQueue(box, q) {
  const c = q.card, p = q.past, made = timed(q.simulated);
  el("h3", "", c ? "一张显卡，多个模型" : "开工预测", box);
  if (c) table(box, [{name: "模型"}, {name: "状态"}, {name: "显存", right: true}, {name: "运行中", right: true}, {name: "已预留", right: true}], c.models.map(m => [
    m.name + (m.own ? "（本程序）" : ""), pill(m.loading_s ? "装载中，还需 " + m.loading_s + " 秒" : m.running ? "运行中" : "已装载", m.loading_s ? "amber" : "green"),
    m.gb + " GB", m.running, m.reserved]));
  pairs(box, [...(c ? [["可用显存", figure(c.usable_gb + " / " + c.memory_gb + " GB", ["simulated"])], ["共用名额", String(c.seats)]] : []),
    ["现在来一单", figure(startLine(q.now), ["simulated"].slice(q.simulated ? 0 : 1), "预测，不是排位")],
    ["近一天等待", p ? figure(waitsLine(p, q.simulated), made, p.answers + " 次" + (p.answers < 20 ? "，满 20 次才有 P95" : "") + (c ? "，其中 " + p.switches_percent + "% 等过装载" : "")) : figure(null, [], "本次启动后还没有订单")]]);
}

function field(parent, name, value, hint) {
  const label = el("label", "", name, parent), input = el("input", "", null, label);
  input.value = value ?? "";
  input.autocomplete = "off";
  if (hint) input.placeholder = hint;
  return input;
}
const whole = (input, name) => {
  if (!/^\d{1,9}$/.test(input.value.trim())) throw new Error(name + "须为整数。");
  return Number(input.value);
};
const decimal = (input, name) => {
  if (!/^\d{1,7}(\.\d{1,3})?$/.test(input.value.trim())) throw new Error(name + "须为数字。");
  return Number(input.value);
};
const coins = (input, name) => { const n = units(input.value); if (!n) throw new Error(name + "须为大于 0 的金额，最多 6 位小数。"); return n; };
const percent = (input, name) => {
  if (!/^\d{1,3}(\.\d{1,2})?$/.test(input.value.trim()) || Number(input.value) > 100) throw new Error(name + "须在 0 到 100 之间，最多两位小数。");
  return Math.round(Number(input.value) * 100);
};
function showPrice(o) {
  const root = $("price"), p = o.pricing;
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), form = [];
  el("h2", "", "价格", box);
  const grid = el("div", "fields", null, box);
  let read;
  if (!p) {
    const price = field(grid, "固定价（" + COIN + "／次）", money(o.price));
    read = () => { const n = coins(price, "价格"); return [{price: n, pricing: null}, [["新价格", usd(n)], ["原价格", usd(o.price)]]]; };
  } else {
    const label = el("label", "", "基准", grid), mode = el("select", "", null, label);
    for (const [value, text] of [["guarded", "跟随市价，加强保护（推荐）"], ["market", "跟随市价，原规则"], ["anchor", "我的价格，上下浮动"]]) { const x = el("option", "", text, mode); x.value = value; }
    mode.value = p.guarded ? "guarded" : p.mode;
    const anchor = field(grid, "锚价（" + COIN + "）", p.anchor && money(p.anchor), "仅“我的价格”方式需要");
    const spare = field(grid, "备用价（" + COIN + "，可不填）", p.fallback && money(p.fallback), "仅加强保护方式可用。行情不足时按此价卖，不填则暂停");
    const floor = field(grid, "底价（" + COIN + "）", money(p.floor)), cap = field(grid, "封顶（" + COIN + "）", money(p.cap));
    const up = field(grid, "最多上浮（%）", p.up_bps / 100), down = field(grid, "最多下浮（%）", p.down_bps / 100);
    const cut = field(grid, "自动让价上限（%）", p.negotiate_bps / 100);
    const sync = () => { anchor.disabled = mode.value !== "anchor"; spare.disabled = mode.value !== "guarded"; };
    mode.addEventListener("change", sync);
    sync();
    read = () => {
      const strict = mode.value === "guarded", said = {mode: mode.value === "anchor" ? "anchor" : "market", guarded: strict,
        fallback: strict && spare.value.trim() ? coins(spare, "备用价") : null, anchor: mode.value === "anchor" ? coins(anchor, "锚价") : null, floor: coins(floor, "底价"), cap: coins(cap, "封顶"),
        up_bps: percent(up, "上浮"), down_bps: percent(down, "下浮"), negotiate_bps: percent(cut, "让价")};
      if (BigInt(said.floor) > BigInt(said.cap)) throw new Error("底价不能高于封顶。");
      if (said.fallback && (BigInt(said.fallback) < BigInt(said.floor) || BigInt(said.fallback) > BigInt(said.cap))) throw new Error("备用价须在底价和封顶之间。");
      return [{price: null, pricing: said}, [["方式", mode.selectedOptions[0].textContent], ["锚价", said.anchor && usd(said.anchor)], ["备用价", !strict ? null : said.fallback ? usd(said.fallback) : "不设，行情不足时暂停接单"], ["底价", usd(said.floor)], ["封顶", usd(said.cap)],
        ["浮动", "+" + up.value + "% ／ −" + down.value + "%"], ["自动让价", cut.value + "%"]]];
    };
    el("p", "dim small", "自动让价上限不会公开。底价、封顶、备用价和浮动幅度会写进挂牌。成交过的订单不受改价影响。", box);
  }
  button(box, "核对并保存价格", "do", async () => {
    const [body, lines] = read();
    if (!await ask({title: "修改价格", lines, yes: "保存并更新挂牌", agree: "我同意按新价格接受新订单。",
      warn: "会写入配置文件，并向测试链发送挂牌更新。" + (o.idle && o.idle.enabled ? "闲时授权会失效，需要重新授权。" : "")})) return;
    const said = await send("price", {version, ...body}), bad = said.listings.filter(l => l.updated === false), open = said.listings.some(l => l.updated === null);
    await refresh(true); toast(open ? "价格已保存，挂牌是否更新待核实。请稍后看“我的挂牌”是否与设置一致，再决定是否重新挂牌。" : bad.length ? "价格已保存，但挂牌没有更新。买家暂时无法下单，请在下方重新挂牌。" : "价格已生效，更新了 " + said.listings.length + " 个挂牌。", open || bad.length > 0);
  });
}
function showIdle(o, s) {
  const root = $("idle"), i = o.idle;
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box);
  el("h2", "", "闲时出售", top);
  if (!i) { note(box, "配置文件没有 [idle] 段，因此只能手动接单。写法见 docs/idle.zh-CN.md。"); return; }
  top.append(pill(!i.enabled ? "未开启" : i.allowed ? "已授权" : "等待授权", i.enabled && i.allowed ? "green" : i.enabled ? "amber" : ""));
  note(box, "这里只读取模拟信号，不读取真实的电脑状态。", "amber");
  const label = el("label", "check", null, box), on = el("input", "", null, label);
  on.type = "checkbox"; on.checked = i.enabled;
  el("span", "", "只在我不用电脑时接单", label);
  const grid = el("div", "fields", null, box);
  const wait = field(grid, "空闲多久后开始（秒）", i.min_idle_seconds), settle = field(grid, "条件稳定多久（秒）", i.settle_seconds);
  const vram = field(grid, "至少可用显存（GB）", i.min_vram_gb), power = field(grid, "功耗上限（W）", i.max_power_w), heat = field(grid, "温度上限（℃）", i.max_temperature_c);
  const hours = field(box, "允许的时段（用逗号分隔，留空为全天）", i.hours.join(", "), "22:00-08:00");
  const row = el("div", "row", null, box);
  button(row, "保存闲时策略", "do", async () => {
    const body = {version, enabled: on.checked, min_idle_seconds: whole(wait, "空闲时间"), settle_seconds: whole(settle, "稳定时间"),
      min_vram_gb: decimal(vram, "显存"), max_power_w: decimal(power, "功耗"), max_temperature_c: decimal(heat, "温度"),
      hours: hours.value.split(/[,，]/).map(t => t.trim()).filter(Boolean)};
    if (!await ask({title: "修改闲时策略", lines: [["闲时出售", on.checked ? "开启" : "关闭"], ["时段", body.hours.join("，") || "全天"]], yes: "保存", agree: "我要保存这些设置。",
      warn: on.checked ? "保存后先停止接单，需要再点一次授权才会开始。" : i.enabled ? "关闭后保持暂停，需要你手动恢复接单。" : null})) return;
    await send("idle", body); await refresh(true); toast("闲时策略已保存。");
  });
  if (i.enabled && !i.allowed) button(row, "授权闲时出售", "plain", async () => {
    if (!await ask({title: "授权闲时出售", lines: [["时段", i.hours.join("，") || "全天"], ["当前售价", usd(s.price.price)]], yes: "授权", agree: "条件满足时，程序可以自动接单、挂牌和下架。",
      warn: "挂牌和下架的时间会公开在测试链上。改动价格或策略后需要重新授权。"})) return;
    await send("idle-allow", {version, agreed: true}); await refresh(true); toast("已授权。");
  });
  if (i.enabled && i.allowed) button(row, "撤销授权", "danger", async () => { await send("idle-revoke"); await refresh(true); toast("已撤销，立即停止接单。"); });
}
// What one order may cost the seller in a dispute. Every number comes from the seller's program, which enforces the limit.
const SALES = {fixed: "固定价", staged: "按量（分段确认）", metered: "按量（旧规则）"};
const sellable = k => k.fits ? ["都能接", "green"] : k.smallest_fits ? ["只接较小的", "amber"] : ["一单也接不了", "red"];
function showCapNow(o) {
  const root = $("cap-now"), {max_loss, now} = o.limits, kinds = Object.entries(now);
  root.replaceChildren();
  if (!kinds.length) { note(root, "现在没有可以出售的方式。"); return; }
  table(root, [{name: "出售方式"}, {name: "最大一单最多损失（" + COIN + "）", right: true}, {name: "按限额"}], kinds.map(([kind, k]) =>
    [(SALES[kind] || "其他") + (kind === "fixed" && o.pricing ? "（按封顶价算）" : ""), k.seller == null ? "算不出" : money(k.seller), max_loss == null ? "没有限额，都接" : pill(...sellable(k))]));
  const none = max_loss == null ? [] : kinds.filter(([, k]) => !k.fits && !k.smallest_fits);
  if (none.length === kinds.length) note(root, "按这个限额，现在一单也卖不出去。请提高限额，或降低价格、缩短每段长度。", "red").setAttribute("role", "status");
  else if (none.length) note(root, "按这个限额，" + none.map(([kind]) => SALES[kind]).join("、") + "接不了任何订单。", "amber");
}
function showCap(o) {
  const root = $("cap");
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box);
  el("h2", "", "每单损失限额", top);
  if (!o.limits) { note(box, "这个卖家程序的版本还不支持损失限额。"); return; }
  const old = o.limits.max_loss;
  top.append(pill(old == null ? "没有设置" : usd(old), old == null ? "" : "green"));
  el("p", "dim small", "买家拒收或少认字数时，一单最多会让你少收多少，按扣维护费前算。超过限额的新订单，在报价和预留名额前就会拒绝。", box);
  const now = el("div", "stack", null, box);
  now.id = "cap-now";
  showCapNow(o);
  const most = field(el("div", "fields", null, box), "一单最多损失（" + COIN + "）", old == null ? "" : money(old), "不填则不限制");
  most.id = "cap-most"; most.inputMode = "decimal";
  most.addEventListener("input", () => most.setAttribute("aria-invalid", "false"));
  note(box, "限额不会公开，买家只会知道这一单超过了。已付款的订单不受影响，照常完成和结算。限额只管钱，不能证明买家说的是真话。");
  const row = el("div", "row", null, box), save = async max_loss => {
    if (!await ask({title: max_loss == null ? "移除损失限额" : "修改损失限额", lines: [["新限额", max_loss == null ? "不限制" : usd(max_loss)], ["原限额", old == null ? "没有设置" : usd(old)],
      ...(max_loss == null ? [] : Object.entries(o.limits.now).map(([kind, k]) => [SALES[kind] || "其他", k.seller == null ? "算不出，不接" : "最大一单 " + money(k.seller) + (BigInt(k.seller) <= BigInt(max_loss) ? "，在限额内" : "，超过限额")]))],
      yes: max_loss == null ? "移除限额" : "保存限额", agree: "我同意从现在起按这个限额接受新订单。",
      warn: "会写入配置文件。已付款的订单不受影响。" + (o.idle && o.idle.enabled ? "闲时授权会失效，需要重新授权。" : "")})) return;
    await send("limits", {version, max_loss}); await refresh(true); toast(max_loss == null ? "限额已移除。" : "限额已保存，只管新订单。");
  };
  button(row, "核对并保存限额", "do", () => {
    const text = most.value.trim(), n = /^0+(\.0{1,6})?$/.test(text) ? "0" : units(text);  // 0: only orders without any loss
    most.setAttribute("aria-invalid", String(!n));
    if (!n) { most.focus(); throw new Error("限额请填 0 或更大的金额，最多 6 位小数。"); }
    return save(n);
  });
  if (old != null) button(row, "移除限额", "danger", () => save(null));
}
let listText = "";
function showListings(o) {
  const text = JSON.stringify([o.market, o.listings]);
  if (text === listText) return;
  listText = text;
  const root = $("listings");
  root.replaceChildren();
  const box = el("div", "panel stack", null, root);
  el("h2", "", "我的挂牌", box);
  if (!o.market) { note(box, "卖家程序没有加 --market，只接受直连订单，不收维护费，也没有挂牌。"); return; }
  if (o.listings === null) { note(box, "暂时读不到测试链上的挂牌。", "red"); return; }
  const renew = async name => { await send("publish", {name, lifetime: 86400, revision: (onBoard(o, name) || {revision: 0}).revision}); await refresh(); toast("挂牌已更新，有效期 24 小时。"); };
  if (o.listings.length) table(box, [{name: "名称"}, {name: "状态"}, {name: "内容"}, {name: "有效期至"}, {name: "操作"}], o.listings.map(l => {
    const row = el("span", "row"), guarded = o.idle && o.idle.enabled && o.idle.listing === l.name;
    if (guarded) el("span", "dim", "由闲时策略管理", row);
    else {
      button(row, l.state === "active" ? "续期并更新" : "重新挂牌", "plain", () => renew(l.name));
      if (l.state === "active") button(row, "下架", "danger", async () => { await send("withdraw", {name: l.name}); await refresh(); toast("已下架。已签出的报价仍有效。"); });
    }
    return [l.name, pill(l.state === "active" ? "有效" : l.state === "expired" ? "已过期" : "已下架", l.state === "active" ? "green" : ""),
      pill(l.up_to_date ? "与设置一致" : "与设置不符，买家无法下单", l.up_to_date ? "" : "red"), moment(l.expires_at), row];
  }));
  else note(box, "还没有挂牌，买家在市场上看不到你。");
  const row = el("div", "row", null, box), name = field(row, "新挂牌名称（小写字母、数字、连字符）", "", "例如 chat");
  button(row, "挂牌 24 小时", "do", () => { if (!/^[a-z0-9][a-z0-9-]{0,39}$/.test(name.value)) throw new Error("名称格式不对。"); return renew(name.value); });
}
refresh(true).then(() => { if (known === null) return loadCases(); });
