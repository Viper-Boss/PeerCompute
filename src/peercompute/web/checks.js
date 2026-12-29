"use strict";
const SCENARIOS = {match: "匹配", substitute: "替代（明显较弱）", "close substitute": "替代（能力接近）", "low quality": "低质量", "slightly degraded": "轻度降质",
  missing: "缺测", "changed after signing": "签名后被改动"};
const FOUND = {consistent: ["签名一致", "green"], inconsistent: ["签名不一致", "red"], "not checked": ["签名未检查", ""], similar: ["行为相似", "green"],
  different: ["行为不同", "amber"], "not enough evidence": ["证据不足", ""]};
const percent = x => (x * 100).toFixed(1) + "%";
const rate = r => r == null ? "—" : r.rate == null ? "无法计算" : percent(r.rate) + "（" + percent(r.interval_95[0]) + "–" + percent(r.interval_95[1]) + "）";
let checked = null, stagedReport = null;
const STAGED = {match: "正常", "slightly degraded": "轻度降质", "close substitute": "近似替代", missing: "缺测", "short budget, match": "预算不足（正常）",
  "short budget, slightly degraded": "预算不足（轻度降质）"};
const ARMS = {"rule of 40": "原规则 40 题", "fixed 40": "新指标 40 题", "fixed mean": "固定，同平均题数", "fixed most": "固定，同上限", staged: "分阶段加测"};
const VERDICT = {similar: ["未见变差", "green"], different: ["明显变差", "amber"], uncertain: ["不确定", ""]};
const STRENGTH = {strong: ["证据强", "green"], limited: ["证据有限", "amber"], none: ["证据不足", ""]};
const REASON = {clear: "证据已足够，提前结束", "all samples used": "题数用完后判断", "missing answers": "缺少的回答超过一成", budget: "剩余预算不够再测一轮"};
function loadChecks() { showChecks(); }
function showStaged(root) {
  const r = stagedReport, top = el("div", "panel stack", null, root);
  el("h2", "", "分阶段加测（模拟对照）", top);
  note(top, "先测 40 题，证据不够才加测，最多 240 题。全部是替身程序的模拟，不能证明卖家运行了哪个模型。证据不足不扣分，任何结果都不影响评分、排序或资金。", "amber");
  const row = el("div", "row", null, top);
  button(row, r ? "重跑对照" : "运行分阶段对照", "do", async () => { stagedReport = await api("checks/stages", {}); showChecks(); });
  el("span", "dim small", "只在本机计算，约需 10 秒，不下单、不付款。", row);
  if (!r) return;
  const p = r.plan, tiles = el("div", "tiles", null, root);
  for (const [name, value, hint] of [
    ["费用上限", money(r.cost.limit), COIN + "，按假设单价 " + money(r.cost.assumed_price)],
    ["题数", p.stage + "–" + p.most + " 题", "每阶段 " + p.stage + " 题"],
    ["误报目标", "≤ " + percent(p.aims.false_alarms), "包括全部阶段"],
    ["漏报目标", "≤ " + percent(p.aims.misses), "变差多出 " + percent(p.aims.smallest_loss) + " 时"]]) {
    const t = el("div", "panel tile", null, tiles);
    el("small", "dim", name, t); el("div", "big num", value, t); el("small", "dim", hint, t);
  }
  const one = el("div", "panel stack", null, root);
  el("h2", "", "单次抽检：证据强度与预算", one);
  table(one, [{name: "情况"}, {name: "结论"}, {name: "证据强度"}, {name: "变差的依据", right: true}, {name: "已测题数", right: true}, {name: "已用 / 预算", right: true}, {name: "结束原因"}],
    r.one_check.map(x => {
      const last = x.looks[x.looks.length - 1];
      return [STAGED[x.scenario], pill(...VERDICT[x.finding]), pill(...STRENGTH[x.strength]),
        last && last.times != null ? (last.times >= 100 ? Math.round(last.times) : last.times.toFixed(2)) + " 倍" : "—",
        last ? last.asked : 0, money(last ? last.spent : "0") + " / " + money(x.budget), REASON[x.why]];
    }));
  el("p", "dim small", "每种情况取第一次抽检，未经挑选，单次结果可能出错。“变差的依据”是变差与纯属偶然相比，对这些回答解释得好多少倍：达到 "
    + p.ends_early_from.different + " 倍提前判为变差，降到 " + p.ends_early_from.similar.toFixed(3) + " 倍提前判为未见变差。", one);
  const all = el("div", "panel stack", null, root);
  el("h2", "", "五种方案，同一批回答", all);
  const rows = [];
  for (const name of ["match", "slightly degraded", "close substitute", "missing", "short budget, slightly degraded"])
    for (const [arm, b] of Object.entries(r.blind[name]))
      rows.push([STAGED[name], ARMS[arm], rate(b.false_alarms), rate(b.misses), percent(b.uncertain.rate), b.samples.mean, b.samples.p95, (Number(b.cost.mean) / 1e6).toFixed(2)]);
  table(all, [{name: "情况"}, {name: "方案"}, {name: "误报率", right: true}, {name: "漏报率", right: true}, {name: "不确定", right: true}, {name: "平均题数", right: true}, {name: "95% 以内", right: true}, {name: "平均成本", right: true}], rows);
  el("p", "dim small", "每种情况盲测 " + r.checks + " 次。比例的分母是全部抽检，不确定的也在内，所以少下结论不会让漏报变好看。成本单位为 " + COIN + "，不含自己运行参考的开销。实际支付 0。", all);
}
function showChecks() {
  const root = $("checks");
  root.replaceChildren();
  showStaged(root);
  showFixed(root);
}
function showFixed(root) {
  const r = checked;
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
    ["一次抽检的成本", money(r.cost.one_check_as_orders), COIN + "，按假设单价 " + money(r.cost.assumed_price)]]) {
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
    ["可用答案至少", percent(r.limits.enough)], ["校准耗时", r.seconds.calibration.toFixed(2) + " 秒"], ["盲测耗时", r.seconds.blind.toFixed(2) + " 秒"], ["实际支付", r.cost.really_paid + " " + COIN ]]);
}
