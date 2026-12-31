"use strict";
// Where the money of one order is: what was allowed, locked, given back, received, taken as maintenance, and what the contract still has.
// The program compares the contract with the coin itself, see statement.py. This only shows it: nothing here pays, signs or collects.
// null means "not known", which is written out and never becomes 0. After the link to the chain was lost, nothing here counts as checked.
const MONEY_BUTTON = "对账 Reconcile", MONEY_AGAIN = "再核对一次（只读） Check again (read only)", MONEY_TITLE = ["这一单的钱在哪里", "Where the money of this order is"];
const MONEY_UNSURE = ["待核实", "to be verified"];  // in place of an amount
const MONEY_ENDLESS = 2n ** 256n - 1n;  // an allowance that never gets smaller, see ENDLESS in statement.py
const MONEY_VERDICTS = {  // the pill, and what it means
  agrees: ["已核对", "Checked", "green", "合约的记录和" + COIN + " 的实际转账逐笔一致。", "The records of the contract and the transfers of the coin itself agree, one by one."],
  open: ["未结", "Open", "amber", "钱还锁在合约里，还没有分给任何一方。", "The money is still locked in the contract. Nothing has been divided yet."],
  unpaid: ["没有付款", "Not paid", "", "确定没有为这一单锁款。", "Nothing was locked for this order, that is certain."],
  unknown: ["待核实", "To be verified", "amber"], unverified: ["待核实", "To be verified", "amber"],
  differs: ["对不上，待核实", "Does not agree", "red", "两个来源互相矛盾，所以不显示金额。下面是核对的每一步和链上事件。", "Two sources contradict each other, so no amounts are shown. Below are the steps of the check and the events on the chain."]};
const MONEY_WHY = {...BILL_WHY, not_read: ["这次没有读完整，没有得出结论", "It could not be read completely this time, so there is no result"], under_way: ["正在付款，还没有结果", "It is being paid right now. There is no result yet"],
  incomplete: ["链上的事件不齐，现在不能下结论", "Some events of the chain are missing, so nothing can be said yet"]};
const MONEY_ADVICE = ["先按订单号核对这一单，不要重新下单，也不要再付款。", "Look up this order. Do not order again and do not pay again."];
const MONEY_CUT = {
  cut: ["连接断开过，还没有重新核对测试链，所以这里都待核实。请点“" + LINK_CHECK.split(" ")[0] + "”，之后会重新读取。", "The connection was lost and the chain was not checked since, so all of this is to be verified. Press “Connect and check”, then it is read anew."],
  silent: ["刚才没有读到新的结果。这是上一次读到的，可能已经变了。", "Nothing new could be read just now. This is from the time before and may have changed."]};
const MONEY_PARTS = [["locked", ["锁款", "Locked"], ""], ["back", ["已退给你", "Returned to you"], "−"], ["seller_net", ["卖家净收", "Seller's net"], "−"], ["fee", ["维护费", "Maintenance"], "−"], ["in_escrow", ["剩余托管", "Still in escrow"], "="]];
const MONEY_SUM = ["锁款 − 已退 − 卖家净收 − 维护费 = 剩余托管", "Locked − returned − seller's net − maintenance = still in escrow"];
const MONEY_WHOSE = {buyer: ["你的", "yours"], seller: ["卖家的", "the seller's"], maintenance: ["维护费", "maintenance"]};
const MONEY_CHECKS = {permitted: ["付款前的授权够这一单", "The allowance before the payment covers it"], paid_in: ["币的转账显示合约收到了锁款", "The coin shows that the contract got the money"],
  rules: ["分账符合规则：市场只收实际成交部分的 1%，向下取整，直连不收", "Divided by the rules: 1% of what was really sold in the market, rounded down, direct none"],
  paid_out: ["每一份都已转出，或者由合约留着", "Each share has left the contract or is kept there"], whole: ["等式成立，一个最小单位都不差", "The equation adds up to the last unit"],
  contract: ["合约里存的和事件一致", "The contract stores the same"], bill: ["和“账单”页一致", "The page Bill says the same"]};
const MONEY_EVENTS = {Approval: ["授权", "Allowance"], Funded: ["锁款", "Locked"], Delivered: ["卖家交付", "Delivered"], Used: ["用量", "Use counted"], Disputed: ["按买家计数", "Buyer's count"], Closed: ["分账", "Divided"],
  FeePaid: ["维护费", "Maintenance"], Owed: ["没能转出，合约留着", "Not transferable, kept"], Withdrawn: ["之后领走", "Collected later"], Transfer: ["币转账", "Coin moved"]};
