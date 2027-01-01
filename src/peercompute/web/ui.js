"use strict";
// Whatever sellers write reaches the page through textContent only.
const $ = id => document.getElementById(id);
const key = (() => {
  const given = new URLSearchParams(location.hash.slice(1)).get("key");
  if (given) {
    sessionStorage.setItem("key", given);
    history.replaceState(null, "", location.pathname);
  }
  return sessionStorage.getItem("key") || "";
})();
// The program was started again and its new address was opened in this very tab: the key above is the old one then.
if (typeof addEventListener === "function") addEventListener("hashchange", () => { if (new URLSearchParams(location.hash.slice(1)).get("key")) location.reload(); });
function el(tag, cls, text, parent) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  if (parent) parent.append(node);
  return node;
}
// Two programs used one wallet at the same moment: Chinese, English. Whatever was to be signed certainly did not happen.
const SHARED = {number_taken: ["另一个程序同时用了这个模拟钱包，先用掉了同一个交易序号。", "Another program used this simulated wallet at the same moment and took the same transaction number first."],
  displaced: ["另一个程序同时用了这个模拟钱包，它的交易用同一个序号入了块，取代了这一单的交易。", "Another program used this simulated wallet at the same moment. Its transaction got into a block with the same number, in place of this one."],
  wallet_busy: ["另一个程序正在用这个模拟钱包，或刚刚改动了它的授权。", "Another program was using this simulated wallet, or had just changed its allowance."]};
// What is added to the words of the program where the reason is another program or another folder with the same wallet.
const inEnglish = code => SHARED[code] ? " " + SHARED[code][1] + " This had no effect, and the price was not the reason." : ALSO[code] ? " " + ALSO[code] : code === "interrupted" ? BEFORE_THE_CUT : "";
const BEFORE_THE_CUT = " It was begun before the connection was lost and has stopped. Nothing was signed, sent or paid by it. Look at the order or the bill first, and press again if you still want it.";
const ALSO = {older_records: "This wallet has paid orders that are not recorded in this folder: an old backup, or another folder or program with the same wallet. No new order, nothing was paid now. Run buyer reconcile to see which. Then close the programs of this folder and run buyer reconcile --accept to order again.",
  folder_taken: "Another program already works on the orders by use of this folder, one program at a time. Nothing was done here. Use that program, or close it first. Fixed prices are not affected.",
  list_missing: "The list of requests (requests.sqlite) is gone from this folder, although market api was used with it. Without it nobody knows which requests were paid, or how much of the budget is used. So nothing new is ordered and no request is repeated. Nothing was signed or paid now. Whether this request was paid before is not known: look at your orders, which can still be confirmed, disputed or refunded. Keep the folder, close its programs, put back a copy of that file from the same time, then start again. An older copy leaves out later orders.",
  list_behind: "The list of requests (requests.sqlite) is not complete: an order by use was paid, or may have been, for a request that is not on it. It may be an older copy, or an earlier version of the program began an empty one. The same request could be paid twice, and nobody knows how much of the budget is used. So nothing new is ordered and no request is repeated. Nothing was signed or paid now. Look at your orders, which can still be confirmed, disputed or refunded. The list is not changed or rebuilt. Keep the folder, close its programs, save the present file elsewhere, put back a copy from the same time as the orders, then start again.",
  records_unread: "A folder with the records of your orders cannot be read. That does not mean that there are none or that nothing was paid for them. No new order until it can be read again. Nothing was paid now, and your question was not sent."};
let pressed = null;  // a button at work is disabled, which takes the keyboard away from it
function button(parent, text, cls, act) {
  const node = el("button", cls, text, parent);
  node.type = "button";
  node.addEventListener("click", async () => {
    if (node.disabled) return;
    const held = document.activeElement === node;
    if (held) pressed = node;
    node.disabled = true;
    try { await act(); } catch (error) { toast(error.message + inEnglish(error.code), true); } finally {
      node.disabled = false;
      if (pressed === node) pressed = null;
      if (held && node.isConnected && document.activeElement === document.body) node.focus({preventScroll: true});
    }
  });
  return node;
}
function pairs(parent, list) {
  const dl = el("dl", "", null, parent);
  for (const [name, value, cls] of list) {
    if (value == null) continue;
    el("dt", "", name, dl);
    el("dd", "num " + (cls || ""), value instanceof Node ? null : value, dl).append(...(value instanceof Node ? [value] : []));
  }
  return dl;
}
function table(parent, heads, rows) {
  const node = el("table", "", null, parent), top = el("tr", "", null, el("thead", "", null, node));
  heads.forEach(h => el("th", h.right ? "r" : "", h.name, top));
  const body = el("tbody", "", null, node);
  for (const cells of rows) {
    const tr = el("tr", "", null, body);
    cells.forEach((cell, i) => {
      const td = el("td", heads[i].right ? "r num" : "", null, tr);
      td.dataset.k = heads[i].name;
      td.append(cell instanceof Node ? cell : String(cell ?? "—"));
    });
  }
  return node;
}
function pill(text, cls) { return el("span", "pill " + (cls || ""), text); }
function note(parent, text, cls) { return el("p", "note " + (cls || ""), text, parent); }

