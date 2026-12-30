"use strict";
// The market: one table on a wide screen, cards on a narrow one, from the same elements. Up to three offers side by side.
const HEADS = [["name", "模型和卖家"], ["price", "单价"], ["total", "预估总价"], ["free", "可用量"], ["first", "首字延迟"], ["flow", "吞吐"], ["queue", "排队"], ["score", "信用依据"]];
const LARGE_FIRST = ["free", "flow", "score"], MOST = 3;
const opened = new Set(), chosen = new Set();
let turned = false;  // the order of the chosen column the other way round

// -- what the buyer wants to ask, only for the estimate ------------------------------------------------
function lengths() {
  const read = (id, least) => {
    const text = $(id).value.trim(), n = /^\d{1,7}$/.test(text) && Number(text) >= least ? Number(text) : null;
    $(id).setAttribute("aria-invalid", String(n == null));
    return n;
  };
  return {asked: read("f-asked", 0), answer: read("f-answer", 1)};
}
// What one question would cost: a price for each use is the same for any length, a price by use depends on it.
function estimate(r, wish) {
  const m = r.metered, fits = m && wish.asked != null && wish.answer != null && wish.answer <= m.max_output && wish.asked <= m.max_input;
  const use = fits ? highest(m, wish.asked, wish.answer) : null, once = BigInt(r.price);
  if (use != null && (use < once || $("f-use").checked)) return {cost: use, way: "按量", other: "按次 " + money(once)};
  return {cost: once, way: "按次", other: use != null ? "按量约 " + money(use) : m ? wish.answer == null || wish.asked == null ? "字数填错，按量无法估算" : "超过按量长度上限" : null};
}

// -- the cells, for the table and for the comparison ---------------------------------------------------
function cell(value, unit, kinds, more) {
  const node = el("span", "cell"), line = el("span", value == null ? "n none" : "n", value == null ? "未知" : value, node);
  if (value == null) return line.remove(), node.append(mark("unknown")), node;
  const under = el("span", "under", null, node);
  if (unit) el("span", "", unit, under);
  for (const kind of kinds) under.append(mark(kind));
  if (more) el("span", "under", more, node);
  return node;
}
const shown_ = kinds => [...new Set((kinds || []).map(k => k === "statement" ? "seller" : k))];  // signed by the seller is still what the seller says
const CELLS = {
  price: r => cell(money(r.price), "／次", ["chain"], r.metered ? "千字符 入 " + money(r.metered.input_price) + " 出 " + money(r.metered.output_price) : null),
  total: (r, wish) => { const e = estimate(r, wish); return cell((e.way === "按量" ? "约 " : "") + money(e.cost), e.way, ["reckoned"], e.other); },
  free: r => { const x = facts(r); return cell(x.free == null ? null : x.free + " / " + x.seats, null, shown_(x.from)); },
  first: r => { const x = facts(r); return cell(x.ms == null ? null : quick(x.ms), null, shown_(x.first[1]), x.ms95 == null ? null : "P95 " + quick(x.ms95)); },
  flow: r => {
    const x = facts(r), [n, ...unit] = x.speed != null ? [x.speed, "字符/秒"] : String(x.flow[0] ?? "").split(" ");
    return cell(x.flow[0] == null ? null : n, unit.join(" "), shown_(x.flow[1]), x.speed5 == null ? null : "P95 " + x.speed5);
  },
  queue: r => {  // a free seat does not help yet while the model is still being loaded
    const x = facts(r), q = r.queue;
    return q && q.start_within_s ? cell("最迟 " + secondsOf(q.start_within_s), null, shown_(["seller", ...(q.simulated ? ["simulated"] : [])]), WHY_WAIT[q.why]) : cell(wait(x.free, x.within), null, shown_(x.from));
  },
  score: r => {
    if (r.new) return cell("暂无成交", null, ["chain"], r.risk.factor < 1 ? "计量异常，已下调至 " + r.score.toFixed(1) : "起始分 " + r.score.toFixed(1) + "，不是好评");
    return cell(r.score.toFixed(1), "/ 100", ["chain", ...(r.risk.factor < 1 && r.evidence.simulated ? ["simulated"] : [])],
      r.sample.orders + " 单，" + r.sample.buyer_addresses + " 个买家" + (r.risk.factor < 1 ? "，计量异常已下调" : r.sparse ? "，样本少" : ""));
  }};