const MONEY_WORDS = {allowed: ["允许", "allowed"], locked: ["锁款", "locked"], charge: ["应付", "charge"], undisputed: ["双方认可", "undisputed"], to_buyer: ["给买家", "to the buyer"], to_seller: ["给卖家", "to the seller"],
  gross: ["成交", "sold"], fee: ["维护费", "maintenance"], kept: ["留在合约", "kept"], collected: ["领走", "collected"], moved: ["转账", "moved"]};
const MONEY_ROLES = {buyer: ["你", "you"], seller: ["卖家", "seller"], maintenance: ["维护费账户", "maintenance"], escrow: ["合约", "contract"]};
// Which statements are open, by the list they are in. Their boxes stay the same ones while the lists around them are drawn anew.
const moneyOpen = new Map();

/** The button beside an order, and its statement if that is open. facts: read again if they are others than before.
    around: the card in whose end the statement goes, or the row of the bill below which it goes. */
moneyPart = (parent, place, order, facts, around) => {
  const put = place === "bill" ? moneyRow(around) : moneyBelow(around);  // gives the box its place, or takes it away with null
  const name = place + "-" + order, text = JSON.stringify(facts), one = moneyOpen.get(name);
  const toggle = button(parent, MONEY_BUTTON, place === "bill" ? "link" : "plain", () => {
    const was = moneyOpen.get(name), now = was ? null : moneyBox(name, order, text);
    if (was) { moneyOpen.delete(name); was.asked++; } else moneyOpen.set(name, now);
    toggle.setAttribute("aria-expanded", String(!was));
    put(now && now.box);
    if (now) moneyRead(now);  // not waited for: it can be closed again meanwhile
  });
  toggle.classList.add("money-toggle");
  toggle.setAttribute("aria-label", MONEY_BUTTON + " " + brief(order));
  toggle.setAttribute("aria-controls", "money-" + name);
  toggle.setAttribute("aria-expanded", String(Boolean(one)));
  if (!one) return;
  put(one.box);
  if (linkClosed() || one.facts === text && one.old !== "cut") return;
  one.facts = text;
  moneyRead(one);
};
function moneyBelow(card) {  // a place at the end of a card
  const room = el("div", "", null, card);
  room.hidden = true;
  return box => { room.hidden = !box; room.replaceChildren(...(box ? [box] : [])); };
}
function moneyRow(tr) {  // a line of its own below a row of the bill, there only while it is open
  let line = null;
  return box => {
    if (line) line.remove();
    line = box && el("tr", "money-line");
    if (!box) return;
    const cell = el("td", "", null, line);
    cell.colSpan = BILL_HEADS.length;
    cell.append(box);
    tr.after(line);
  };
}
/** Title, verdict and button are made once: the verdict is read aloud when it changes, and the keyboard stays on the button. */
function moneyBox(name, order, facts) {
  const box = el("section", "money-box"), top = el("div", "money-top", null, box), one = {name, order, facts, box, said: null, trouble: null, old: null, asked: 0, busy: false};
  box.id = "money-" + name;
  box.setAttribute("aria-label", MONEY_TITLE.join(" "));
  both(el("h4", "", null, top), MONEY_TITLE);
  one.says = el("div", "money-says", null, box);
  one.says.setAttribute("role", "status");
  one.body = el("div", "money-body", null, box);
  one.again = button(el("div", "row money-foot", null, box), MONEY_AGAIN, "plain", () => moneyRead(one));
  return one;
}
const moneyEmpty = said => Object.values(said.amounts).every(v => v == null);
async function moneyRead(one) {
  const mine = ++one.asked, turn = linkTurn;
  one.busy = true;
  if (linkClosed()) one.old = "cut";
  moneyDraw(one);
  let said = null, trouble = null;
  try { said = await api("orders/" + one.order + "/money"); } catch (error) { trouble = error; }
  if (mine !== one.asked) return;
  one.busy = false;
  const silent = trouble ? trouble.code !== "no_record" : said.verdict === "unknown" && ["unreachable", "not_read"].includes(said.why), before = one.said && one.said.live && !moneyEmpty(one.said);
  if (silent && before) one.old = one.old || "silent";  // what was read before stays in sight, but no longer as checked
  else { one.said = said; one.trouble = trouble; one.old = linkClosed() || turn !== linkTurn ? "cut" : null; }
  moneyDraw(one);
  if (silent && !linkClosed()) await readLink().catch(() => {});  // was it the connection?
}
// The connection was lost, or is there again: what is open is marked at once. It is read anew when its list is drawn after the check.
linkMoved = () => {
  for (const one of moneyOpen.values()) if (linkClosed()) { one.old = "cut"; moneyDraw(one); }
};

