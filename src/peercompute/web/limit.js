"use strict";
// What one order can cost the buyer in a dispute, and the own limit for that. Every number comes from the program behind the
// page, which also enforces the limit: nothing is computed here, only shown.
const NO_PROOF = "只管金额，不能证明用了哪个模型，也不保证质量。没有用但已经确认收到的内容，照样要付款。";
let own = null, ownOpen = false;  // {limit: {most, silent} or null, damaged}

// Asks when the typing pauses, and once more before a payment. Only the answer to the latest question counts: a late one is thrown away.
function latest(ask, show, pause = 500) {
  let turn = 0, timer = null, asked = null;
  const run = async (what, mine) => {
    let got;
    try { got = {said: await ask(what)}; } catch (error) { got = {error}; }
    if (mine !== turn) return null;
    show(got);
    return got;
  };
  return {
    want(what) {  // null: there is nothing to ask
      const name = JSON.stringify(what);
      if (name === asked) return;
      asked = name;
      const mine = ++turn;
      clearTimeout(timer);
      show(what && "waiting");
      if (what) timer = setTimeout(() => run(what, mine), pause);
    },
    async now(what) {
      clearTimeout(timer);
      asked = JSON.stringify(what);
      const got = await run(what, ++turn);
      if (!got) throw new Error("内容刚刚改过，没有付款。请再核对一次。");
      if (got.error) throw got.error;
      return got.said;
    },
    forget() { asked = null; }  // the limit has changed, so the same question has another answer
  };
}