function worldId(r) {
  if (!r.verified) return null;
  return r.identity_mode === "verified" ? pill("World ID 已验证", "green") : pill("模拟 World ID", "amber");
}
const title = r => r.terms.model + "，" + r.name + " " + brief(r.seller);

// -- order --------------------------------------------------------------------------------------------
function sorted(list, by, wish) {
  const value = {price: r => Number(r.price), total: r => Number(estimate(r, wish).cost), free: r => facts(r).free, first: r => facts(r).ms, flow: r => facts(r).speed,
    queue: r => { const x = facts(r); return r.queue && r.queue.start_within_s ? r.queue.start_within_s : x.free ? 0 : x.free == null ? null : x.within; }, score: r => r.new ? null : r.score}[by];
  const way = LARGE_FIRST.includes(by) !== turned ? -1 : 1, first = $("f-verified").checked;
  return [...list].sort((a, b) => {
    if (by === "rank" || first && a.verified !== b.verified) return first && a.verified !== b.verified ? (a.verified ? -1 : 1) : a.pick.rank - b.pick.rank;
    const [x, y] = [value(a), value(b)];
    if (x == null || y == null) return (x == null) - (y == null) || a.pick.rank - b.pick.rank;  // unknown is last either way
    return (x - y) * way || a.pick.rank - b.pick.rank;
  });
}

