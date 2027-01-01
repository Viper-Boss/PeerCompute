"use strict";
// One order as both sides see it when they disagree. The hall and the console show the same view, each from its side.
const SELLER_SIDE = Boolean($("cases"));
const caseApi = SELLER_SIDE
  ? {view: order => api("case", {order}), check: (order, files) => api("case-check", {order, files}), files: (order, all) => api("case-evidence", {order, with_answer: all}),
    path: () => "appeal", wrap: (order, body) => ({order, ...body})}
  : {view: order => api("orders/" + order + "/case"), check: (order, files) => api("orders/" + order + "/case/check", {files}),
    files: (order, all) => api("orders/" + order + "/case/evidence", {with_answer: all}), path: order => "orders/" + order + "/dispute", wrap: (_, body) => body};
const WHO = {buyer: SELLER_SIDE ? "买家" : "你", seller: SELLER_SIDE ? "你" : "卖家", anyone: "任何人", contract: "合约", maintenance: "维护费账户", "somebody else": "其他地址",
  "trusted reviewer": "你信任的复核方", "unknown reviewer": "其他复核方，不采信", reviewer: "复核方"};
const HAPPENED = {paid: "锁定款项", counted: "上报字数", delivered: "交付（只有摘要上链）", confirmed: "已签名确认收到", objected: "提出异议", fee: "扣除维护费", kept: "转账失败，款项由合约留给", settled: "结算", refunded: "全额退款", rejected: "拒收"};
const POSITION = {"against the rejection": "支持申诉", "for the rejection": "支持拒收", unclear: "无法判断", "taken back": "撤回"};
const CLOCK = {delivery: ["交付还剩", "交付期限已过", "到期未交付，买家可以单独全额退款，不需要任何人同意。"], review: ["异议还剩", "异议期已过", "到期没有异议，卖家可以单独收款，不需要任何人同意。"],
  appeal: ["申诉还剩", "申诉期已过", "到期不申诉，记录保持原样。"], statements: ["说明和复核还剩", "说明期已过", "到期没人回应也会结束，不判定谁有错，款项不变。"]};
const NEXT_STEP = {refund: "全额退款", confirm: "验收并付款", reject: "提出异议或拒收", claim: "把应得的付给卖家", appeal: "申诉", answer: "登记说明", "appeal-withdrawal": "撤回申诉", "rejection-withdrawal": "更正拒收"};
const n = f => f.characters;
const FOUND_CASE = {
  late: () => "卖家没有在期限内交付", other_answer_signed: () => "卖家签名的回答，与链上交付的不是同一份", other_count_signed: () => "卖家签名的字数，与链上上报的不同",
  counted_too_much: f => "卖家比实际交付的回答多报了 " + n(f) + " 字符",
  gave_back: () => "卖家在期限内主动全额退款", no_objection: () => "买家在异议期内没有提出异议", received: f => "买家签名确认收到了 " + n(f) + " 字符。只表示收到，不表示满意",
  as_delivered: () => "卖家签名的回执，与链上交付的摘要一致", empty: () => "交付的回答是空的", not_on_the_chain_yet: () => "卖家已签名，但还没有在链上交付",
  payment_missing: () => "链上查不到这笔付款，可能被链撤回。重新出现之前不会继续",
  only_the_sellers_count: f => n(f) + " 字符只有卖家的计数，买家没有签名", nothing_arrived: () => "本机没有收到结果。这只是本机的说法，无法向别人证明",
  shows_another_answer: () => "登记时附的回答不是交付的那一份。看不出是谁弄错",
  own_record_bad_signature: () => "本机保存的内容签名不对，不能作为依据", own_record_other_text: () => "本机保存的回答与签名不符，不能作为依据",
  own_record_other_order: () => "本机保存的内容属于别的订单", own_record_other_contract: () => "本机保存的内容属于别的合约", own_record_unreadable: () => "本机保存的内容无法读取"};
const BASIS = {chain: "依据：链上记录", signature: "依据：签名", text: "依据：回答原文与摘要"};
const ABOUT = {"checkable breach": ["有可核实的违约", "red"], quality: ["只剩质量分歧", "amber"], corrected: ["已更正", "green"], none: ["没有争议", ""]};
const NOT_FIT = {unreadable: "无法读取", same_again: "与前一份重复，不重复计算", other_contract: "属于别的合约", other_order: "属于别的订单", bad_signature: "签名不是这一单的当事方", other_text: "回答与签名不符",
  not_entered: "与链上登记不符，可能被改过或没登记过"};
