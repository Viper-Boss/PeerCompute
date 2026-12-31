"use strict";
// Answers that are read while they are written, and paid by use. Both sides count characters.
let streamTimer = null, streamSeller = null, streamKey = null, watching = null, gasNow = null, openTexts = new Set();
// The request whose payment is not certain yet: its key, or the order that the program named. As long as there is one, nothing new is
// ordered here, whatever is in the form by then. It survives a reload. Only the key is kept, never the question.
let unsettled = sessionStorage.getItem("unsettled");
const START = "锁款并开始回答";
function remember(id) {
  unsettled = id;
  if (id) sessionStorage.setItem("unsettled", id); else sessionStorage.removeItem("unsettled");
}
// What is known about its payment: true, false with the reason, or null while nobody can say. Only reads.
function paidFor({payment, over, trouble}) {
  if (!payment || payment.state === "unknown") return null;
  if (payment.state === "confirmed") return true;
  if (!over) return null;  // on its way
  return (trouble || "").includes("没有付款") ? trouble : "没有付款。" + (trouble || "") + (payment.state === "authorised_unpaid" ? "授权还在，但授权不是付款，不会自己扣钱。" : "") + "可以重新下单。";
}
async function lookUp(id) {
  const never = e => { if (e.code !== "no_record") throw e; return {over: true, payment: {state: "not_authorised"}}; };  // written down before anything is paid
  if (!id.startsWith("0x")) return api("streams/request/" + id).catch(never);
  const found = (await api("streams")).orders.find(v => v.order === id);
  return found ? {...found, over: !found.writing} : api("orders/" + id).then(o => ({...o, over: true}), never);
}
async function settled() {
  const id = unsettled, now = id ? paidFor(await lookUp(id)) : null;
  if (now === null || id !== unsettled) return null;
  remember(null);
  if (now === true && !id.startsWith("0x")) watching = id;
  return now;
}
const doubtful = () => doubt({name: START, about: "streams", happened: settled, again: now => now ? show("streams") : loadStreamList()});
// After a reload: goes on with what is still running, and puts the question back in sight if nobody knows the answer yet.
async function recall() {
  await linkKnown;
  if (link === "offline") return;
  const id = unsettled;
  if (!id || watching || doubts.has("streams")) return;
  const said = await lookUp(id).catch(() => null);
  if (id !== unsettled || watching) return;
  if (said && !said.over && !id.startsWith("0x")) watching = id;
  else {
    const now = said && await settled().catch(() => null);
    if (now == null) return doubtful();
    toast("已核实：" + START + (now === true ? "已经生效，没有重复操作。" : "没有生效。" + now), now !== true);
  }
  if (watching) await watch(watching);
}
if (typeof addEventListener === "function") addEventListener("load", () => recall().catch(e => toast(e.message, true)));
const FINISHED = {complete: "已写完", limit: "达到长度上限", stopped: "由你停止", unconfirmed: "等不到确认，提前结束"};
const unitPrice = m => "每千字符 输入 " + money(m.input_price) + "，输出 " + money(m.output_price) + " " + COIN ;
const highest = (m, asked, most) => (BigInt(m.input_price) * BigInt(asked) + BigInt(m.output_price) * BigInt(most)) / 1000n;
const letters = text => Array.from(text).length;  // as the contract counts: characters, not halves of them
const COUNTED = "按字符计费，不是按 token：一个汉字、字母、标点、空格或换行各算一个字符，组合表情可能算几个。最高支出先锁进合约，只按实际用量付款，其余退回。";
const ruleOf = m => COUNTED + (m.step ? "本机每收到一段就自动确认字数。已确认的部分必须付款，拒收也不退；没确认的最多 " + m.step + " 字符，有分歧时差额各担一半。确认只表示收到，不代表认可质量，也不是验收。" + m.patience + " 秒等不到确认，回答就此结束。"
  : "这个卖家用的是旧规则，不能分段确认：双方计数不同时，先付双方都认可的部分，差额各担一半。");
let costOfForm = null;  // asks what the order in the form could cost