/** What the statement may say now. An answer from before a cut is as good as a kept bill: its amounts, all of them to be verified. */
function moneyVerdict({said, old}) {
  if (!said) return "unknown";
  const a = said.amounts, parts = MONEY_PARTS.map(([name]) => a[name]);
  if (said.verdict === "agrees" && (parts.includes(null) || BigInt(a.locked) !== BigInt(a.back) + BigInt(a.seller_net) + BigInt(a.fee) + BigInt(a.in_escrow))) return "differs";  // never shown as checked
  if (!MONEY_VERDICTS[said.verdict]) return "unknown";
  return old && said.live && ["agrees", "open", "unpaid"].includes(said.verdict) ? "unverified" : said.verdict;
}
function moneyDraw(one) {
  const {said, old, trouble, busy, box, says, body} = one, verdict = moneyVerdict(one), look = MONEY_VERDICTS[verdict], reading = busy && !said && !trouble;
  const line = (words, cls) => both(el("p", cls || "", null, says), words);
  box.dataset.verdict = reading ? "reading" : verdict;
  if (busy) body.setAttribute("aria-busy", "true"); else body.removeAttribute("aria-busy");
  says.replaceChildren();
  const mark = pill("", busy ? "amber" : look[2]);
  mark.append((busy ? "正在核对" : look[0]) + " · ", el("span", "", busy ? "Checking" : look[1]));
  mark.lastChild.lang = "en";
  says.append(mark);
  if (reading) { body.replaceChildren(); return; }
  if (trouble) line(trouble.code === "no_record" ? [trouble.message, "No record of this order was found here. That does not mean that nothing was paid."] : [trouble.message, "It could not be read just now. This says nothing about any payment."]);
  else if (verdict === "unverified" && !said.live) line(said.state === "unpaid" ? ["离线。缓存账单里这一单没有付款，之后没有核对过。", "Offline. In the kept bill it was not paid. Not checked since."]
    : MONEY_WHY[said.why] ? [MONEY_WHY[said.why][0] + "。离线，没有核对过。", MONEY_WHY[said.why][1] + ". Offline, not checked."] : ["离线。这是缓存账单里的数字，之后没有核对过。", "Offline. These are the figures of the kept bill. Not checked since."]);
  else if (verdict === "unknown") { const why = MONEY_WHY[said.why] || MONEY_WHY.not_read; line([why[0] + "。", why[1] + "."]); }
  else if (verdict !== "unverified") line(look.slice(3));
  if (old && !busy && link !== "offline") line(MONEY_CUT[old], "money-warn");
  if (["unknown", "unverified", "differs"].includes(verdict)) line(MONEY_ADVICE, "money-advice");
  if (!said) { body.replaceChildren(); return; }
  const unfolded = new Set([...body.querySelectorAll("details")].filter(d => d.open).map(d => d.className));
  redraw(body, () => { body.replaceChildren(); moneyBody(body, said, verdict, said.live && !old, unfolded); });
}