// -- the order at hand ------------------------------------------------------------------------------
const partsOf = x => x.confirmed ? [["第一次确认前", x.first], ["确认过之后", x.confirmed]] : [[x.rule === "fixed" ? "交付后" : "整单（旧规则）", x.first]];
const objecting = x => x.rule === "fixed" ? ["按时拒收", "没按时拒收"] : ["按时异议", "没按时异议"];
function lossTable(parent, x) {
  return table(parent, [{name: "争议时最多损失（" + COIN + "）"}, ...objecting(x).map(name => ({name, right: true}))],
    partsOf(x).map(([name, p]) => [name, money(p.buyer_objects), money(p.buyer_silent)]));
}
const counted = limit => limit.silent ? "算上没按时异议" : "只算按时异议", limitWords = limit => usd(limit.most) + "，" + counted(limit);
// The same for the question before the payment.
function lossLines(x, limit) {
  const [intime, silent] = objecting(x);
  return [...partsOf(x).flatMap(([name, p]) => [[name + intime + "，最多损失", usd(p.buyer_objects)], [name + silent + "，最多损失", usd(p.buyer_silent)]]),
    ["你的每单损失限额", limit ? limitWords(limit) : "没有设置"]];
}
// Of an order that is paid and still open. Orders of earlier versions say less, or nothing.
function stakeLines(v) {
  const done = Boolean(v.confirmed && v.confirmed.output), x = v.exposure, p = x && (done && x.confirmed || x.first);
  if (p) return [["争议时最多损失", objecting(x)[0] + " " + money(p.buyer_objects) + "，" + objecting(x)[1] + " " + usd(p.buyer_silent)]];
  const old = v.at_risk && v.at_risk[done ? "after_a_confirmation" : "before_first_confirmation"];
  return old ? [["争议时最多损失", "按时异议 " + money(old.buyer) + "，没按时异议 " + usd(old.buyer_silent)]] : [];
}
// Each way is enough by itself. `here` is what the page can do about it: {asked, steps, rates, answer(n), cheaper(price)}.
function waysOf(limit, here) {
  const few = (list, n) => list && !list.some(x => x && BigInt(x) <= BigInt(n)) ? "，现在列出的都不符合" : "";
  const words = {
    shorter_question: n => ["把问题缩短到 " + n + " 字符以内" + (here.asked ? "，现在是 " + here.asked + " 字符" : "")],
    shorter_answer: n => ["把“回答最多”降到 " + n + " 字符以内", here.answer && ["改成 " + n + " 字符", () => here.answer(n)]],
    shorter_step: n => ["选每段不超过 " + n + " 字符的卖家" + few(here.steps, n)],
    cheaper: n => here.rates ? ["选输出单价不超过每千字符 " + usd(n) + " 的卖家" + few(here.rates, n)] : ["选每次不超过 " + usd(n) + " 的卖家", here.cheaper && ["只看不超过 " + money(n) + " 的", () => here.cheaper(n)]],
    object_in_time: () => ["让限额只算按时异议的损失。你要自己在验收期内处理，断线或忘记时会损失更多", ["去改算法", () => openOwn({most: limit.most, silent: false})]],
    raise_limit: n => ["把限额提高到 " + usd(n), ["去提高限额", () => openOwn({most: n, silent: limit.silent})]]};
  return limit.ways.filter(w => words[w.way]).map(w => words[w.way](w.most));
}
function refusal(parent, title, reason, ways = [], more = []) {
  const box = el("div", "refused stack", null, parent);
  box.tabIndex = -1;  // the button that does not pay leads here
  el("h3", "", title, box);
  el("p", "", reason, box);
  if (ways.length) {
    el("p", "dim", ways.length > 1 ? "怎样才能下单，任选一种：" : "怎样才能下单：", box);
    const list = el("ul", "", null, box);
    for (const [text, act] of ways) {
      const li = el("li", "row spread", null, list);
      el("span", "", text, li);
      if (act) button(li, act[0], "link", act[1]);
    }
  }
  if (more.length) { const row = el("div", "row", null, box); for (const [text, act] of more) button(row, text, "plain", act); }
  return box;
}
// Why an order may not be placed as it is, drawn into `parent`; null if it may.
function blockedBy(parent, {exposure, limit, damaged}, here) {
  if (damaged) return refusal(parent, "读不出你的损失限额，不能付款", "限额文件已损坏。为了不超过你原来的限额，不接受任何新订单。", [], [["去处理限额", () => openOwn()]]);
  if (!exposure && (limit || own && own.limit)) return refusal(parent, "算不出最多损失，不能付款", "你设了每单损失限额，但这份报价算不出争议时会损失多少。", [["换一个卖家"], ["移除限额", ["去处理限额", () => openOwn()]]]);
  if (limit && !limit.fits) return refusal(parent, "超过你的损失限额，不能付款", "这一单争议时最多损失 " + usd(limit.loss) + "，你的限额是 " + limitWords(limit) + "。", waysOf(limit, here));
  return null;
}
function showCost(parent, {exposure, limit, damaged}) {
  if (exposure) lossTable(parent, exposure);
  else note(parent, "算不出争议时会损失多少。", "amber");
  if (limit && limit.fits) note(parent, "在你的限额内：争议时最多损失 " + usd(limit.loss) + "，限额 " + limitWords(limit) + "。", "green");
  else if (!limit && !damaged) note(parent, "你没有设置每单损失限额，不会因为损失大小拒绝。");
  el("p", "dim small", "这里的数字" + NO_PROOF, parent);
}
// Refused by the program behind the page or by the seller, whose words alone say what was paid or given back.
const REFUSED_FOR = {
  over_loss_limit: () => ["超过你的损失限额", [], [["修改限额", () => openOwn()]]],
  loss_limit_unreadable: () => ["读不出你的损失限额", [["重新设置限额，或移除它"]], [["去处理限额", () => openOwn()]]],
  seller_loss_limit: byUse => ["超过卖家自己的损失限额", [...(byUse ? [["把问题或“回答最多”改短"]] : []), ["换一个卖家"]], []]};
function refusedBy(parent, error, byUse) {
  const [title, ways, more] = REFUSED_FOR[error.code](byUse);
  return refusal(parent, title, error.message + (error.code === "seller_loss_limit" ? "具体数字不公开。" : ""), ways, more);
}