const FILES = {receipt: "卖家签名的交付回执", confirmation: "买家签名的收到确认", unknown: "文件"};
const CASE_STATE = {Funded: ["已锁款", "amber"], Delivered: ["待验收", "amber"], Settled: ["已付款", "green"], Rejected: ["已拒收", ""], Refunded: ["已退款", ""], missing: ["付款不在链上", "red"]};
// Counts down by itself. The chain decides by the time of its blocks, so near the end this is only a guide.
function countdown(clock) {
  const node = el("div", "big num");
  node.dataset.until = Date.now() + 1000 * clock.left;
  tick(node);
  return node;
}
function tick(node) {
  const left = Math.max(0, Math.round((Number(node.dataset.until) - Date.now()) / 1000)), two = k => String(k).padStart(2, "0");
  node.textContent = left >= 86400 ? Math.floor(left / 86400) + " 天 " + Math.floor(left % 86400 / 3600) + " 小时" : two(Math.floor(left / 3600)) + ":" + two(Math.floor(left % 3600 / 60)) + ":" + two(left % 60);
}
setInterval(() => document.querySelectorAll("[data-until]").forEach(tick), 1000);
function listed(root, findings) {
  const list = el("ul", "", null, root);
  for (const [kind, name, cls] of [["breach", "违约", "red"], ["fact", "事实", "green"], ["claim", "一方说法", "amber"]])
    for (const f of findings.filter(f => f.kind === kind)) {
      const item = el("li", "", null, list);
      item.dataset.finding = f.code;
      item.append(pill(name, cls), (FOUND_CASE[f.code] || (() => f.code))(f) + "。");
      if (kind !== "claim") el("small", "dim", " " + BASIS[f.basis], item);
    }
  if (!findings.length) el("li", "dim", "目前没有。", list);
}
function worstFor(root, c) {
  const both = el("div", "halves", null, root);
  const half = (side, title, lines) => { const box = el("div", "", null, both); box.dataset.side = side; el("h4", "", title, box); pairs(box, lines); };
  if (c.final) {
    half("buyer", WHO.buyer + (SELLER_SIDE ? "" : "（买家）"), [["退回", usd(c.final.back)], ["共付出", usd(String(BigInt(c.amount) - BigInt(c.final.back)))]]);
    half("seller", WHO.seller + (SELLER_SIDE ? "（卖家）" : ""), [["净得", usd(c.final.seller_net)], ["维护费", usd(c.final.fee)]]);
    el("p", "small dim", "已经结束，款项不会再变。" + (c.final.adds_up ? "三项相加等于锁定的 " + usd(c.amount) + "。" : "三项相加与锁定金额不符，请核对。"), root);
    if (Object.keys(c.final.failed_then).length) note(root, "结束时有款项没能转出，可能当时币被暂停或账户被冻结。款项由合约留着，只能付给本人，领取后到账。", "amber");
    return;
  }
  const s = c.stakes;
  if (!s) return;
  half("buyer", "买家最多付出", [["按时提出异议", usd(s.buyer.objecting)], ["一直不操作", usd(s.buyer.silent)]]);
  half("seller", "卖家最多少收", [["被拒收", usd(s.seller.rejected)], ["买家失联", usd(s.seller.buyer_silent)], ["自己没按时交付", s.seller.not_delivered_in_time && usd(s.seller.not_delivered_in_time)]]);
  el("p", "small dim", (s.may_grow ? "按现在停止计算，继续确认后会增加。" : "") + "回答没有用时，以上付出也拿不回来。" + (s.if.rejected.fee === "0" ? "" : "卖家所得里另扣 1% 维护费。"), root);
}
function events(root, c) {
  const list = el("ol", "line", null, root);
  for (const e of c.timeline) {
    const item = el("li", "text" in e ? "word" : "", null, list), said = el("div", "", null, null);
    el("span", "dim num", moment(e.at), item);
    item.append(said);
    said.append((WHO[e.by] || "未知") + "：" + (HAPPENED[e.what] || NEXT_STEP[e.what] || ENTRIES[e.what]) + (e.position ? "，" + POSITION[e.position] : "")
      + (e.characters ? "，问题 " + e.characters[0] + " + 回答 " + e.characters[1] + " 字符" : "") + (e.for ? WHO[e.for === "somebody else" ? "maintenance" : e.for] : "") + (e.amount ? "，" + usd(e.amount) : ""));
    // One's own words only when asked for: somebody else may look at the screen.
    if (e.text) button(el("div", "", null, said), "看我写的说明", "link", () => said.lastChild.replaceChildren(el("div", "said", "“" + e.text + "”")));
    if (e.text_missing) el("div", "amber", "本机的正文已丢失或被改动，与链上摘要对不上。", said);
    el("small", "dim", "区块 " + e.block + " · " + e.index + (e.digest ? " · 摘要 " + brief(e.digest) : "") + (e.text ? " · 正文只在本机" : ""), item);
  }
  if (!c.timeline.length) el("li", "dim", "链上没有记录。", list);
}
function fullOrderNode(order) {
  const text = String(order);
  if (typeof document === "undefined" || typeof Node === "undefined") return text;
  const node = el("code", "case-order-id", text);
  if (node.style) {
    node.style.overflowWrap = "anywhere";
    node.style.wordBreak = "break-all";
    node.style.whiteSpace = "normal";
  }
  return node;
}
function evidenceFilename(order) {
  const text = String(order == null ? "" : order);
  if (/^0x[0-9a-fA-F]{64}$/.test(text)) return "case-" + text.slice(2).toLowerCase() + ".json";
  const safe = text.replace(/[^0-9a-zA-Z_-]/g, "").slice(0, 64) || "order";
  return "case-" + safe + ".json";
}
async function saveFiles(order) {
  const all = await ask({title: "导出证据文件", lines: [["订单号", fullOrderNode(order)]], yes: "保存文件", write: null, agree: "我知道收到文件的人能看到回答和我写的说明。", warn: "文件包含签名、回答原文和你登记过的说明，不含问题。只存到你的电脑，不会上传。"});
  if (!all) return;
  const made = await caseApi.files(order, true);
  if (made?.order !== order || !Array.isArray(made.files) || made.files.some(file => file?.order !== order))
    throw new Error("证据的订单号与本单不符，未保存文件。请先核对原单。");
  if (!made.files.length) throw new Error("没有可核实属于本单的证据，未保存文件。");
  const link = el("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(made.files, null, 1)], {type: "application/json"}));
  link.download = evidenceFilename(order);
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  toast("已保存 " + made.files.length + " 份证据。" + (made.left_out ? "另有 " + made.left_out + " 份无法核实，未导出。" : ""));
}
function checker(root, order) {
  const label = el("label", "", "核对对方给你的证据文件", root), input = el("input", "", null, label), out = el("div", "stack", null, root);
  let checkSeq = 0;
  input.type = "file";
  input.accept = ".json,application/json";
  input.addEventListener("change", async () => {
    const seq = ++checkSeq;
    out.replaceChildren();
    try {
      const file = input.files && input.files[0];
      if (!file) throw new Error("这不是证据文件。");
      const raw = await file.text();
      if (seq !== checkSeq || ("isConnected" in out && !out.isConnected)) return;
      let files;
      try { files = [].concat(JSON.parse(raw)); } catch { throw new Error("这不是证据文件。"); }
      const said = await caseApi.check(order, files.slice(0, 10));
      if (seq !== checkSeq || ("isConnected" in out && !out.isConnected)) return;
      out.replaceChildren();
      const list = el("ul", "", null, out);
      for (const f of said.files) {
        const item = el("li", "", null, list);
        item.append(pill(f.fits ? "可用" : "不能用", f.fits ? "green" : "red"), (FILES[f.file] || ENTRIES[f.file]) + (f.fits ? "" : "：" + NOT_FIT[f.why]));
        if (f.text) el("div", "said", "“" + f.text + "”", item);
      }
      el("h4", "", "这些文件能证明", out);
      listed(out, said.findings);
    } catch (error) {
      if (seq !== checkSeq || ("isConnected" in out && !out.isConnected)) return;
      toast(error.message, true);
    }
    if (seq === checkSeq) input.value = "";
  });
}
const WORDS = {
  appeal: {title: "对拒收提出申诉", write: "申诉理由（只留在本机）", yes: "登记申诉", agree: "公开这次申诉的摘要。", extra: "把交付的结果一起存进本机文件，便于以后交给复核方", warn: "每单只能申诉一次。申诉不会退回款项，也不判定谁有错。"},
  "appeal-withdrawal": {title: "撤回申诉", write: "撤回原因（只留在本机）", yes: "确认撤回", danger: true, agree: "撤回后不能再次申诉。"},
  answer: {title: "回应卖家的申诉", write: "你的说明（只留在本机）", yes: "登记说明", agree: "公开这次登记的摘要。", extra: "把收到的结果一起存进本机文件，便于以后交给复核方", warn: "每单只能登记一次。不回应也不等于承认。"},
  "rejection-withdrawal": {title: "更正拒收", write: "更正原因（只留在本机）", yes: "确认更正", danger: true, agree: "我确认当时的拒收是误操作。", warn: "更正不能撤回，款项也不会重新分配。原来的拒收记录会保留。"}};
const PRESS = {appeal: ["申诉", "plain"], "appeal-withdrawal": ["撤回申诉", "danger"], answer: ["登记我的说明", "plain"], "rejection-withdrawal": ["更正：我拒收错了", "danger"]};
const caseInFlight = new Set();
let caseAskSeq = 0;
const caseInFlightKey = (order, entry) => JSON.stringify([String(order), String(entry)]);
function syncCaseButtons(inflightKey, busy) {
  if (typeof document === "undefined" || typeof document.querySelectorAll !== "function") return;
  for (const btn of document.querySelectorAll("button")) {
    if (btn.dataset && btn.dataset.caseKey === inflightKey) btn.disabled = busy;
  }
}
function caseButton(parent, order, entry, label, cls, act) {
  const inflightKey = caseInFlightKey(order, entry);
  const btn = button(parent, label, cls, act);
  if (btn.dataset) btn.dataset.caseKey = inflightKey;
  if (caseInFlight.has(inflightKey)) btn.disabled = true;
  return btn;
}
async function enterCase(order, entry, holds) {
  const inflightKey = caseInFlightKey(order, entry);
  if (caseInFlight.has(inflightKey)) return false;
  caseInFlight.add(inflightKey);
  syncCaseButtons(inflightKey, true);
  const askSeq = ++caseAskSeq;
  try {
    const words = {...WORDS[entry]};
    if (words.extra) {
      let canAttach;
      if (holds == null) {
        let fresh = null, readOk = false;
        try {
          fresh = await caseApi.view(order);
          readOk = true;
        } catch {
          readOk = false;
        }
        if (askSeq !== caseAskSeq || (typeof document !== "undefined" && typeof document.querySelector === "function" && document.querySelector("dialog[open]"))) return false;
        const validView = Boolean(
          readOk
          && fresh && typeof fresh === "object" && !Array.isArray(fresh)
          && fresh.order === order
          && fresh.holds && typeof fresh.holds === "object" && !Array.isArray(fresh.holds)
          && typeof fresh.holds.answer === "boolean"
        );
        if (!validView) {
          canAttach = false;
          words.warn = (words.warn ? words.warn + " " : "") + "未能核实本机是否仍保留回答，本次登记不会附带回答原文。";
        } else {
          canAttach = fresh.holds.answer === true;
        }
      } else {
        canAttach = Boolean(holds && typeof holds === "object" && holds.answer === true);
      }
      if (!canAttach) delete words.extra;
    }
    const said = await ask({...words, lines: [["订单号", fullOrderNode(order)], ["款项", "不变"]]});
    if (!said) return false;
    // Sent again with the same words it is found, and not entered twice.
    const done = await change(caseApi.path(order), caseApi.wrap(order, {entry, text: said.text, with_answer: said.extra, agreed: true}), {
      name: words.yes, about: order + entry, happened: async () => { const now = await caseApi.view(order); return now.timeline.some(e => e.what === entry) || (now.sending ? null : false); }, again: () => SELLER_SIDE ? loadCases() : null});
    toast(done.already ? "之前已经登记过，没有重复登记。" : "已登记。正文只保存在本机。");
    return true;
  } finally {
    caseInFlight.delete(inflightKey);
    syncCaseButtons(inflightKey, false);
  }
}
const caseViewSeq = new WeakMap();
async function showCase(o, root) {
  if (typeof openCases !== "undefined") openCases.add(o.order);
  const seq = (caseViewSeq.get(root) || 0) + 1;
  caseViewSeq.set(root, seq);
  if (root.dataset && root.dataset.order && root.dataset.order !== o.order) {
    root.replaceChildren();
    root.dataset.order = o.order;
    el("p", "small dim", "正在加载争议详情…", root);
  } else if (root.dataset && !root.dataset.order) {
    root.dataset.order = o.order;
  }
  const isCurrent = () =>
    caseViewSeq.get(root) === seq
    && (!("isConnected" in root) || root.isConnected)
    && (!SELLER_SIDE || shownCase === o.order)
    && (SELLER_SIDE || typeof openCases === "undefined" || openCases.has(o.order));
  let c;
  try {
    c = await caseApi.view(o.order);
  } catch (error) {
    if (!isCurrent()) return;
    throw error;
  }
  if (!isCurrent()) return;
  if (c?.order !== o.order) {
    root.replaceChildren();
    note(root, "返回的争议记录与本单不符，请重新查询原单。", "red");
    return;
  }
  const active = typeof document !== "undefined" ? document.activeElement : null;
  const wasPressedInside = typeof pressed !== "undefined" && pressed
    && typeof root.contains === "function" && root.contains(pressed)
    && (!active || active === document.body);
  const hadFocus = Boolean(
    (active && active !== root && typeof root.contains === "function" && root.contains(active))
    || wasPressedInside
  );
  let heading = null;
  const draw = () => {
    root.className = "case stack";
    root.dataset.order = o.order;
    root.replaceChildren();
    const top = el("div", "row spread", null, root), marks = el("span", "row");
    heading = el("h3", "", "争议中心（本机模拟）", top);
    top.append(marks);
    marks.append(pill(...ABOUT[c.question]), ...(c.status ? [pill(...STATUS[c.status])] : []));
    pairs(root, [["订单号", fullOrderNode(o.order)]]);
    for (const clock of c.clocks) {
      const box = el("div", "", null, root), [running, over, then] = CLOCK[clock.step];
      box.dataset.clock = clock.step;
      el("small", "dim", clock.over ? over : running, box);
      if (!clock.over) box.append(countdown(clock));
      el("p", "small dim", then + (clock.over ? "" : "截止 " + moment(clock.until) + "，以链上区块时间为准。"), box);
    }
    worstFor(root, c);
    const known = el("div", "", null, root);
    el("h4", "", "哪些能核实", known);
    listed(known, c.findings);
    if (c.question === "quality") note(root, "没有发现可核实的违约，剩下的是对质量的看法。程序无法判断回答好不好，也不能证明卖家运行了哪个模型。款项已按合约分配，不会因为谁的说法而改变。", "amber");
    if (c.status && c.kind === "staged") el("p", "small dim", "按量订单的拒收一旦更正，就不再影响卖家评分。历史记录仍保留。", root);
    const line = el("div", "", null, root);
    el("h4", "", "证据时间线", line);
    events(line, c);
    const ways = el("div", "", null, root), row = el("div", "row", null, root), mine = c.side;
    el("h4", "", "可以怎么做", ways);
    const list = el("ul", "", null, ways);
    for (const w of c.ways) {
      const item = el("li", w.open ? "" : "dim", null, list);
      item.append(pill(w.open ? "现在可以" : "现在不行", w.open ? "green" : ""), (WHO[w.who] || w.who) + "：" + NEXT_STEP[w.do] + (!w.open && w.from ? "，" + moment(w.from) + " 起" : w.until ? "，截止 " + moment(w.until) : ""));
      if (w.open && w.who === mine && PRESS[w.do]) caseButton(row, o.order, w.do, ...PRESS[w.do], async () => { if (await enterCase(o.order, w.do, SELLER_SIDE ? null : c.holds)) await (SELLER_SIDE ? loadCases() : showCase(o, root)); });  // drawn once: twice would shut what one opens in between
    }
    if (!c.ways.length) el("li", "dim", "没有需要处理的操作。", list);
    if (c.register === false) note(root, "这一单按旧规则或旧测试链成交，不能登记申诉和说明。款项不受影响。");
    if (c.holds.files) button(row, "导出证据文件", "plain", () => saveFiles(o.order));
    if (c.state !== "missing") checker(el("div", "stack", null, root), o.order);
    note(root, "平台、维护费地址和复核方都没有动用款项的权力，只有合约按上面的规则分配。提示词、回答和说明正文不上链，链上只有订单号、金额、字数、时间和摘要。");
  };
  if (typeof redraw === "function") redraw(root, draw);
  else draw();
  if (hadFocus && typeof document !== "undefined") {
    const now = document.activeElement;
    if ((!now || now === document.body) && heading && typeof heading.focus === "function") {
      heading.tabIndex = -1;
      heading.focus();
    }
  }
}

// -- the seller's list -----------------------------------------------------------------------------------
let shownCase = null;
let casesSeq = 0;
async function loadCases() {
  const seq = ++casesSeq;
  const root = $("cases");
  let place = null;
  ghosts(root);
  try {
    const found = await api("cases");
    if (seq !== casesSeq) return;
    recovered(root);
    redraw(root, () => { place = showCases(found); });
    const target = shownCase;
    if (seq === casesSeq && target && place && (!("isConnected" in place) || place.isConnected)) await showCase({order: target}, place);
  } catch (error) {
    if (seq !== casesSeq) return;
    failed(root, error, loadCases);
  }
}
function showCases(found) {
  const root = $("cases");
  root.replaceChildren();
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box);
  el("h2", "", "争议中心（演练）", top);
  button(top, "刷新", "plain", loadCases);
  note(box, "申诉只公开订单号和摘要，正文留在本机。它不会改变已分配的款项。单方面申诉不影响评分；按量订单的拒收被买家更正，或被评分方信任的复核方否定后，不再计入评分。");
  const place = el("div", ""), open = async order => { if (shownCase !== order) caseAskSeq++; shownCase = order; await showCase({order}, place); };
  const look = order => { const row = el("span", "row"); button(row, "查看", "plain", async () => { await open(order); place.scrollIntoView({block: "nearest"}); }); return row; };
  if (found.running.length) {
    el("h3", "", "款项还没结清", box);
    table(box, [{name: "订单"}, {name: "金额", right: true}, {name: "状态"}, {name: "本阶段截止"}, {name: "操作"}], found.running.map(o =>
      [brief(o.order), o.amount == null ? "—" : money(o.amount), pill(...CASE_STATE[o.state]), o.until == null ? "—" : moment(o.until), look(o.order)]));
    if (found.running.some(o => o.state === "missing")) note(box, "有付款从链上消失，可能是链撤回了区块。程序不再为它写回答。付款重新出现时只交付一次。", "red");
  }
  el("h3", "", "被拒收的订单与申诉", box);
  if (!found.orders) note(box, "这条测试链没有争议登记合约，不能登记申诉。");
  else if (!found.orders.length) note(box, "没有被拒收的订单。");
  else {
    table(box, [{name: "订单"}, {name: "金额", right: true}, {name: "状态"}, {name: "登记"}, {name: "操作"}], found.orders.map(o => {
      const row = look(o.order), has = kind => o.entries.some(e => e.entry === kind);
      const act = entry => async () => { if (await enterCase(o.order, entry, null)) await loadCases(); };
      if (o.status === "no appeal") caseButton(row, o.order, "appeal", "申诉", "plain", act("appeal"));
      else if (has("appeal") && !has("appeal-withdrawal")) caseButton(row, o.order, "appeal-withdrawal", "撤回申诉", "danger", act("appeal-withdrawal"));
      return [brief(o.order) + (o.by_use ? " · 按量，已确认 " + o.by_use.confirmed + " / 上报 " + o.by_use.reported + " 字符" : ""), money(o.amount), pill(...STATUS[o.status]), o.entries.map(e => ENTRIES[e.entry]).join("、") || "—", row];
    }));
    if (found.total > found.orders.length) el("p", "dim small", "只显示最近 " + found.orders.length + " 单，共 " + found.total + " 单。", box);
  }
  box.append(place);
  return place;
}
