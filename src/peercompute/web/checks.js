"use strict";
const SCENARIOS = {match: "匹配", substitute: "替代（明显较弱）", "close substitute": "替代（能力接近）", "low quality": "低质量", "slightly degraded": "轻度降质",
  missing: "缺测", "changed after signing": "签名后被改动"};
const FOUND = {consistent: ["签名一致", "green"], inconsistent: ["签名不一致", "red"], "not checked": ["签名未检查", ""], similar: ["行为相似", "green"],
  different: ["行为不同", "amber"], "not enough evidence": ["证据不足", ""]};
const percent = x => (x * 100).toFixed(1) + "%";
const rate = r => r == null ? "—" : r.rate == null ? "无法计算" : percent(r.rate) + "（" + percent(r.interval_95[0]) + "–" + percent(r.interval_95[1]) + "）";
let checked = null;
function loadChecks() { showChecks(); }
function showChecks() {
  const root = $("checks"), r = checked;
  root.replaceChildren();
  const top = el("div", "panel stack", null, root);
  el("h2", "", "模型抽检（模拟研究）", top);
  note(top, "作答的是按规则出错的替身程序，没有运行模型，也没有检查任何卖家。抽检通过不能证明卖家运行了哪个模型。结果不影响评分、排序或资金。", "amber");
  const row = el("div", "row", null, top);
  button(row, r ? "用同一种子重跑" : "运行模拟抽检", "do", async () => { checked = await api("checks", {}); showChecks(); });
  el("span", "dim small", "只在本机计算，约需 10 秒，不下单、不付款。", row);
  if (!r) return;
  const s = r.samples, tiles = el("div", "tiles", null, root);
  for (const [name, value, hint] of [
    ["校准样例", String(s.calibration), "只用来确定下限"],
    ["盲测样例", String(s.blind), "与校准样例重复 " + s.in_both + " 题"],
    ["每次抽检", s.per_check + " 题", "每种情况抽检 " + s.checks + " 次"],
    ["一次抽检的成本", money(r.cost.one_check_as_orders), "mUSD，按假设单价 " + money(r.cost.assumed_price)]]) {
    const t = el("div", "panel tile", null, tiles);
    el("small", "dim", name, t); el("div", "big num", value, t); el("small", "dim", hint, t);
  }
  const blind = el("div", "panel stack", null, root);
  el("h2", "", "盲测结果", blind);
  table(blind, [{name: "情况"}, {name: "相似", right: true}, {name: "不同", right: true}, {name: "证据不足", right: true}, {name: "误报率", right: true}, {name: "漏报率", right: true}, {name: "耗时", right: true}],
    Object.entries(r.blind).map(([name, b]) => [SCENARIOS[name], b.similar, b.different, b.not_enough_evidence, rate(b.false_alarms), rate(b.misses), b.seconds.toFixed(2) + " 秒"]));
  el("p", "dim small", "误报：模型匹配却判为不同。漏报：模型不匹配却判为相似。证据不足的不计入。括号内为 95% 区间。耗时是替身程序的，真实模型会慢得多。", blind);
  const one = el("div", "panel stack", null, root);
  el("h2", "", "三种结论分开看", one);
  table(one, [{name: "情况"}, {name: "签名"}, {name: "行为"}, {name: "可用答案", right: true}],
    r.one_check_with_signatures.map(x => [SCENARIOS[x.scenario], pill(...FOUND[x.signature]), pill(...FOUND[x.behaviour]), x.evidence.usable + " / " + x.evidence.asked]));
  el("p", "dim small", "每种情况取第一次抽检，未经挑选，单次结果可能漏报或误报。替代和降质的签名同样一致：签名只说明答案由卖家发出，不说明用了什么模型。", one);
  pairs(el("div", "panel stack", null, root), [["固定种子", String(r.seed)], ["与参考一致的下限", percent(r.limits.agree)], ["答对的下限", percent(r.limits.correct)],
    ["可用答案至少", percent(r.limits.enough)], ["校准耗时", r.seconds.calibration.toFixed(2) + " 秒"], ["盲测耗时", r.seconds.blind.toFixed(2) + " 秒"], ["实际支付", r.cost.really_paid + " mUSD"]]);
}