// What an order that is still open has cost and can still cost, whatever the seller says.
function purse(parent, v) {
  const now = v.if_ended_now, open = Boolean(now);
  if (open) spentBar(parent, v);
  pairs(parent, [["已锁定", usd(v.cap)], ["已确认收到，必须付", v.confirmed ? usd(v.confirmed.cost) : null],
    ["下一段最多再花", open ? usd(now.next) : null], ["现在结束，最多花", open ? usd(now.most) : null, "big"], ["现在结束，至少退回", open ? usd(now.back_at_least) : null],
    ["花到多少就停", v.budget ? usd(v.budget) : null], ["维护费", v.fee_percent === "0" ? "直连免收" : "从卖家收入中扣 " + v.fee_percent + "%，你不多付"],
    ["Gas（另付）", ether(v.gas)]]);
}

// Two of these can be under way at once, for the list and for the answer above it: the timer's, and one after a click. What was asked for later
// counts: an answer that comes after a later one was shown is dropped, with its error and its timer. So is one from before the last check of the
// connection, which has the page asked for anew. One that comes before a later one is shown, so that slow answers do not leave the page without any.
const newest = () => {
  let asked = 0, shown = 0;
  return {ask() { const mine = ++asked, turn = linkTurn; return {late: () => mine < shown || turn !== linkTurn, show() { shown = mine; }}; }};
};
const listTurns = newest(), watchTurns = newest();
async function loadStreams() {
  const list = $("s-list"), mine = listTurns.ask();
  ghosts(list);
  try { gasNow = (await api("streams")).gas; } catch (error) { if (!mine.late()) { mine.show(); failed(list, error, loadStreams); } return; }
  recovered(list);
  await recall();
  await Promise.all([loadSellers(), loadStreamList(), watching && watch(watching)]);  // somebody who comes back reads on, and can stop
}
// While the chain is silent there are no offers. That must not hide the orders below: one of them may be the one with the unknown payment.
async function loadSellers() {
  const root = $("s-form");
  let found = rows;
  root.querySelectorAll(":scope>.away").forEach(n => n.remove());
  if (linkClosed()) {  // the sellers are asked after the check. A question that was begun stays
    recovered(root);
    if (!root.childElementCount) both(el("div", "note away", null, root), ["连上测试链并核对之后，才能下新单。", "New orders only once the test chain is connected and checked."]);
    return;
  }
  if (!rows.some(r => r.metered)) try { found = (await api("pick", {fresh: false})).rows; } catch (error) { failed(root, error, loadStreams); return; }
  recovered(root);
  showStreamForm(found.filter(r => r.metered));
}
function showStreamForm(sellers) {
  const root = $("s-form");
  if (root.childElementCount && !streamSeller) return;  // keep what is being written
  const old = root.querySelector("textarea"), kept = old ? old.value : "";
  root.replaceChildren();
  const box = el("div", "panel stack", null, root);
  el("h2", "", "边写边读，按量付款", box);
  if (!sellers.length) { note(box, "现在没有能接单、又提供按量计费的卖家。"); button(box, "重新查看", "plain", async () => { await loadMarket(); root.replaceChildren(); await loadStreams(); }); return; }
  const grid = el("div", "fields", null, box), pick = el("select", "", null, el("label", "", "卖家", grid));
  for (const r of sellers) { const o = el("option", "said", r.terms.model + " · " + r.name + " · " + brief(r.seller), pick); o.value = r.node; }
  if (streamSeller && sellers.some(r => r.node === streamSeller)) pick.value = streamSeller;
  streamSeller = null;
  const most = el("input", "", null, el("label", "", "回答最多（字符）", grid));
  most.inputMode = "numeric"; most.value = "500"; most.id = "s-most";
  const halt = el("input", "", null, el("label", "", "花到多少就停（" + COIN + "，可不填）", grid));
  halt.inputMode = "decimal"; halt.id = "s-halt"; halt.placeholder = "不填则到最高支出为止";
  const first = el("label", "check", null, box), preview = el("input", "", null, first), offer = el("span", "", null, first);
  preview.type = "checkbox"; preview.id = "s-preview";
  const text = el("textarea", "", null, el("label", "", "你的问题（卖家能看到，请勿填写隐私内容）", box));
  text.id = "s-text"; text.value = kept;
  const sum = el("div", "", null, box), cost = el("div", "stack", null, box), told = el("div", "", null, box), rule = el("p", "note", null, box), chosen = () => sellers.find(r => r.node === pick.value);
  cost.id = "s-cost"; told.id = "s-refused"; told.setAttribute("aria-live", "polite");
  const wanted = c => c.bad ? null : {listing: chosen().node, revision: chosen().revision, input: c.asked, output: c.n};
  let blocked = null;
  costOfForm = latest(what => api("streams/exposure", what), got => {
    // What was true before stays in sight while the next answer is on its way, but does not look like it.
    cost.setAttribute("aria-busy", String(got === "waiting")); told.setAttribute("aria-busy", String(got === "waiting"));
    if (got === "waiting") return;
    cost.replaceChildren(); told.replaceChildren();
    blocked = null;
    if (!got) return;
    if (got.error) { note(cost, "暂时算不出争议时会损失多少。" + got.error.message, "amber"); return; }
    showCost(cost, got.said);
    blocked = blockedBy(told, got.said, {asked: count().asked, steps: sellers.map(r => r.metered.step), rates: sellers.map(r => r.metered.output_price), answer: n => { most.value = n; changed(); most.focus(); }});
  });
  const count = () => {
    const m = chosen().metered, n = /^[1-9]\d{0,8}$/.test(most.value.trim()) ? Number(most.value) : 0, asked = letters(text.value);
    const cap = n ? highest(m, asked, n) : null, wanted = halt.value.trim(), stop = wanted ? units(wanted) : null, early = stop != null && cap != null && BigInt(stop) < cap;
    const least = m.step ? highest(m, asked, Math.min(m.step, n)) : null;
    const bad = wanted && !stop ? "“花到多少就停”请填大于 0 的金额，最多 6 位小数。" : early && !m.step ? "这个卖家用旧规则，中途停止的花费没有保证，请不要填“花到多少就停”。"
      : early && n && BigInt(stop) < least ? "“花到多少就停”不能低于问题加第一段的价格 " + usd(least) + "。" : !n || n > m.max_output ? "回答长度须为 1 到 " + m.max_output + " 字符。" : !asked ? "请先写问题。" : asked > m.max_input ? "问题最多 " + m.max_input + " 字符。" : null;
    return {m, n, asked, bad, cap, stop: early ? stop : null, first: m.step && n ? {length: Math.min(m.step, n), cost: least} : null};
  };
  const draw = () => {
    const c = count();
    sum.replaceChildren();
    first.hidden = !c.first;
    if (c.first) offer.textContent = "先看前 " + c.first.length + " 字符再决定，最多花 " + usd(c.first.cost) + "。看到后约有 " + c.m.patience + " 秒点“继续”，不点就此结束。";
    pairs(sum, [["单价", unitPrice(c.m)], ["问题", c.asked + " 字符"], ["最高支出（会锁定）", c.cap == null ? "—" : usd(c.cap), "big"], ["花到多少就停", c.stop && usd(c.stop)]]);
    rule.textContent = ruleOf(c.m);
    costOfForm.want(wanted(c));
  };
  const changed = () => { streamKey = null; draw(); };
  for (const node of [pick, most, halt, preview, text]) node.addEventListener("input", changed);
  root.again = () => { costOfForm.forget(); draw(); };
  draw();
  button(box, "核对并开始", "do", async () => {
    if (unsettled) {  // the same press looks up the order there is, and never makes another one
      if (watching === unsettled) throw new Error("上一单还在付款，结果还没有确定。没有重新下单。");
      doubtful();
      return doubts.get("streams")();
    }
    const c = count(), r = chosen(), trying = Boolean(c.first && preview.checked);
    if (c.bad) throw new Error(c.bad);
    if (c.cap < 1n) throw new Error("金额太小，无法下单。");
    const {exposure, limit} = await costOfForm.now(wanted(c));
    if (blocked) { blocked.focus(); return; }
    if (exposure && exposure.locked !== String(c.cap)) throw new Error("卖家刚刚改过单价或条件，没有付款。请刷新挂牌后重新核对。");
    if (!await ask({title: "锁定最高支出并开始", yes: "付款并开始", agree: "我同意这个计量单位、最高支出和争议规则。", warn: ruleOf(c.m) + "验收期内不操作，视为接受卖家的计数。",
      lines: [["卖家", r.name + " · " + brief(r.seller)], ["单价", unitPrice(c.m)], ["问题", c.asked + " 字符"], ["回答最多", c.n + " 字符"], ["锁定金额，也是最高支出", usd(c.cap)], ["花到多少就停", c.stop && usd(c.stop)], ["先看一段", trying ? "前 " + c.first.length + " 字符，不点“继续”最多花 " + usd(c.first.cost) : null],
        ["模型配置", r.terms.revision + " · " + r.terms.quantization], ["权重摘要（卖家自报）", r.terms.weights_sha256 === "none" ? "没有提供" : brief(r.terms.weights_sha256)], ["交付期限", span(c.m.delivery_window)], ["验收期", span(c.m.review_window)],
        ...(exposure ? lossLines(exposure, limit) : []), ["没用到的部分", "结算时退回"], ["维护费", "从卖家收入中扣 1%，你不多付"],
        ["Gas（另付，估计）", gasNow && "最多约 " + ether(gasNow.expected) + "，现有 " + ether(gasNow.balance)]]})) return;
    streamKey ||= crypto.randomUUID();  // kept until it worked: a second try finds the same order
    const key = streamKey;
    const start = {key, listing: r.node, prompt: text.value, max_chars: c.n, max_spend: String(c.cap), step: c.m.step || 0, ...(c.stop ? {stop_at: c.stop} : {}), preview: trying, shown: [r.terms, r.metered], agreed: true};
    remember(key);
    try { await change("streams", start, {name: START, happened: settled, again: now => now ? show("streams") : loadStreamList()}); } catch (error) {
      if (error.code === "unsure") throw error;
      remember(error.code === "maybe_paid" ? error.order : null);  // a clear no: this request has bought nothing
      if (unsettled) doubtful();
      if (ALSO[error.code]) { $("s-live").replaceChildren(); stopped($("s-live"), error).scrollIntoView({block: "center"}); return; }
      if (error.order) await loadStreamList().then(() => { const card = $("stream-" + error.order); if (card && !unsettled) card.scrollIntoView(); }, () => {});
      throw error;
    }
    streamKey = null; watching = key;
    $("toast").hidden = true;
    $("s-live").replaceChildren();
    await Promise.all([loadStreamList(), watch(key)]);
  });
}
function meters(parent, v) {
  const tiles = el("div", "tiles", null, parent);
  for (const [name, value, hint] of [
    ["首字延迟", quick(v.first_ms), "从开始读取到第一个字"],
    ["速度", v.chars_per_s ?? "—", "字符/秒，" + (v.simulated ? "模拟后端" : "本机实测")],
    ["已用额度", money(v.cost), COIN + "，最高 " + money(v.cap)],
    ["回答长度", v.counted.output, "字符，上限 " + v.max_output]]) {
    const t = el("div", "panel tile", null, tiles);
    el("small", "dim", name, t); el("div", "big num", value, t); el("small", "dim", hint, t);
  }
}
const notKnown = said => ({...said, over: false, payment: {...said.payment, state: "unknown", about: null, allowance: null, charged: null, final: false, next: "look", until: null}});
async function watch(key) {
  clearTimeout(streamTimer);
  if (watching !== key || $("streams").hidden) return;
  const mine = watchTurns.ask(), late = () => mine.late() || watching !== key;  // it is over, or another one is read by now
  const again = pause => { clearTimeout(streamTimer); if (!linkClosed()) streamTimer = setTimeout(() => watch(key).catch(e => toast(e.message, true)), pause); };
  const root = $("s-live");
  let said, lost = null;
  try { said = await api("streams/request/" + key); if (late()) return; root.said = said; mine.show(); } catch (error) {
    if (late()) return;
    mine.show();
    if (error.code === "no_record") watching = null; else again(3000);
    if (error.code === "no_record" || !root.childElementCount || unsettled !== key) throw error;
    lost = error;  // what was heard last may be wrong by now
    said = notKnown(root.said);
  }
  if (linkClosed() && unsettled === key && paidFor(said) === null && said.payment) said = notKnown(said);  // the page asks no more by itself, so it must not say "wait"
  const fresh = !root.childElementCount, paid = paidFor(said);
  if (unsettled === key && paid !== null) {
    remember(null);
    if (doubts.has("streams")) doubts.get("streams").over();
  }
  if (said.over && said.code === "maybe_paid" && said.blocked_by && !unsettled) remember(said.blocked_by);  // that one first
  if (fresh) {  // the button stays the same one, so that it can be clicked while words arrive
    const panel = el("div", "panel stack", null, root);
    el("div", "stack", null, panel);
    el("div", "", null, panel);  // whether it is paid: stays, so that its button can be used
    const limit = el("div", "row", null, panel), amount = el("input", "", null, el("label", "", "改为花到多少就停（" + COIN + "）", limit));
    limit.hidden = true; amount.inputMode = "decimal"; amount.id = "s-lower";
    button(limit, "改上限", "plain", async () => {
      const wanted = units(amount.value);
      if (!wanted) throw new Error("请填大于 0 的金额，最多 6 位小数。");
      root.view = await api("streams/" + root.view.order + "/budget", {stop_at: wanted});
      toast("已改为花到 " + usd(root.view.budget) + " 就停。");
    });
    const choice = el("div", "note amber stack", null, panel);
    choice.hidden = true; choice.id = "s-choice"; choice.setAttribute("role", "status");
    el("p", "", "", choice);
    button(choice, "看过了，继续", "do", async () => { root.view = await api("streams/" + root.view.order + "/continue", {agreed: true}); toast(root.view.heard ? "已继续。你随时可以停止。" : "卖家还没有收到“继续”。连上后会再告诉它；如果它已经不等了，回答到此为止。", !root.view.heard); });
    button(panel, "停止，只付已写出的部分", "danger halt", async () => { if (root.view) await decide(root.view, "stop"); }).hidden = true;
  }
  const [box, card, limit, choice, halt] = root.firstElementChild.children;
  root.view = said.view;
  halt.hidden = said.over || !said.view || !said.view.actions.includes("stop");
  const seen = said.view && said.view.preview;
  choice.hidden = said.over || !seen || !["arriving", "waiting", "complete"].includes(seen.state);
  if (!choice.hidden) {
    choice.lastElementChild.hidden = seen.state === "complete";
    choice.firstElementChild.textContent = seen.state === "complete" ? "回答已经写完，比第一段短。正在交付。"
      : (seen.state === "waiting" ? "第一段已收到，卖家在等你决定" + (seen.seconds_left == null ? "" : "，还剩约 " + seen.seconds_left + " 秒") : "正在接收第一段，收到后约有 " + seen.patience + " 秒决定")
        + "。继续：接着写，之后每段自动确认收到。不点：到此为止，最多花 " + usd(seen.costs_at_most) + "。继续只表示收到，不代表认可质量，也不是验收。";
  }
  limit.hidden = halt.hidden || !choice.hidden || !said.view.if_ended_now;
  box.replaceChildren();
  paymentCard(card, said.payment);
  const unsure = said.payment && said.payment.state === "unknown", unread = said.over && paid === true && said.payment.next === "read";
  if (paid === true && said.code === "unsure") said.trouble = null;  // it was not known then, and is now
  const top = el("div", "row spread", null, box), cut = said.over && said.view && said.view.finish === "unconfirmed";
  el("h2", "", "这次回答", top);
  top.append(pill(unsure && (said.over || lost) ? "待核实" : said.trouble ? "没有完成" : unread ? "已付款，还没有读完" : cut ? "提前结束" : said.over ? "已收完" : said.order ? "正在接收" : "正在付款", unsure || unread ? "amber" : said.trouble ? "red" : said.over && !cut ? "green" : "amber"));
  if (said.view && (paid || !said.payment)) { meters(box, said.view); purse(box, said.view); }  // "locked" only if it is
  if (said.text) el("pre", "", said.text, box);
  if (fresh) root.scrollIntoView();  // the answer, its cost and the button to stop, not the form above
  if (cut) note(box, "卖家没有等到你的确认，回答提前结束，可能不完整。只按已写出的部分计费。", "amber");
  if (REFUSED_FOR[said.code]) {
    refusedBy(box, {code: said.code, message: said.trouble}, true).setAttribute("role", "alert");
    if ($("s-form").again) $("s-form").again();  // the limit may be another one by now
  } else if (ALSO[said.code]) stopped(box, {code: said.code, message: said.trouble});
  else if (said.trouble && !(said.payment && SHARED[said.payment.code])) note(box, said.trouble, "amber");
  if (unread) note(box, "付款已经确认，没有重复付款。回答还没有读完：请在下面的订单点“接着读取”，不再付款。", "amber");
  if ((said.over || lost || linkClosed()) && unsettled) doubtful();
  if (lost) throw lost;
  if (said.over) { watching = null; await Promise.all([loadStreamList(), loadState()]); return; }
  again(400);
}
const DECIDE = {
  stop: {title: "停止回答", yes: "停止", agree: "只付已经写出的部分。还没开始的会全额退款。", danger: true},
  confirm: {title: "按卖家计数付款", yes: "验收并付款", agree: "我同意按这个金额付款。"},
  dispute: {title: "按本机计数结算", yes: "按本机计数结算", agree: "差额由双方各担一半，之后不能更改。", danger: true},
  reject: {title: "拒收整份回答", yes: "拒收", agree: "应付金额退回一半，另一半给卖家，之后不能更改。", danger: true},
  refund: {title: "全额退款", yes: "全额退款", agree: "取回锁定的全部款项。"}};