// -- the table ----------------------------------------------------------------------------------------
function frame(root, busy) {
  const node = el("table", "market", null, root), by = $("f-sort").value;
  el("caption", "only", "市场挂牌" + (busy ? "，正在读取" : ""), node);
  const top = el("tr", "", null, el("thead", "", null, node));
  el("span", "only", "对比", el("th", "", null, top));
  for (const [name, words] of HEADS) {
    const th = el("th", "", null, top);
    th.scope = "col";
    if (name === "name") { th.textContent = words; continue; }
    if (by === name) th.setAttribute("aria-sort", LARGE_FIRST.includes(name) !== turned ? "descending" : "ascending");
    const act = button(th, words, "", () => { turned = by === name && !turned; $("f-sort").value = name; showMarket(); });
    act.dataset.act = "sort-" + name;
    if (["price", "total"].includes(name)) el("span", "small", COIN, act);
  }
  el("span", "only", "操作", el("th", "", null, top));
  return node;
}
function showWaiting() {
  const box = $("offers");
  box.replaceChildren();
  const body = el("tbody", "ghost", null, frame(box, true));
  for (let i = 0; i < 3; i++) { const tr = el("tr", "", null, body); for (let k = 0; k < HEADS.length + 2; k++) el("span", "", "", el("td", "", null, tr)); }
}
function showFailed(error) {
  const box = el("div", "panel empty", null);
  $("offers").replaceChildren(box);
  el("p", "", error.message, box);
  button(box, "再试一次", "plain", () => loadMarket());
}
function showMarket() {
  const box = $("offers"), out = $("excluded"), wish = lengths(), held = document.activeElement, by = $("f-sort").value;
  const back = held && held.dataset.act && [held.closest(".offer") && held.closest(".offer").dataset.node, held.dataset.act];
  box.replaceChildren();
  out.replaceChildren();
  showReplacing();
  showSegments();
  showTray();
  if (!picked) return;
  const usable = $("f-use").checked ? rows.filter(r => r.metered) : rows, found = sorted(usable, by, wish), hidden = rows.length - usable.length;
  $("found").textContent = "符合 " + found.length + " 家" + (hidden ? "，不支持按量 " + hidden + " 家" : "") + "，排除 " + picked.excluded.length + " 家 · 区块 " + picked.block;
  const node = found.length ? frame(box) : null;
  for (const r of found) drawOffer(node, r, wish, by);
  if (!found.length) {
    const none = el("div", "panel empty", null, box);
    el("p", "", picked.total ? "没有符合条件的挂牌。" : "市场上还没有挂牌。", none);
    if (picked.total) {
      el("p", "small", "下面写明了每一家的原因。未知的数据不会当成满足条件。", none);
      button(none, "清除筛选", "plain", async () => {
        for (const id of ["f-model", "f-budget", "f-wait"]) $(id).value = "";
        for (const id of ["f-use", "f-unmeasured"]) $(id).checked = false;
        await loadMarket(false);
      });
    }
  }
  if (picked.excluded.length) showExcluded(out, !found.length && !hidden);
  if (back) {
    const again = [...box.querySelectorAll("[data-act]")].find(n => n.dataset.act === back[1] && (!back[0] || n.closest(".offer").dataset.node === back[0]));
    if (again) again.focus({preventScroll: true});
  }
}
function drawOffer(parent, r, wish, by) {
  const body = el("tbody", "offer", null, parent), tr = el("tr", "sum", null, body), more = el("tr", "more", null, body), inside = el("td", "", null, more);
  body.dataset.node = r.node; body.dataset.price = money(r.price);
  inside.colSpan = HEADS.length + 2;
  const box = el("td", "tick", null, tr), tick = el("input", "", null, box);
  tick.type = "checkbox"; tick.checked = chosen.has(r.node); tick.dataset.act = "tick";
  tick.setAttribute("aria-label", "加入对比：" + title(r));
  tick.addEventListener("change", () => {
    if (tick.checked && chosen.size >= MOST) { tick.checked = false; return toast("最多对比 " + MOST + " 家，请先去掉一家。", true); }
    if (tick.checked) chosen.add(r.node); else chosen.delete(r.node);
    showTray();
  });
  const name = el("td", "name", null, tr), who = el("div", "row", null, null);
  el("h3", "said", r.terms.model, name);
  el("div", "small dim said", r.name + " · " + brief(r.seller), name);
  const proof = worldId(r);
  if (proof) who.append(proof);
  if (r.state !== "available") who.append(pill(...(STATES[r.state] || ["状态未知", ""])));
  if (who.childElementCount) name.append(who);
  for (const [key, words] of HEADS.slice(1)) {
    const td = el("td", key === "score" ? "rep" : key, null, tr);
    td.dataset.k = ["price", "total"].includes(key) ? words + "（" + COIN + "）" : words;
    td.append(CELLS[key](r, wish));
  }
  const act = el("div", "acts", null, el("td", "act", null, tr));
  button(act, "获取报价", "do", () => getQuote(r)).dataset.act = "quote";
  if (r.metered) button(act, "流式提问（按量）", "link", () => { streamSeller = r.node; return show("streams"); }).dataset.act = "stream";
  const see = button(act, "", "link", () => { if (!opened.delete(r.node)) opened.add(r.node); unfold(); });
  see.dataset.act = "more";
  const unfold = () => {
    const on = opened.has(r.node);
    see.textContent = on ? "收起" : "详情";
    see.setAttribute("aria-expanded", String(on));
    see.setAttribute("aria-label", (on ? "收起" : "详情") + "：" + title(r));
    more.hidden = !on;
    inside.replaceChildren();
    if (on) drawMore(el("div", "stack", null, inside), r, by);
  };
  unfold();
}
function drawMore(card, r, by) {
  const from = r.pick.sources, ahead = r.pick.ahead_because;
  if (by === "rank") note(card, "推荐第 " + r.pick.rank + " 位" + (ahead ? "。排在下一位之前，因为" + (ahead === "certified" ? "" : "前面的条件相同，而它") + AHEAD[ahead] : "") + "。", "green");
  const half = el("div", "split", null, card);
  pairs(half, [...knownLines(r), ["预计耗时", timeSource(r.pick.time)],
    ["交付期限", "付款后 " + span(r.delivery_window) + "，逾期可全额退款"],
    ["输入／输出上限", r.terms.max_prompt_chars + " 字符 ／ " + r.terms.max_output_tokens + " token"]]);
  pairs(half, [["价格来源", priceSource(r.pricing) + "，区块 " + from.price.block], ...marketLines(r.pricing),
    ["按量计费", r.metered ? unitPrice(r.metered) + "，单价固定，不随市价变" : null],
    ["评分", r.risk.factor < 1 ? r.score.toFixed(1) + " / 100，按独立计量下调" + (r.new ? "，暂无成交" : "") : r.new ? "暂无成交，不是好评" : r.score.toFixed(1) + " / 100，按链上记录" + (r.range ? "，大致在 " + r.range.map(n => Math.round(n)).join("–") : "")],
    ["卖家身份", !r.verified ? "无认证（自愿项）" : r.identity_mode === "verified" ? "World ID 已验证" : "模拟认证"],
    ["产能计量", capacitySource(from.capacity)],
    ["拒收／退款", r.rejections + " ／ " + r.refunds + (r.corrected ? "，另有 " + r.corrected + " 次拒收已更正" : "")]]);
  const row = el("div", "row", null, card), reasons = el("div", "", null, card);
  if (r.pricing && r.pricing.negotiable) button(row, "自动议价（免费）", "plain", () => getQuote(r, true)).dataset.act = "haggle";
  const explain = async () => {
    const said = await api("review", {listing: r.node});
    if (openWhy.has(r.node)) { reasons.replaceChildren(); explainScore(reasons, said); }
  };
  const why = button(row, "为什么是这个分数", "plain", async () => {
    if (openWhy.delete(r.node)) reasons.replaceChildren();
    else { openWhy.add(r.node); await explain().catch(e => { openWhy.delete(r.node); throw e; }); }
    why.setAttribute("aria-expanded", String(openWhy.has(r.node)));
  });
  why.dataset.act = "why";
  why.setAttribute("aria-expanded", String(openWhy.has(r.node)));
  if (openWhy.has(r.node)) explain().catch(e => toast(e.message, true));  // drawn anew, for example after a new filter
}
function showExcluded(out, wide) {
  const fold = el("details", "panel", null, out);
  fold.open = wide;
  el("summary", "", "被排除的 " + picked.excluded.length + " 家和原因", fold);
  table(fold, [{name: "卖家"}, {name: "模型"}, {name: "原因"}], picked.excluded.map(e => {
    const [seller, name] = e.node.split("/"), failed = e.checks.filter(c => !c.ok);
    return [el("span", "said whole", name + " · " + brief(seller)), el("span", "said", e.model || "未知"),
      (failed.map(c => c.check === "available" && NOT_CONFIRMED[e.relay && e.relay.why] || whyNot(c)).join("；") || (e.price_status ? "暂无自动价：" + (NO_MARKET[e.price_status] || "行情不可用") : "暂无可确认的价格"))
        + (e.relay && !e.relay.may_order ? lastHeard(e.relay) : "") + (e.queue && e.queue.start_within_s ? "。卖家预测" + startLine(e.queue) + "可开工，不是排位" : "")];
  }));
  el("p", "small dim", "未知的数据按未知处理，不会当成零或满足条件。", fold);
}

