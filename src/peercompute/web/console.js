"use strict";
const ORDER = {quoted: ["已报价，未付款", ""], reserved: ["已预留名额", "amber"], paid: ["已付款，待处理", "amber"], running: ["推理中", "green"],
  done: ["已出结果，待结算", "green"], failed: ["处理失败，退款中", "red"]};
const REASONS = {"no fresh signal": "没有新的电脑状态信号", "owner is active": "你正在使用电脑", "not idle for long enough": "空闲时间还不够",
  "other work on this computer": "有其他任务在运行", "too little graphics memory": "可用显存不足", "too much power": "功耗过高", "too hot": "温度过高",
  "outside the hours": "不在允许的时段", "waiting for a steady state": "条件已满足，正在等待稳定", "the shared hardware is in use": "共用的硬件正忙",
  "paused by the owner, or the chain cannot be reached": "你已手动暂停，或测试链连不上", "starting": "正在启动",
  "the owner has not allowed it, or changed the configuration since": "你还没有授权，或授权后改过设置"};
let version = null, shown = null, timer = null;

async function refresh(forms) {
  clearTimeout(timer);
  try {
    const {status, owner} = await api("state");
    $("who").textContent = "余额 " + usd(status.balance) + " · 卖家地址 " + brief(status.seller);
    showLive(status, owner);
    showListings(owner);
    if (forms || shown === null) {
      version = shown = owner.version;
      showPrice(owner);
      showIdle(owner, status);
    } else if (owner.version !== shown) {
      shown = owner.version;
      toast("设置在别处改过。保存前请先刷新页面。", true);
    }
  } finally {
    timer = setTimeout(() => refresh().catch(e => toast(e.message, true)), 4000);
  }
}
const send = (path, body) => api(path, body || {});

