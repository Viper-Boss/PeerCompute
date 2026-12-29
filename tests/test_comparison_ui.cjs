// Run from any directory: node tests/test_comparison_ui.cjs [generated-demo.html|-]
// Node's built-ins only. The optional report supplies JSON, never executable JS.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const template = fs.readFileSync(path.join(__dirname, "../src/peercompute/comparison.html"), "utf8");
const [head, tail] = template.split("%%REPORT%%");
const source = template.match(/<script>([\s\S]*?)<\/script>/)[1];
const now = 1760000000;
assert.match(template, /default-src 'none'/);
assert.doesNotMatch(template, /<script[^>]+src=|\.innerHTML|\.outerHTML|document\.write|fetch\(|XMLHttpRequest|window\.open|<form\b/i);
assert.match(template, /@media\(max-width:700px\)/);
assert.match(template, /overflow-wrap:anywhere/);

class Element {
  constructor(text = "") {
    this.textContent = text;
    this.children = [];
    this.handlers = {};
    this.value = "";
    this.selectedIndex = 1;
    this.style = {setProperty: (key,value) => {this.style[key]=value;}};
  }
  get all() {return [this.textContent,...this.children.map(c => c.all)].join(" ");}
  append(element) {this.children.push(element);}
  replaceChildren() {this.children = [];}
  setAttribute(name,value) {this[name] = value;}
  addEventListener(name,handler) {this.handlers[name] = handler;}
  querySelector(selector) {
    assert.equal(selector, ".on");
    return this.children.find(c => c.className.endsWith(" on"));
  }
  change(field, value) {this[field] = value; this.handlers.input();}
  click() {this.handlers.click();}
  focus() {this.focused = true;}
  scrollIntoView() {this.scrolled = true;}
}

function show(data) {
  const nodes = Object.fromEntries([...template.matchAll(/ id="([^"]+)"/g)].map(m => [m[1], new Element()]));
  nodes.data.textContent = JSON.stringify(data);
  let clock = now * 1000;
  let timer;
  const ctx = {
    Date: class extends Date {static now() {return clock;}},
    setTimeout(fn, ms) {timer={fn,ms}; return 1;},
    clearTimeout() {timer=null;},
    matchMedia() {return {matches:true};},
    document: {
      getElementById:id=>nodes[id],
      createElement(tag) {
        assert.match(tag,/^(span|button|strong|small|div|p|h2|h3|details|summary|b|i)$/);
        return new Element();
      }
    }
  };
  vm.runInNewContext(source, ctx, {timeout:3000});
  nodes.advance = seconds => {
    assert.ok(timer && timer.ms > 0 && timer.ms <= seconds*1000+100);
    clock += seconds*1000;
    timer.fn();
  };
  return nodes;
}

function row(name, changes={}) {
  return {
    node:name,model:"Model 8B",price:"250001",fee:"2500",revision:2,performance:83,
    raw:79,score:79,verified:false,identity_mode:null,identity_expires_at:null,
    new:false,sparse:false,parts:[88,90,50,50],missing:["Q","L"],signals:[],
    state:"available",observed_at:now,expires_at:now+90,load:{slots:2,running:1,queued:0,reported_at:now},
    risk:{hours:0,factor:1,warning:false,peak:null,raised:0,high:0},
    weekly:null,settled_percent:null,rejections:1,refunds:0,
    recent_events:[{block:20,index:3,state:"Rejected"}],...changes
  };
}
function report(...rows) {return {rows,timestamp:now,block:21,demo:false};}

{
  const mock = row("Mock", {verified:true,identity_mode:"mock"});
  const inactive = row("Closed", {verified:true,identity_mode:"verified",identity_expires_at:now+80,state:"paused"});
  const good = row("Active", {score:98,price:"250000"});
  const flagged = row("Flagged", {
    score:28,raw:80,verified:true,identity_mode:"verified",identity_expires_at:now+9,
    signals:["concentrated","reciprocal"], risk:{factor:.35,warning:true,peak:2.4,hours:3,high:3,raised:3}
  });
  const ui=show(report(good,inactive,mock,flagged));
  assert.match(ui.list.children[0].all,/Flagged/);
  assert.match(ui.list.children[1].all,/Mock/);
  assert.match(ui.list.children[2].all,/Active/);
  assert.match(ui.list.children[3].all,/Closed/);
  assert.match(ui.detail.all,/World ID 已验证/);
  assert.match(ui.detail.all,/超量降分/);
  assert.match(ui.detail.all,/0\.35/);
  assert.match(ui.detail.all,/客户集中/);
  assert.match(ui.detail.all,/双向交易/);
  assert.match(ui.detail.all,/付款前/);
  ui.risk.change("checked",true);
  assert.doesNotMatch(ui.list.all,/Flagged/);
  assert.match(ui.detail.all,/模拟认证/);
  assert.doesNotMatch(ui.detail.all,/World ID 已验证/);
  ui.free.change("checked",true);
  ui.wid.change("checked",true);
  assert.equal(ui.list.children.length,1);
  ui.reset.click();
  assert.equal(ui.list.children.length,4);
  ui.advance(9);
  assert.match(ui.detail.all,/认证已过期/);
  assert.match(ui.list.children[0].all,/Mock/);
  ui.free.change("checked",true);
  ui.wid.change("checked",true);
  assert.equal(ui.list.children.length,1);
  ui.advance(7);
  assert.match(ui.count.textContent,/^0 \//);
  ui.reset.click();
  assert.doesNotMatch(ui.list.all,/可开工/);
}
{
  const ui=show(report(
    row("Unknown",{state:"unchecked",observed_at:null}),
    row("NoLocalClock",{observed_at:null}),
    row("Old",{observed_at:now-16}),
    row("OldLoad",{load:{reported_at:now-21}}),
    row("Expired",{expires_at:now}),
    row("Future",{observed_at:now+200}),
    row("Inconsistent",{load:{running:2,slots:2}}),
    row("Undated",{expires_at:null})
  ));
  assert.doesNotMatch(ui.list.all,/可开工/);
  for (const state of ["未探测","数据过期","挂牌过期","槽位满载","状态未知"]) assert.ok(ui.list.all.includes(state));
  ui.free.change("checked",true);
  assert.match(ui.count.textContent,/^0 \//);
  assert.match(ui.detail.all,/暂无/);
  const ready=show(report(row("NearExpiry",{expires_at:now+2})));
  ready.advance(2);
  assert.match(ready.list.all,/挂牌过期/);
}
{
  const busy = show(report(row("Busy", {state:"busy",load:{
    slots:1,running:1,queued:0,reported_at:now,sample_state:"estimated",
    request_output_tokens_per_s_p50:14,completed_output_tokens_per_s:32,reference_tokens:512,
    retry_after_s:2,slow_retry_after_s:9,estimated_finish_s:24,slow_finish_s:41,deadline_risk:true
  }})));
  for(const term of ["未排队","预计重试","2–9 秒","24–41 秒","512","超时风险","14 token/s","32 token/s"]) {
    assert.ok(busy.detail.all.includes(term),term);
  }
  busy.advance(16);
  assert.match(busy.detail.all,/数据过期/);
  assert.doesNotMatch(busy.detail.all,/24–41 秒|14 token\/s|32 token\/s/);
  const held = show(report(row("Held", {state:"busy",load:{slots:1,running:0,reserved:1,queued:0,reported_at:now,
    free_within_s:39,sample_state:"descriptive",samples_at_least:20,sampled_until:now-5,wait_seconds_p50:0,
    backend_seconds_p50:1.5,backend_seconds_p95:2,end_to_end_seconds_p50:2.5}})));
  for (const term of ["槽位满载","1 个名额","也未为你预留","39 秒","至少 20 次","数据截至","首 token 延迟 未知","卖家自报的实测值",
      "实际等待名额 P50 0 s","端到端","2.5 s","预计重试（估计） 未知"]) {
    assert.ok(held.detail.all.replace(/\s+/g," ").includes(term),term);
  }
  const claimed = show(report(row("Claimed", {load:{slots:1,running:0,reserved:1,reported_at:now}})));
  assert.doesNotMatch(claimed.list.all,/可开工/);
  const weak=show(report(row("Low coverage", {state:"busy",load:{
    slots:1,running:1,queued:0,reported_at:now,sample_state:"descriptive",
    retry_after_s:2,slow_retry_after_s:9,estimated_finish_s:24,slow_finish_s:41,deadline_risk:true
  }})));
  assert.match(weak.detail.all,/样本不足/);
  assert.doesNotMatch(weak.detail.all,/2–9 秒|24–41 秒|超时风险/);
}
{
  const seller="0x"+"a".repeat(40)+"/"+"light".repeat(8);
  const model="</script><img src=x onerror=alert(1)>\u202e<script>bad()</script>";
  const price="9007199254740993123456789",fee=String(BigInt(price)/100n);
  const ui=show(report(row(seller,{model,price,fee}),row("Second",{new:true,score:47.5})));
  assert.match(ui.detail.all,/小样本隐藏/);
  assert.match(ui.detail.all,/区块 20 · 日志 3/);
  assert.match(ui.detail.all,/买家拒收/);
  assert.ok(ui.detail.all.includes(seller));
  assert.ok(ui.detail.all.includes("</script><img"));
  assert.doesNotMatch(ui.detail.all,/\u202e/);
  assert.ok(ui.detail.all.includes("9007199254740993123.456789"));
  ui.search.change("value","SECOND");
  assert.match(ui.detail.all,/暂无历史成交/);
  ui.reset.click();
  ui.list.scrollTop=135;
  ui.list.children[1].click();
  assert.equal(ui.list.scrollTop,135);
  assert.equal(ui.detail.scrolled,true);
  assert.equal(ui.list.children[1]["aria-pressed"],"true");
  ui.detail.children.at(-1).click();
  assert.equal(ui.list.children[1].focused,true);
  ui.budget.change("value","0.250000");
  assert.match(ui.count.textContent,/^0 \//);
  ui.budget.change("value",".250001");
  assert.match(ui.count.textContent,/^1 \//);
  for (const x of ["1.0000001","-1","1e3","Infinity","a","."]) {
    ui.budget.change("value",x);
    assert.equal(ui.budget["aria-invalid"],"true");
    assert.match(ui.count.textContent,/请输入/);
  }
  assert.match(show(report()).list.all,/没有有效挂牌/);
}
{
  const risky=row("Risky",{score:27.7,risk:{status:"partial",factor:.35,warning:true,band:"severe",hours:null},evidence:{
    status:"partial",simulated:true,complete_hours:3,above_capacity:[{hour:now-now%3600-3600,ratio:2.3}],earlier_pool:true,
    score_before:79,factor:.35,score_after:27.7}});
  const ui=show({...report(risky),evidence:{ignored:{repeated:2,"<b>odd":1}}});
  for (const term of ["模拟数据","编造","3 / 24","79 × 0.35 → 27.7","2.3 倍","不会清除记录","重复 2 条","其他原因 1 条","不认定欺诈"]) {
    assert.ok(ui.detail.all.includes(term),term);
  }
  const none=show(report(row("None",{evidence:{status:"unknown",simulated:null,complete_hours:0,above_capacity:[],
    earlier_pool:false,score_before:79,factor:1,score_after:79}})));
  assert.match(none.detail.all,/产能未知/);
  assert.doesNotMatch(none.detail.all,/编造/);
}
{
  const huge="90071992547409931234567";
  const moving={mode:"market",now:huge,base:huge,demand_bps:-2500,up_bps:2000,down_bps:1050,floor:"150000",cap:huge,
    negotiable:true,status:"ok",valid_until:now+600};
  const all=show(report(row("Moving",{price:huge,pricing:moving}))).detail.all;
  for (const term of ["跟随市价","市场参考价","90071992547409931.234567","偏闲，向下限靠近 25%","+20% / −10.5%","0.15","可以，成交价不高于当前价",
    "不采用卖家自报","仍可能影响市价"]) {
    assert.ok(all.includes(term),term);
  }
  const own=show(report(row("Own",{pricing:{...moving,mode:"anchor",base:"250000",demand_bps:0,negotiable:false}}))).detail.all;
  assert.match(own,/自定锚价/);
  assert.match(own,/不可以/);
  assert.match(show(report(row("Fixed",{pricing:{mode:"fixed"}}))).detail.all,/固定总价/);
  const odd=show(report(row("Odd",{pricing:{mode:"<img src=x>"}}))).detail.all;
  assert.ok(odd.includes("未知") && !odd.includes("<img"));
}
console.log("PASS: identity priority, fraud flags, TTL, queues, privacy, exact money, text-only seller fields and filters.");

if (process.argv[2]) {
  const page=fs.readFileSync(process.argv[2]==="-"?0:process.argv[2],"utf8").replace(/^\uFEFF/,"").replaceAll("\r\n","\n").trim();
  assert.ok(page.startsWith(head) && page.endsWith(tail.trimEnd()), "Unexpected report template");
  const embedded=page.slice(head.length,page.length-tail.trimEnd().length);
  assert.ok(!embedded.includes("<"), "Report JSON must escape end tags");
  const data=JSON.parse(embedded);
  const ui=show(data);
  if (data.demo) {
    assert.equal(ui.list.children.length,6);
    assert.match(ui.detail.all,/Aurora/);
    ui.list.children[1].click();
    assert.match(ui.detail.all,/Boreal/);
    ui.size.change("selectedIndex",3);
    assert.match(ui.detail.all,/超过 30 秒/);
    ui.list.children[2].click();
    assert.match(ui.detail.all,/0\.35/);
    ui.free.change("checked",true);
    assert.equal(ui.list.children.length,3);
    ui.wid.change("checked",true);
    assert.equal(ui.list.children.length,2);
    ui.risk.change("checked",true);
    assert.equal(ui.list.children.length,1);
    ui.budget.change("value","0.249999");
    assert.equal(ui.count.textContent,"0 / 6 个节点");
  }
  console.log("PASS: generated report parsed, JSON safely delimited, interactions verified.");
}