// -- what the desks of both sides share ---------------------------------------------------------------
function tiles(parent, list) {
  const box = el("div", "tiles", null, parent);
  for (const [name, value, hint] of list) {
    const t = el("div", "panel tile", null, box);
    el("small", "dim", name, t); el("div", "big num", value, t); el("small", "dim", hint, t);
  }
  return box;
}
// Parts of a whole, with their names below: the colour alone says nothing. `max` and the parts are whole numbers.
function gauge(parent, {label, max, parts, stop, rest}) {
  const box = el("div", "gauge", null, parent), bar = el("div", "bar", null, box), words = el("div", "legend", null, box), all = BigInt(max);
  const share = n => all > 0n ? Number(BigInt(n) * 10000n / all) / 100 : 0;
  bar.setAttribute("role", "img");
  bar.setAttribute("aria-label", label);
  el("span", "all", label, words);
  for (const [n, look, name] of parts) {
    el("i", look, null, bar).style.width = Math.min(100, share(n)) + "%";
    el("span", "of " + look, name, words);
  }
  if (rest) el("span", "of", rest, words);
  if (stop) { el("b", "", null, bar).style.left = Math.min(100, share(stop[0])) + "%"; el("span", "of stop", stop[1], words); }
  return box;
}
// How far something is. state: done, now, ahead, bad (went wrong), open (one may still do something). Returns `end`, a place in the last step.
const STEP = {done: "已完成", now: "进行中", ahead: "还没到", bad: "未按时", open: "可以登记"};
function steps(parent, list) {
  const track = el("ol", "steps", null, parent);
  for (const s of list) {
    const li = el("li", s.state, null, track);
    if (s.state === "now") li.setAttribute("aria-current", "step");
    el("b", "", s.name, li);
    el("span", "only", "，" + STEP[s.state], li);
    if (s.at) el("small", "num", moment(s.at), li);
    if (s.text) el("small", "num", s.text, li);
  }
  track.end = track.lastElementChild;
  return track;
}
// Drawing a part anew must not take the keyboard away from whoever is in it.
function redraw(root, draw) {
  const at = pressed && document.activeElement === document.body ? pressed : document.activeElement, inside = at && at !== root && root.contains(at);
  const box = inside && (at.closest("[id]") || root), folds = n => [...n.querySelectorAll("[aria-expanded]")];
  const spot = inside && {id: at.id, tag: at.tagName, text: at.textContent, box: box.id, fold: folds(box).indexOf(at)};
  draw();
  if (!inside || root.contains(document.activeElement)) return;
  const now = (spot.box && $(spot.box)) || root;
  const next = (spot.id && $(spot.id)) || [...now.querySelectorAll(spot.tag)].find(n => n.textContent === spot.text) || (spot.fold >= 0 && folds(now)[spot.fold]);
  if (next) next.focus({preventScroll: true});
}
function ghosts(root) {  // only while there is nothing at all to see
  if (root.childElementCount) return;
  const box = el("div", "panel ghosts", null, root);
  box.setAttribute("role", "status");
  el("span", "only", "正在读取……", box);
  for (let i = 0; i < 4; i++) el("i", "", null, box);
}
// What was read before stays, with the reason above it and a way to try again.
function failed(root, error, again) {
  const old = root.querySelector(":scope>.failed"), before = [...root.children].some(n => n !== old && !n.classList.contains("ghosts"));
  if (old && old.firstElementChild.textContent.startsWith(error.message)) return;
  if (old) old.remove();
  root.querySelectorAll(":scope>.ghosts").forEach(n => n.remove());
  const box = el("div", "failed panel row spread");
  box.setAttribute("role", "alert");
  el("p", "", error.message + (before ? " 下面是之前读到的内容，可能已经变了。" : ""), box);
  button(box, "再试一次", "plain", again);
  root.prepend(box);
}
const recovered = root => root.querySelectorAll(":scope>.failed,:scope>.ghosts").forEach(n => n.remove());