let liveText = "";
function showLive(s, o) {
  const text = JSON.stringify([s.paused, s.quotes, s.capacity, s.idle && [s.idle.open, s.idle.reasons], s.price.price, o.orders.map(x => ({...x, until: null}))]);
  if (text === liveText) return;
  liveText = text;
  const root = $("live"), c = s.capacity;
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box), left = el("div", "row", null, top);
  el("h2", "", "接单状态", left);
  left.append(pill(s.quotes.open ? "正在接单" : {paused: "已暂停", resuming: "正在恢复", full: "订单已满"}[s.quotes.reason] || "未接单", s.quotes.open ? "green" : "amber"));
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
  if (s.idle && !s.idle.open) note(box, "闲时出售暂未开放：" + s.idle.reasons.map(r => REASONS[r] || "条件不满足").join("、") + "。", "amber");
  const tiles = el("div", "tiles", null, box);
  for (const [name, value, hint] of [
    ["推理名额", c.inference.used + " / " + c.inference.limit, "运行中 / 上限"],
    ["已预留", String(c.inference.reserved), "为即将付款的买家保留"],
    ["空闲名额", String(c.inference.free), s.quotes.open ? "现在可以开工" : "暂未接单"],
    ["当前售价", s.price.price ? money(s.price.price) : "暂无", "mUSD／次"]]) {
    const t = el("div", "panel tile", null, tiles);
    el("small", "dim", name, t); el("div", "big num", value, t); el("small", "dim", hint, t);
  }
  el("h3", "", "在途订单", box);
  if (o.orders.length) table(box, [{name: "订单"}, {name: "状态"}, {name: "买家"}, {name: "金额", right: true}, {name: "维护费", right: true}, {name: "预计净得", right: true}, {name: "截止时间"}],
    o.orders.map(x => [brief(x.order), pill(...(ORDER[x.state] || ["未知", ""])), x.buyer + "…", money(x.amount), money(x.fee), money(x.net), x.until ? moment(x.until) : "—"]));
  else note(box, "没有在途订单。");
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
    const price = field(grid, "固定价（mUSD／次）", money(o.price));
    read = () => { const n = coins(price, "价格"); return [{price: n, pricing: null}, [["新价格", usd(n)], ["原价格", usd(o.price)]]]; };
  } else {
    const label = el("label", "", "基准", grid), mode = el("select", "", null, label);
    for (const [value, text] of [["market", "跟随市场成交"], ["anchor", "我的锚价"]]) { const x = el("option", "", text, mode); x.value = value; }
    mode.value = p.mode;
    const anchor = field(grid, "锚价（mUSD）", p.anchor && money(p.anchor), "仅锚价模式需要");
    const floor = field(grid, "底价（mUSD）", money(p.floor)), cap = field(grid, "封顶（mUSD）", money(p.cap));
    const up = field(grid, "最多上浮（%）", p.up_bps / 100), down = field(grid, "最多下浮（%）", p.down_bps / 100);
    const cut = field(grid, "自动让价上限（%）", p.negotiate_bps / 100);
    const sync = () => { anchor.disabled = mode.value !== "anchor"; };
    mode.addEventListener("change", sync);
    sync();
    read = () => {
      const said = {mode: mode.value, anchor: mode.value === "anchor" ? coins(anchor, "锚价") : null, floor: coins(floor, "底价"), cap: coins(cap, "封顶"),
        up_bps: percent(up, "上浮"), down_bps: percent(down, "下浮"), negotiate_bps: percent(cut, "让价")};
      if (BigInt(said.floor) > BigInt(said.cap)) throw new Error("底价不能高于封顶。");
      return [{price: null, pricing: said}, [["锚价", said.anchor && usd(said.anchor)], ["底价", usd(said.floor)], ["封顶", usd(said.cap)],
        ["浮动", "+" + up.value + "% ／ −" + down.value + "%"], ["自动让价", cut.value + "%"]]];
    };
    el("p", "dim small", "自动让价上限不会公开。底价、封顶和浮动幅度会写进挂牌。", box);
  }
  button(box, "核对并保存价格", "do", async () => {
    const [body, lines] = read();
    if (!await ask({title: "修改价格", lines, yes: "保存并更新挂牌", agree: "我同意按新价格接受新订单。",
      warn: "会写入配置文件，并向测试链发送挂牌更新。" + (o.idle && o.idle.enabled ? "闲时授权会失效，需要重新授权。" : "")})) return;
    const said = await send("price", {version, ...body}), bad = said.listings.filter(l => !l.updated);
    await refresh(true); toast(bad.length ? "价格已保存，但挂牌没有更新。买家暂时无法下单，请在下方重新挂牌。" : "价格已生效，更新了 " + said.listings.length + " 个挂牌。", bad.length > 0);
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
  const renew = async name => { await send("publish", {name, lifetime: 86400}); await refresh(); toast("挂牌已更新，有效期 24 小时。"); };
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
async function loadCases() {
  const found = await api("cases"), root = $("cases");
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box);
  el("h2", "", "被拒收的订单与申诉（演练）", top);
  button(top, "刷新", "plain", loadCases);
  if (!found.orders) { note(box, "这条测试链没有争议登记合约，不能登记申诉。"); return; }
  note(box, "申诉只公开订单号和摘要，正文留在本机。它不会改变已分配的款项，也不会直接改变评分。");
  if (!found.orders.length) { note(box, "没有被拒收的订单。"); return; }
  const enter = async (o, entry, words) => {
    const said = await ask({...words, lines: [["订单号", brief(o.order)], ["金额", usd(o.amount)], ["款项", "不变"]]});
    if (!said) return;
    const done = await send("appeal", {order: o.order, entry, text: said.text, with_answer: said.extra, agreed: true});
    await loadCases();
    toast(done.already ? "之前已经登记过，没有重复登记。" : "已登记。正文只保存在本机。");
  };
  table(box, [{name: "订单"}, {name: "金额", right: true}, {name: "状态"}, {name: "登记"}, {name: "操作"}], found.orders.map(o => {
    const row = el("span", "row"), has = kind => o.entries.some(e => e.entry === kind);
    if (o.status === "no appeal") button(row, "申诉", "plain", () => enter(o, "appeal", {title: "对拒收提出申诉", write: "申诉理由（只留在本机）", yes: "登记申诉", agree: "公开这次申诉的摘要。",
      extra: "把交付的结果一起存进本机文件，便于以后交给复核方", warn: "每单只能申诉一次。申诉不会退回款项，也不判定谁有错。"}));
    else if (has("appeal") && !has("appeal-withdrawal")) button(row, "撤回申诉", "danger", () => enter(o, "appeal-withdrawal", {title: "撤回申诉", write: "撤回原因（只留在本机）", yes: "确认撤回", danger: true,
      agree: "撤回后不能再次申诉。"}));
    return [brief(o.order), money(o.amount), pill(...STATUS[o.status]), o.entries.map(e => ENTRIES[e.entry]).join("、") || "—", row];
  }));
  if (found.total > found.orders.length) el("p", "dim small", "只显示最近 " + found.orders.length + " 单，共 " + found.total + " 单。", box);
}
refresh(true).then(loadCases).catch(e => toast(e.message, true));