async function decide(v, action) {
  const split = v.if && v.if[action];
  const lines = [["订单号", brief(v.order)], ["最高支出", usd(v.cap)]];
  if (action === "confirm") lines.push(["本次支付", usd(v.cost)], ["退给你", usd(v.back)]);
  if (action === "refund") lines.push(["退给你", usd(v.cap)]);
  if (split) lines.push(["退给你", usd(split.back)], ["卖家净得", usd(split.seller_net)], ["维护费", usd(split.fee)]);
  const warn = action === "confirm" && v.answer === "empty" ? "卖家交付的回答是空的。你可以拒收，只付应付金额的一半。" : action === "confirm" && v.answer !== "ready" ? "你还没有收到完整、通过校验的回答。现在付款后不能再退。" : action === "confirm" && v.count_differs ? "卖家的计数比本机多。按本机计数结算可以少付。" : null;
  const words = {...DECIDE[action]};
  if (action === "reject" && v.confirmed) words.agree = "已确认的 " + v.confirmed.output + " 字符照付，其余应付金额退回一半，之后不能更改。";
  if (action !== "fetch" && !await ask({...words, lines, warn})) return;
  const path = "streams/" + v.order + "/" + action, body = {agreed: true, ...(action === "confirm" ? {cost: v.cost} : {})};
  const said = ["stop", "fetch"].includes(action) ? await api(path, body) : await change(path, body, {name: words.yes, about: v.order,
    happened: () => endedAs(api("streams").then(all => all.orders.find(o => o.order === v.order)), action), again: () => Promise.all([loadStreamList(), loadState()])});
  await Promise.all([loadStreamList(), loadState()]);
  toast(said.already ? "之前已经完成，没有重复操作。" : {stop: "已要求停止。", fetch: "正在接着读取。"}[action] || "已完成。");
}
async function loadStreamList() {
  const mine = listTurns.ask();
  let said;
  try { said = await api("streams"); } catch (error) { if (mine.late()) return; throw error; }
  if (mine.late()) return;
  mine.show();
  redraw($("s-list"), () => showStreamList(said));
  if (linkHeard && !linkClosed() && said.offered && !said.used) await readLink().catch(() => {});  // was it the connection?
  // Started before this page was opened, so nothing above tells how far it is.
  if (!watching && said.orders.some(v => v.writing) && !$("streams").hidden && !linkClosed()) { clearTimeout(streamTimer); streamTimer = setTimeout(() => loadStreamList().catch(e => toast(e.message, true)), 2000); }
}
// The order there is, once more. Nothing is ordered, allowed or paid by it.
async function checkOrder(v) {
  const now = paidFor(await lookUp(v.order)), asks = doubts.get("streams");
  if (now !== null && asks && await settled().catch(() => null) !== null) asks.over();  // the box above asks about the same order
  await (now === null ? loadStreamList() : loadStreams());
  if (now === null) throw new Trouble("unsure", "仍待核实：还不能确定这一单有没有付款。没有重新下单，也没有再付款。");
  toast("已核实：" + (now === true ? "这一单已经付款，没有重复付款。" : now), now !== true);
}
// `used` is about all requests on the list, which one budget is for: `market api` asks for fixed prices, too. Only `by_use` is paid by use.
const useOf = used => used && used.by_use || {};  // without it nobody can say, which is not nothing
function amounts(parent, rows, used) {
  const list = pairs(parent, [...rows, ["计费方式未定，最多", BigInt(used.undecided || 0) ? usd(used.undecided) : null], ["计入总额度，已花费", usd(used.spent)], ["计入总额度，未结最多", usd(used.held)],
    ["总额度", used.budget ? usd(used.budget) : null], ["总额度还剩", used.budget ? usd(used.left) : null]]);
  el("p", "small dim", "计入总额度的，除按量订单外，还有 market api 的固定价订单。", parent);
  return list;
}
function showStreamList({offered, orders, total, used, allowances}) {
  const root = $("s-list");
  root.replaceChildren();
  if (!offered) { note(root, "这条测试链没有按量计费合约。固定价订单不受影响。"); return; }
  allowanceNote(root, allowances);
  const box = el("div", "panel", null, root);
  if (used) amounts(box, [["按量订单已花费", usd(useOf(used).spent)], ["按量未结订单最多还会花", usd(useOf(used).held)]], used);
  else el("p", "dim", "暂时算不出花费，不是 0：测试链没有回应，或本机的请求清单不能用。", box);
  if (!orders.length) el("p", "empty", "还没有按量订单。写好问题并点“核对并开始”，回答会边写边出现在这里。", box);
  for (const v of orders) {
    const card = el("article", "panel stack", null, root), top = el("div", "row spread", null, card);
    card.id = "stream-" + v.order;
    el("h3", "said", (v.model || "订单") + " · " + brief(v.order), top);
    top.append(pill(...(v.writing ? ["正在接收", "amber"] : v.payment && v.payment.state === "unknown" ? DONE.unknown : DONE[v.state] || DONE.unknown)));
    const look = v.payment && v.payment.next === "look" && !v.writing ? parent => button(parent, "查询原单 Look up this order", "do", () => checkOrder(v)) : () => {};
    paymentCard(card, v.payment);
    const reconcile = row => moneyPart(row, "streams", v.order, [v.state, v.writing, v.payment && v.payment.state], card);
    if (!v.counted) {  // the card says it already if it is only the chain that does not answer
      if (!v.payment || v.payment.code !== "unreachable") note(card, v.trouble, "red");
      look(card);
      reconcile(el("div", "row", null, card));
      continue;
    }
    const track = steps(card, streamSteps(v));
    const none = v.payment && v.state === "None";  // the chain knows nothing of it: no sum is locked, used or given back
    if (!none) meters(card, v);
    if (v.if_ended_now) purse(card, v);
    const undecided = ["Funded", "Delivered"].includes(v.state), both = c => c ? "输入 " + c.input + " + 输出 " + c.output + " 字符，" + usd(c.cost) : "还没有";
    if (!none) pairs(card, [["本机计数", both(v.counted)], ["卖家计数", both(v.reported)], ["已确认收到", v.confirmed ? both(v.confirmed) : "旧规则，不分段确认"], ...(undecided ? stakeLines(v) : []), ["结束原因", FINISHED[v.finish]], ["断线重连", v.reconnects ? v.reconnects + " 次" : null],
      ["验收期还剩", v.state === "Delivered" ? span(v.review_in) : null], ["退给你", undecided ? null : usd(v.back)], ["其中维护费", undecided ? null : usd(v.fee)], ["Gas（另付）", v.if_ended_now ? null : ether(v.gas)]]);
    if (v.count_differs) note(card, "双方计数不同。你可以按本机计数结算，差额各担一半。", "amber");
    if (v.state === "Funded" && v.deliver_in != null && !v.writing) note(card, v.deliver_in ? "钱还锁在合约里。卖家最迟 " + span(v.deliver_in) + "后要交付，逾期你可以全额退款，不需要卖家同意。" : "卖家没有按时交付。你可以全额退款，不需要卖家同意。", v.deliver_in ? "" : "amber");
    if (v.answer === "empty" && v.state === "Delivered") note(card, "卖家交付的回答是空的。可以拒收：没确认的部分只付一半。", "amber");
    if (v.preview && v.preview.state !== "continued" && v.state === "Funded" && !v.writing) note(card, "这一单在等你决定是否继续。请先接着读取。", "amber");
    if (!v.writing && v.answer == null && v.actions.includes("fetch") && v.state !== "Funded") note(card, "卖家已经交付，但本机还没有收完这份回答。点“接着读取”，不再付款。卖家过一段时间会删除内容。", "amber");
    if (v.answer === "bad") note(card, "收到的内容没有通过校验，请谨慎使用。", "red");
    if (v.trouble) note(card, v.trouble, "amber");
    const words = el("div", "", null, card), row = el("div", "row", null, card);
    look(row);
    const reveal = async () => { const t = await api("streams/" + v.order + "/text"); words.className = "stack"; words.replaceChildren(); el("small", "dim", "你的问题", words); el("pre", "", t.prompt, words);
      el("small", "dim", "收到的回答", words); el("pre", "", t.text || "（还没有内容）", words); };
    const see = button(row, openTexts.has(v.order) ? "收起内容" : "查看内容", "plain", async () => {
      if (openTexts.delete(v.order)) { words.className = ""; words.replaceChildren(); } else { await reveal(); openTexts.add(v.order); }
      see.textContent = openTexts.has(v.order) ? "收起内容" : "查看内容";
    });
    if (openTexts.has(v.order)) reveal().catch(e => toast(e.message, true));
    if (v.state !== "None" && !v.writing) {
      const box = el("div", "", null, card), closed = () => { openCases.delete(v.order); box.className = ""; box.replaceChildren(); };
      button(v.state === "Rejected" ? track.end : row, "争议中心", "plain", () => openCases.has(v.order) ? closed() : showCase(v, box));
      if (openCases.has(v.order)) showCase(v, box).catch(e => toast(e.message, true));
    }
    reconcile(row);
    if (v.writing) { if (!watching && v.actions.includes("stop")) button(row, "停止，只付已写出的部分", "danger", () => decide(v, "stop")); continue; }
    const names = {fetch: ["接着读取（不再付款）", "do"], confirm: ["验收并付款", v.count_differs ? "plain" : "do"], dispute: ["按本机计数结算", "do"], reject: ["拒收", "danger"], stop: ["取消", "danger"], refund: ["全额退款", "do"]};
    for (const a of v.actions) if (names[a]) button(row, ...names[a], () => decide(v, a));
  }
  if (total == null ? orders.length >= 50 : total > orders.length) moreInBill(root, orders.length, total);  // an earlier program does not say how many there are
}