// -- side by side -------------------------------------------------------------------------------------
function showTray() {
  const box = $("tray"), here = rows.filter(r => chosen.has(r.node));
  for (const node of [...chosen]) if (picked && !here.some(r => r.node === node)) chosen.delete(node);  // gone, or does not fit any more
  box.replaceChildren();
  box.hidden = !here.length;
  if (!here.length) return;
  el("span", "", "已选 " + here.length + " 家" + (here.length < 2 ? "，再选一家即可对比" : ""), box);
  if (here.length > 1) button(box, "并排比较", "do", () => sideBySide(here));
  button(box, "清空", "plain", () => { chosen.clear(); document.querySelectorAll(".offer .tick input").forEach(n => { n.checked = false; }); showTray(); });
}
function sideBySide(list) {
  const box = el("dialog", "wide stack", null, document.body), top = el("div", "row spread", null, box), wish = lengths();
  const heading = el("h2", "", "并排比较", top);
  heading.id = "vs-title";
  box.setAttribute("aria-labelledby", "vs-title");
  button(top, "关闭", "plain", () => box.close());
  const holder = el("div", "vs", null, box), node = el("table", list.length > 2 ? "three" : "", null, holder), head = el("tr", "", null, el("thead", "", null, node)), body = el("tbody", "", null, node);
  holder.tabIndex = 0;
  holder.setAttribute("role", "region"); holder.setAttribute("aria-label", "比较表，可左右滚动");
  el("span", "only", "项目", el("th", "", null, head));
  for (const r of list) { const th = el("th", "said", r.terms.model, head); th.scope = "col"; el("div", "small dim said", r.name + " · " + brief(r.seller), th); }
  const line = (words, make, cls) => {
    const tr = el("tr", cls || "", null, body), th = el("th", "", words, tr), made = list.map(make);
    th.scope = "row";
    for (const m of made) el("td", "", null, tr).append(m instanceof Node ? m : String(m ?? "—"));
    return tr;
  };
  const lowest = (tr, value) => {  // only prices are compared here: other figures come from different sources
    const all = list.map(value), low = all.reduce((a, b) => b < a ? b : a);
    if (all.some(n => n !== low)) all.forEach((n, i) => { if (n === low) tr.children[i + 1].append(" ", pill("最低", "green")); });
  };
  lowest(line("单价（" + COIN + "）", CELLS.price, "top"), r => BigInt(r.price));
  lowest(line("预估总价（" + COIN + "）", r => CELLS.total(r, wish), "top"), r => estimate(r, wish).cost);
  for (const [key, words] of HEADS.slice(3)) line(words, CELLS[key]);
  line("卖家身份", r => worldId(r) || "无认证（自愿项）");
  line("定价方式", r => marketLines(r.pricing)[0][1]);
  line("预计耗时", r => timeSource(r.pick.time));
  line("拒收／退款", r => r.rejections + " ／ " + r.refunds);
  line("交付期限", r => "付款后 " + span(r.delivery_window));
  line("验收期", r => "交付后 " + span(r.review_window));
  line("长度上限", r => r.terms.max_prompt_chars + " 字符 ／ " + r.terms.max_output_tokens + " token" + (r.metered ? "；按量 " + r.metered.max_output + " 字符" : ""));
  line("", r => { const go = el("span", ""); button(go, "获取报价", "do", async () => { box.close(); await getQuote(r); }); return go; });
  note(box, "预估总价按问题 " + (wish.asked ?? "—") + " 字符、回答 " + (wish.answer ?? "—") + " 字符计算。来源不同的速度不能直接比较。");
  box.addEventListener("close", () => box.remove());
  box.showModal();
}

// -- controls that need no new question to the sellers ---------------------------------------------------
for (const [kind, [name, words]] of Object.entries(MARKS)) { const one = el("span", "", null, $("legend")); one.append(mark(kind), " " + words); }
for (const id of ["f-asked", "f-answer", "f-use"]) $(id).addEventListener("input", showMarket);
$("f-sort").addEventListener("input", () => { turned = false; showMarket(); });
$("f-more").addEventListener("click", () => $("f-more").setAttribute("aria-expanded", String($("wish").classList.toggle("all"))));
$("offers").addEventListener("keydown", event => {  // up and down between the offers, on the same control
  const step = {ArrowDown: 1, ArrowUp: -1}[event.key], here = event.target.closest(".offer"), act = event.target.dataset.act;
  if (!step || !here || !act) return;
  for (let next = here; (next = step > 0 ? next.nextElementSibling : next.previousElementSibling);) {
    const same = next.querySelector('[data-act="' + act + '"]');
    if (same) { event.preventDefault(); same.focus(); return; }
  }
});