// -- the figures --------------------------------------------------------------------------------------
/** With all six places, so that the points stand below each other. */
function moneySix(units, otherwise) {
  if (units != null && BigInt(units) === MONEY_ENDLESS) { const words = el("span", "sum"); both(words, ["不限额", "no limit"]); return words; }
  const node = amount(units, otherwise);
  if (units != null) { const [whole, part = ""] = money(units).split("."); node.firstChild.textContent = whole + "." + part.padEnd(6, "0"); }
  return node;
}
const moneyPercent = bps => String(bps / 100) + "%";
function moneyBody(body, said, verdict, fresh, unfolded) {
  const a = said.amounts, sure = ["agrees", "open", "unpaid"].includes(verdict), never = said.state === "unpaid", kind = BILL_KINDS[said.kind], way = BY[said.way];
  const about = el("p", "money-about", null, body);
  if (said.model) el("span", "said", said.model, about);
  if (way && kind) both(about, [way[0] + "，" + kind[0], way[1] + ", " + kind[1]]);
  const sheet = el("div", "money-sheet", null, body), left = el("div", "", null, sheet), right = el("div", "money-side", null, sheet);
  const lines = (caption, cls) => { both(el("p", "money-caption" + (sure ? "" : " money-warn"), null, left), caption); return el("dl", "money-lines " + cls, null, left); };
  const row = (list, sign, name, units, otherwise, notes = []) => {
    const dt = el("dt", "", null, list), dd = el("dd", "num", null, list);
    el("span", "money-sign", sign, dt);
    const words = el("div", "", null, dt);
    both(words, name);
    for (const one of notes) if (one) both(words, one, "money-note");
    dd.append(moneySix(units, otherwise));
    return dd;
  };

  // -- before the payment. Not a part of the equation
  const allowed = lines(sure ? ["授权：不是付款，不在等式里", "Allowance: not a payment, not in the equation"] : ["授权：不是付款，不在等式里。待核实", "Allowance: not a payment, not in the equation. To be verified"], "money-allowed");
  row(allowed, "", ["预授权", "Allowed before the payment"], a.authorised, sure ? NOT_KNOWN : MONEY_UNSURE, [a.authorised != null && a.locked != null && BigInt(a.locked) && BigInt(a.authorised) > BigInt(a.locked) && ["比这一单多，合约只取走锁款那么多", "More than this order: the contract only took what is locked"]]).dataset.part = "authorised";
  row(allowed, "", fresh ? ["现在的授权余额", "Allowance left now"] : ["当时的授权余额", "Allowance left then"], a.allowance_left, sure ? NOT_KNOWN : MONEY_UNSURE,
    [["整个钱包给这个合约的，不只是这一单的", "Of the whole wallet for this contract, not of this order"]]).dataset.part = "allowance_left";

  // -- the money itself
  if (verdict !== "differs") {
    const list = lines(sure ? ["款项，" + COIN, "The money, simulated USDC"] : ["款项，" + COIN + "。全部待核实", "The money, simulated USDC. All of it to be verified"], "money-parts");
    const waits = said.waiting && Object.entries(said.waiting).filter(([, v]) => BigInt(v)), cost = said.gross != null && said.fee_bps != null;
    const notes = {
      locked: [said.at_most != null && a.locked == null && ["最多 " + usd(said.at_most) + "（" + inUnits(said.at_most) + "）", "at most this much"]],
      seller_net: [!said.live && a.seller_net != null && ["卖家应得的数。有没有到账，缓存里没有记", "What the seller is due. Whether it arrived was not kept"]],
      fee: [said.way === "direct" ? ["直连不收", "direct: none"] : cost && a.fee != null && (BigInt(said.gross) ? [moneyPercent(said.fee_bps) + " × 成交 " + money(said.gross) + "，向下取整", moneyPercent(said.fee_bps) + " of " + money(said.gross) + " sold, rounded down"] : ["没有成交，不收", "nothing was sold, so none"])],
      in_escrow: [...(waits && waits.length ? [["没能转出，由合约留着：", "Could not be transferred, so the contract keeps it:"], ...waits.map(([who, v]) => [MONEY_WHOSE[who][0] + " " + usd(v), MONEY_WHOSE[who][1]])] : []),
        !said.live && a.locked != null && a.in_escrow == null && ["有没有没转出的钱，缓存里没有记", "Whether something could not be transferred was not kept"]]};
    // What a cut leaves of "certainly not paid" is no zero any more.
    const now = !sure && never ? {} : a, none = sure && said.verdict === "open" || !sure && said.state === "open" && a.locked != null ? sure ? NOT_YET : OPEN_THEN : MONEY_UNSURE;
    for (const [name, words, sign] of MONEY_PARTS) row(list, sign, words, now[name], name === "in_escrow" || name === "locked" ? MONEY_UNSURE : none, notes[name]).dataset.part = name;
    moneyEquation(right, now, never && !sure, none);
  }
  const asOf = el("p", "money-as-of num", null, right);
  if (said.block == null) both(asOf, ["没有读到区块。", "No block was read."]);
  else both(asOf, ["截至区块 " + said.block + (said.as_of == null ? "" : "，" + moment(said.as_of)) + (fresh ? "" : "，之后没有核对"), "Up to block " + said.block + (fresh ? "" : ", not checked since")]);
  if (BILL_RECORDS[said.record] && said.why !== "unreadable" && said.why !== "listed_twice") both(el("p", "", null, right), BILL_RECORDS[said.record].map((words, i) => words + (i ? "." : "。")));
  if (a.allowance_left != null && BigInt(a.allowance_left)) both(el("p", "", null, right), NOT_A_PAYMENT);
  moneyChecks(right, said, verdict, fresh, unfolded);
  moneyEvents(body, said, unfolded);
}
/** In words, in amounts and in whole units. Whatever is not known stands in it as a word. */
function moneyEquation(parent, a, never, none) {
  const box = el("div", "money-equation", null, parent), parts = MONEY_PARTS.map(([name]) => a[name]), some = parts.some(v => v != null);
  both(el("p", "money-words", null, box), MONEY_SUM);
  if (never) { both(el("p", "", null, box), ["当时没有付款，待核实", "Not paid as of then, to be verified"]); return; }
  if (!some) { both(el("p", "", null, box), ["还没有可以核对的金额，待核实", "No amounts yet, to be verified"]); return; }
  const write = (cls, of) => {
    const line = el("p", "num " + cls, null, box);
    MONEY_PARTS.forEach(([name, , sign]) => {
      const part = el("span", "", null, line), known = a[name] != null;  // a sign and its amount stay on one line
      el("span", known ? "" : "money-warn", known ? of(a[name]) : (name === "in_escrow" ? MONEY_UNSURE : none)[0], part);
      if (sign) part.prepend(sign + " ");
      line.append(" ");
    });
    return line;
  };
  write("money-numbers", v => moneySix(v).firstChild.textContent);
  write("money-units", v => String(BigInt(v))).title = "最小单位 units";
}

