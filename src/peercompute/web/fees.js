"use strict";
const WAYS = {Funded: "待交付", Delivered: "待验收", Settled: "已结算", Rejected: "已拒收", Refunded: "已退款"};
// The only figures that are meant to be passed on. What is too small is withheld, not shown as zero.
function showWeeks(root, r) {
  const box = el("div", "panel stack", null, root), top = el("div", "row spread", null, box);
  el("h2", "", "每周汇总（可公开）", top);
  if (!r.complete) { note(box, "测试链节点给出的事件不完整或前后矛盾，不生成汇总。上面的数字也可能不全。", "red"); return; }
  top.append(pill("逐块核对完整", "green"));
  const w = r.weeks, least = n => n == null ? "样本不足" : "≥ " + n;
  el("p", "dim small", "只统计已结束的整周（UTC 周一起）。每周少于 " + w.needed.orders + " 单、" + w.needed.buyers + " 个买家或 " + w.needed.sellers + " 个卖家，或某一方占一半以上时不公布。单数按 5 向下取整，金额只保留两位有效数字。", box);
  if (w.rows.length) table(box, [{name: "周"}, {name: "方式"}, {name: "成交单数", right: true}, {name: "成交量（" + COIN + "）", right: true}, {name: "维护费（" + COIN + "）", right: true}, {name: "拒收", right: true}, {name: "退款", right: true}, {name: "申诉", right: true}, {name: "更正", right: true}],
    w.rows.slice(-16).reverse().map(x => [new Date(x.week * 1000).toISOString().slice(0, 10), x.side === "market" ? "市场" : "直连",
      ...(x.withheld ? ["样本不足，不公布", "—", "—", "—", "—", "—", "—"] : [least(x.orders), money(x.volume), money(x.fees), least(x.rejected), least(x.refunded), least(x.appeals), least(x.corrected)])]));
  else note(box, "还没有已结束的整周。");
  pairs(box, [["重建摘要", brief(r.digest)], ["补读的区块", r.blocks_read_again + " 个"]]);
  el("p", "dim small", "这里的门槛只管这张汇总。链上的地址、金额和时间本来就人人可查。", box);
}
async function loadFees() {
  const f = await api("fees"), root = $("fees");
  root.replaceChildren();
  const tiles = el("div", "tiles", null, root);
  for (const [name, value, hint] of [
    ["已入账", f.booked, "合约事件与转账逐笔相符"],
    ["预计", f.estimate_if_settled, "未完成订单全部验收时，尚未收到"],
    ["锁定中", f.locked, "未完成订单的货款，不是维护费"],
    ["地址余额", f.balance, f.balance_agrees ? "等于全部收入减去支出" : "与收支记录不符"]]) {
    const tile = el("div", "panel tile", null, tiles);
    el("small", "dim", name, tile);
    el("div", "big num", money(value), tile);
    el("small", "dim", COIN + " · " + hint, tile);
  }
  if (f.books_agree) note(root, "✓ 账目相符。以上四项口径不同，不能相加。", "green");
  else note(root, "✗ 账目不符，请勿采信这些数字。" + (f.orders_that_do_not_add_up.length ? "有问题的订单：" + f.orders_that_do_not_add_up.map(brief).join("、") : ""), "red");
  showWeeks(root, f.rebuild);
  const orders = el("div", "panel stack", null, root);
  el("h2", "", "逐单核对", orders);
  el("p", "dim small", "验收按全额收 1%，拒收按卖家得到的部分收 1%，退款和直连不收。按量订单只按实际用量收，锁定时的预计按最高支出算。不足 1 个最小单位的部分舍去。", orders);
  if (f.rows.length) table(orders, [{name: "订单"}, {name: "方式"}, {name: "状态"}, {name: "订单金额", right: true}, {name: "预计", right: true}, {name: "已入账", right: true}, {name: "核对"}],
    f.rows.map(r => [brief(r.order), {market: "市场", direct: "直连", metered: "市场，按量（旧规则）", "direct metered": "直连，按量（旧规则）", staged: "市场，按量", "direct staged": "直连，按量"}[r.way], WAYS[r.state], money(r.amount), r.estimate == null ? "—" : money(r.estimate),
      r.booked == null ? "—" : money(r.booked), pill(r.agrees ? "✓ 相符" : "✗ 不符", r.agrees ? "green" : "red")]));
  else note(orders, "还没有订单。");
  if (f.rows_total > f.rows.length) el("p", "dim small", "只显示最近 " + f.rows.length + " 单，合计包含全部 " + f.rows_total + " 单。", orders);
  if (f.direct.orders) el("p", "dim small", "直连 " + f.direct.orders + " 单，共 " + usd(f.direct.volume) + "，维护费为 0。", orders);
  const other = el("div", "panel stack", null, root);
  el("h2", "", "其他收入", other);
  el("p", "dim small", "直接转入维护地址、不属于任何订单的款项。", other);
  if (f.other_income.entries.length) table(other, [{name: "区块"}, {name: "来自"}, {name: "金额", right: true}], f.other_income.entries.map(e => [e.block, brief(e.from), money(e.amount)]));
  else note(other, "没有。");
  const spent = el("div", "panel stack", null, root);
  el("h2", "", "支出", spent);
  el("p", "dim small", "链上只能看到钱转给了谁，看不到用途。没有独立证据的支出一律标为“用途未核实”。", spent);
  if (f.spending.entries.length) table(spent, [{name: "区块"}, {name: "转给"}, {name: "金额", right: true}, {name: "用途"}],
    f.spending.entries.map(e => [e.block, brief(e.to), money(e.amount), pill("用途未核实", "amber")]));
  else note(spent, "没有任何支出记录。");
  const foot = el("div", "panel stack", null, root);
  pairs(foot, [["维护地址", f.maintenance_address], ["截至区块", f.block + " · " + brief(f.block_hash)], ["区块时间", moment(f.timestamp)],
    ["本次运行遇到的链回滚", f.rollbacks_seen + " 次"]]);
  button(foot, "重新核对", "plain", loadFees);
}