// -- the own limit ----------------------------------------------------------------------------------
async function loadOwn() {
  const root = $("own");
  try { own = await api("limit"); } catch (error) { failed(root, error, loadOwn); return; }
  if (!ownOpen) redraw(root, () => showOwn());  // open: keep what is being written
}
function openOwn(wish) {
  ownOpen = true;
  showOwn(wish);
  $("own").scrollIntoView({block: "center"});
  $("l-most").focus({preventScroll: true});
}
async function saveOwn(most, silent) {
  own = await api("limit", {most, silent});
  ownOpen = false;
  showOwn();
  $("l-open").focus({preventScroll: true});
  toast(own.limit ? "限额已保存：每单最多损失 " + usd(own.limit.most) + "。只管新订单。" : "限额已移除。");
  await limitChanged();
}
function showOwn(wish) {
  const root = $("own"), {limit, damaged} = own || {};
  root.replaceChildren();
  const box = el("div", "panel stack shut", null, root), top = el("div", "row spread", null, box), said = el("div", "row", null, top);
  el("h2", "", "每单损失限额", said);
  said.append(pill(damaged ? "文件已损坏" : limit ? usd(limit.most) : "没有设置", damaged ? "red" : limit ? "green" : ""));
  if (limit) el("span", "small dim", counted(limit), said);
  const more = button(top, ownOpen ? "收起" : damaged ? "重新设置" : limit ? "修改" : "设置", "link", () => { ownOpen = !ownOpen; showOwn(); $("l-open").focus({preventScroll: true}); });
  more.id = "l-open";
  more.setAttribute("aria-expanded", String(ownOpen));
  more.setAttribute("aria-label", more.textContent + "每单损失限额");
  if (damaged) note(box, "限额文件读不出来。为了不超过你原来的限额，现在不接受任何新订单。已付款的订单不受影响。请重新设置，或移除它。", "red").setAttribute("role", "status");
  if (damaged && !ownOpen) button(el("div", "row", null, box), "移除限额", "danger", () => saveOwn(null, true));
  if (!ownOpen) return;
  const start = wish || limit || {most: null, silent: true}, form = el("div", "stack", null, box);
  el("p", "dim small", "双方对用量有分歧，或你拒收时，一单最多可能白付多少。超过限额就不付款。", form);
  const most = el("input", "", null, el("label", "", "一单最多损失（" + COIN + "）", el("div", "fields", null, form)));
  most.id = "l-most"; most.inputMode = "decimal"; most.autocomplete = "off"; most.placeholder = "例如 0.1";
  most.value = start.most == null ? "" : money(start.most);
  most.addEventListener("input", () => most.setAttribute("aria-invalid", "false"));
  const label = el("label", "check", null, form), silent = el("input", "", null, label);
  silent.type = "checkbox"; silent.id = "l-silent"; silent.checked = start.silent;
  el("span", "", "算上我没按时异议的情况", label);
  const hint = el("p", "note", "验收期内不操作，就按卖家的说法付款，例如断线或忘记时，损失约是按时异议的两倍。取消勾选，表示你自己会在验收期内处理。", form);
  hint.id = "l-hint"; silent.setAttribute("aria-describedby", hint.id);
  el("p", "note", "限额" + NO_PROOF + "它只存在本机，不会告诉卖家，也不影响已付款的订单。", form);
  const row = el("div", "row", null, form);
  button(row, "保存限额", "do", () => {
    const n = units(most.value);
    most.setAttribute("aria-invalid", String(!n));
    if (!n) { most.focus(); throw new Error("限额请填大于 0 的金额，最多 6 位小数。"); }
    return saveOwn(n, silent.checked);
  });
  if (limit || damaged) button(row, "移除限额", "danger", () => saveOwn(null, true));
}