class Trouble extends Error {
  constructor(code, message, unsure, order) { super(message); this.code = code; this.unsure = Boolean(unsure); this.order = order || null; }  // order: the one it is about, if the program names one
}
// Whether the program is connected to the test chain and checked, as the header of its answers says: online, lost, or offline if it was
// started without the chain. offline.js shows it, and gives the two others. The seller's console has no such door: always online there.
let link = "online", linkTurn = 0, linkKnown = null, linkHeard = null, linkMoved = null;
// Both from statement.js: what hears of a change of the link, and the button of an order's statement. Without that file there is none.
let moneyPart = () => {};
const linkClosed = () => link !== "online";
function needLink(looking) {  // before anything is sent
  if (looking ? link === "offline" : linkClosed()) throw new Trouble("read_only", looking ? "现在是离线只读，这里只能看账单。这不表示没有数据。 Offline: only the bill can be seen here. This does not mean that there is no data."
    : "现在是只读，这次操作没有执行，也不会自动重试。请先点“重新连接并核对”。 Read only: this was not done and will not be tried again by itself. Press “Connect and check” first.");
}
async function api(path, body) {
  const about = path.split("?")[0], asks = ["link", "link/check"].includes(about);
  if (!asks) {
    await linkKnown;
    if (body !== undefined || about !== "bill" && !/^orders\/0x[0-9a-f]{64}\/money$/.test(about)) needLink(body === undefined);  // these two are kept
  }
  const turn = linkTurn;
  const options = {headers: {"x-peercompute-key": key}, cache: "no-store"};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["content-type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  let response, said;
  try {
    response = await fetch("/api/" + path, options);
    said = await response.json();
    const heard = response.headers && response.headers.get("x-peercompute-link");
    if (heard && linkHeard && !asks && turn === linkTurn) linkHeard(heard);  // not one that was asked for before the last check
  } catch {
    throw new Trouble("offline", "连不上本机程序。请确认终端里的程序还在运行，然后刷新。");
  }
  if (response.ok) return said;
  throw new Trouble(said.error, (said.message || "操作没有成功。") + (said.retry_after_s ? " 约 " + said.retry_after_s + " 秒后可再试。" : ""), said.unsure, said.order);
}
// For whatever has an effect. Without an answer it may have happened or not: that stays in sight, can be looked up, and is not sent
// again before somebody looked. `happened` reads the state anew: true, false, or null while nobody can say. Words instead of false
// say why it certainly did not happen. `again(now)` draws it.
const doubts = new Map();  // what the button does, by what it is about
function doubt({name, about, happened, again}) {
  if (doubts.has(about)) return;
  const box = el("div", "note amber row spread doubt");
  box.setAttribute("role", "status");
  el("p", "", "待核实：" + name + "。没有收到回应，可能已经生效，也可能没有。核实之前请不要重复操作。", box);
  const look = async () => {
    const said = await happened().catch(() => null), why = typeof said === "string" ? said : "", now = why ? false : said;
    if (now === null) throw new Trouble("unsure", "仍待核实：暂时读不到状态，或交易还没有入块。请稍后再核实一次。");
    look.over();
    try { if (again) await again(now); } finally {  // drawing another part of the page takes older words away
      toast("已核实：" + name + (now ? "已经生效，没有重复操作。" : "没有生效。" + (why || "需要的话可以再操作一次。")), !now);
    }
  };
  look.over = () => { doubts.delete(about); box.remove(); };
  const check = button(box, "去核实", "do", look);
  look.point = () => { box.scrollIntoView({block: "center"}); check.focus({preventScroll: true}); };
  doubts.set(about, look);
  document.querySelector("main").prepend(box);
  box.scrollIntoView({block: "center"});  // the button may be far below
}
async function change(path, body, {name, happened, again, about = path}) {
  if (doubts.has(about)) throw new Trouble("unsure", "上一次操作还待核实。请先点“去核实”，不要重复操作。");
  try { return await api(path, body); } catch (error) {
    if (error.code !== "offline" && !error.unsure) throw error;
    doubt({name, about, happened, again});
    throw new Trouble("unsure", "待核实：" + name + "。没有收到回应，不确定是否已经生效。请点“去核实”。");
  }
}
let toasting;
function toast(text, bad) {
  const box = $("toast");
  box.textContent = text;
  box.className = bad ? "bad" : "";
  box.hidden = false;
  clearTimeout(toasting);
  toasting = setTimeout(() => { box.hidden = true; }, bad ? 9000 : 4500);
}
// Resolves to true only if the user ticked the sentence and pressed the button.
const STATUS = {"no appeal": ["未申诉", ""], appealed: ["已申诉，待复核", "amber"], answered: ["双方已说明，待复核", "amber"], "against the rejection": ["复核支持申诉", "green"],
  "for the rejection": ["复核支持拒收", ""], unclear: ["复核认为无法判断", ""], "reviewers disagree": ["复核意见矛盾", "amber"], "no review in time": ["到期无人复核", ""],
  "appeal withdrawn": ["卖家已撤回申诉", ""], "rejection withdrawn": ["买家已更正拒收", "green"]};
const ENTRIES = {appeal: "卖家申诉", answer: "买家说明", review: "复核", "review-correction": "复核更正", "appeal-withdrawal": "卖家撤回申诉", "rejection-withdrawal": "买家更正拒收"};
// With `write`, a text is asked for as well and the answer is {text, extra} instead of true.
function ask({title, lines, warn, agree, yes, danger, write, extra}) {
  needLink();
  return new Promise(resolve => {
    const box = el("dialog", "stack", null, document.body);
    el("h2", "", title, box);
    pairs(box, lines);
    if (warn) note(box, warn, "amber");
    const check = words => {
      const label = el("label", "check", null, box), input = el("input", "", null, label);
      input.type = "checkbox";
      el("span", "", words, label);
      return input;
    };
    const words = write && el("textarea", "", null, el("label", "", write, box)), more = extra && check(extra), tick = check(agree);
    if (words) words.maxLength = 4000;
    const row = el("div", "row", null, box);
    const go = el("button", danger ? "danger" : "do", yes, row);
    go.type = "button";
    go.disabled = true;
    const ready = () => { go.disabled = !tick.checked || Boolean(words && !words.value.trim()); };
    tick.addEventListener("change", ready);
    if (words) words.addEventListener("input", ready);
    let answer = false;
    go.addEventListener("click", () => { answer = words ? {text: words.value, extra: Boolean(more && more.checked)} : true; box.close(); });
    const no = el("button", "plain", "返回，不操作", row);
    no.type = "button";
    no.addEventListener("click", () => box.close());
    box.addEventListener("close", () => { box.remove(); resolve(answer); });
    box.showModal();
  });
}
function money(units) {
  const n = BigInt(units), rest = String(n % 1000000n).padStart(6, "0").replace(/0+$/, "");
  return String(n / 1000000n) + (rest ? "." + rest : "");
}
function ether(wei) {  // test coins of the chain, which pay for transactions
  if (wei == null) return null;
  const n = Number(BigInt(wei)) / 1e18;
  return (n === 0 ? "0" : n < 1e-6 ? "不到 0.000001" : n.toFixed(6).replace(/\.?0+$/, "")) + " 测试 ETH";
}
// The only place that names the coin on the pages. It is worthless and made on this computer, whatever it stands for.
const COIN = "模拟 USDC";
const usd = units => units == null ? "未知" : money(units) + " " + COIN;
document.querySelectorAll(".coin").forEach(n => { n.textContent = COIN + "，没有真实价值，不是真的 USDC。"; });
function units(text) {
  const clean = String(text).trim();
  if (!/^\d{1,18}(\.\d{1,6})?$/.test(clean)) return null;
  const [whole, part = ""] = clean.split(".");
  const n = BigInt(whole + part.padEnd(6, "0"));
  return n > 0n ? String(n) : null;
}
const moment = unix => unix == null ? "未知" : new Date(unix * 1000).toLocaleString("zh-CN", {hour12: false});
function span(s) {
  if (s == null) return "未知";
  if (s < 90) return Math.max(0, Math.round(s)) + " 秒";
  return s < 5400 ? Math.round(s / 60) + " 分钟" : (s / 3600).toFixed(1) + " 小时";
}
const quick = ms => ms == null ? "—" : ms < 1000 ? ms + " 毫秒" : (ms / 1000).toFixed(1) + " 秒";
// A figure and where it comes from: measured, reported by the seller, simulated, or unknown. Unknown is never zero.
const KINDS = {measured: ["实测", "green"], seller: ["卖家自报", ""], statement: ["卖家签名声明", ""], simulated: ["模拟", "amber"], unknown: ["未知", ""]};
const timed = simulated => [simulated ? "simulated" : "measured"];  // a clock in front of a simulated model measures no model
function figure(value, kinds, more) {
  const node = el("span", "figure");
  if (value != null) node.append(el("span", "", value));
  for (const kind of value == null ? ["unknown"] : kinds) node.append(pill(...KINDS[kind]));
  if (more) node.append(el("small", "dim", more));
  return node;
}
// The same in a table, quieter: what the marks mean stands once above it.
const MARKS = {chain: ["链上", "本机测试链上的记录"], reckoned: ["估算", "按你填的字数算出"], measured: ["实测", "本机计时，不证明后端是真实模型"], simulated: ["模拟", "模拟后端或模拟机器"],
  seller: ["自报", "卖家自己说的，未核实"], unknown: ["未知", "没有数据，不当作零"]};
const mark = kind => el("span", "k " + kind, MARKS[kind][0]);
// Counts on while the page is open, so that an old number does not look new.
function since(unix, oldAfter) {
  if (unix == null) return pill(...KINDS.unknown);
  const node = el("span", "");
  node.dataset.at = unix;
  node.dataset.old = oldAfter || "";
  tell(node);
  return node;
}
function tell(node) {
  const age = Math.max(0, Math.floor(Date.now() / 1000 - Number(node.dataset.at))), old = node.dataset.old && age > Number(node.dataset.old);
  node.textContent = span(age) + "前" + (old ? "，已旧，请刷新" : "");
  node.className = old ? "amber" : "";
}
if (typeof setInterval === "function") setInterval(() => document.querySelectorAll("[data-at]").forEach(tell), 1000);
const wait = (free, within) => free == null ? null : free ? "无需等待" : within == null ? null : "最迟 " + span(within) + "后有空位";
// Predictions and figures of the start and the pace. P50: half are better. P95: 95 of 100 are at least that good.
const percentiles = (half, most, unit) => half == null ? null : "P50 " + unit(half) + (most == null ? "" : "，P95 " + unit(most));
const flowUnit = n => n + " 字符/秒", secondsOf = n => (n < 10 ? Math.round(n * 10) / 10 : Math.round(n)) + " 秒";
const firstChar = s => percentiles(s.first_ms_p50, s.first_ms_p95, quick), flowOf = s => percentiles(s.chars_per_s_p50, s.chars_per_s_p5, flowUnit);
const WHY_WAIT = {loading: "正在装载模型", seats: "名额已满", "other model": "显卡正在跑别的模型"};
function startLine(q) {
  if (q.start_within_s == null) return null;
  if (!q.start_within_s) return "可以马上开工";
  return (q.start_typical_s == null ? "" : "通常 " + secondsOf(q.start_typical_s) + "，") + "最迟 " + secondsOf(q.start_within_s) + "后" + (WHY_WAIT[q.why] ? "（" + WHY_WAIT[q.why] + "）" : "");
}
const waitsLine = (p, simulated) => "预测 " + (percentiles(p.foreseen_p50, p.foreseen_p95, secondsOf) || "未知") + (simulated ? "；模拟计时 " : "；实测 ") + (percentiles(p.wait_p50, p.wait_p95, secondsOf) || "未知")
  + (p.in_time_percent == null ? "" : "；" + p.in_time_percent + "% 不晚于预测上限");
// Seats that several machines of one seller share. Without a majority the number is unknown, never zero.
function seatLines(f, alone) {
  if (!f) return [];
  return [["跨机空位", f.confirmed ? f.free + " / " + f.seats + "，经多数机器确认" : "无法确认，暂不接新单", f.confirmed ? "" : "amber"],
    ["可联系的机器", f.answering + " / " + f.machines + "，至少需要 " + f.needed + " 台" + (f.simulated ? "（模拟机器）" : "")],
    ...(alone ? [] : [["排队估时", wait(f.free, f.free_within_s) || "未知"], ["数据时间", moment(f.as_of) + (f.age_s == null ? "" : "，" + span(f.age_s) + "前")]])];
}
// Why a price that follows the market is missing, or is the seller's own number for the time being.
const NO_MARKET = {"no orders": "近 24 小时没有可用的成交", "too few independent orders": "独立成交太少", "all within a short time": "成交集中在很短时间内",
  "out of date": "行情已过期"};
const brief = hex => hex.length > 14 ? hex.slice(0, 6) + "…" + hex.slice(-4) : hex;
const LIMITS = "仅限本机模拟链和测试币。程序只核对签名、订单号、模型配置和结果摘要，不能证明卖家真的运行了该模型。卖家能看到你的问题，请勿填写隐私内容。";