// -- what it rests on -------------------------------------------------------------------------------------
async function moneyCopy(tx, shown) {
  try { await navigator.clipboard.writeText(tx); } catch {
    shown.textContent = tx;  // to be marked by hand
    throw new Error("浏览器不允许复制。完整交易号已显示，请手动选取。");
  }
  toast("已复制完整交易号。");
}
function moneyFold(parent, cls, words, open) {
  const box = el("details", cls, null, parent);
  both(el("summary", "", null, box), words);
  box.open = open;
  return el("ol", "", null, box);
}
function moneyChecks(parent, said, verdict, fresh, unfolded) {
  const all = said.checks.length, good = said.checks.filter(c => c.ok === true).length, then = fresh ? ["", ""] : ["（当时）", " as of then"];
  if (!all) return;
  const list = moneyFold(parent, "money-checks", good === all ? ["核对 " + all + " 项，全部通过" + then[0], all + " checks, all passed" + then[1]] : ["核对 " + all + " 项，通过 " + good + " 项" + then[0], good + " of " + all + " checks passed" + then[1]],
    verdict === "differs" || unfolded.has("money-checks"));
  for (const c of said.checks) {
    const li = el("li", "", null, list), words = MONEY_CHECKS[c.name] || [c.name, c.name], end = LINK_ENDS[c.ok === true ? 0 : c.ok === false ? 1 : 2];
    li.dataset.ok = String(c.ok);
    el("i", "", end[2], li).setAttribute("aria-hidden", "true");
    both(li, [words[0] + "：" + end[0], words[1] + ": " + end[1]]);
  }
}
function moneyEvents(parent, said, unfolded) {
  if (!said.events.length) return;
  const list = moneyFold(parent, "money-events", ["链上事件 " + said.events.length + " 条", said.events.length + (said.events.length === 1 ? " event" : " events") + " on the chain"], unfolded.has("money-events"));
  for (const e of said.events) {
    const li = el("li", "", null, list), what = el("div", "", null, li), moved = el("div", "money-moved num", null, li), where = el("div", "money-where num", null, li);
    li.dataset.event = e.event;
    both(what, MONEY_EVENTS[e.event] || [e.event, e.event]);
    const [from, to] = [MONEY_ROLES[e.from], MONEY_ROLES[e.to]];
    if (from || to) both(what, [(from ? from[0] : "") + " → " + (to ? to[0] : ""), (from ? from[1] : "") + " → " + (to ? to[1] : "")], "money-note");
    for (const [name, units] of e.parts) { const part = el("div", "", null, moved); both(part, MONEY_WORDS[name] || [name, name]); part.append(moneySix(units)); }
    el("span", "", "区块 block " + e.block + "，" + moment(e.at), where);
    const line = el("div", "row", null, where), shown = el("span", "", "交易 tx " + brief(e.tx), line);
    shown.title = e.tx;
    button(line, "复制 Copy", "link", () => moneyCopy(e.tx, shown)).setAttribute("aria-label", "复制完整交易号 Copy the whole transaction number " + brief(e.tx));
  }
}
