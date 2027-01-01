// Run: node tests/test_paid_out_ui.cjs src/peercompute/web answers.json
// Node's built-ins only. What the page of the buyer's orders says was paid, from the answers of the program, by the way the page takes: loadOrders.
// answers.json: [{name, orders, streams, says, hint, metered?}]; streams null: that question got no answer.
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const {Element} = require("./test_bill_ui.cjs");
const read = name => fs.readFileSync(path.join(process.argv[2], name), "utf8"), cases = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

let now = null;
const nodes = {}, page = {innerWidth: 1280, URLSearchParams, Node: Element, console, setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, addEventListener() {},
  location: {hash: "#key=k", pathname: "/", reload() {}}, history: {replaceState() {}}, sessionStorage: {getItem: () => null, setItem() {}, removeItem() {}},
  fetch: async where => {
    const about = where.slice(5).split("?")[0], said = about === "link" ? {state: "online", since: 0} : now[about];
    if (!said) throw new TypeError("no answer");
    return {ok: true, headers: {get: () => "online"}, json: async () => JSON.parse(JSON.stringify(said))};
  }};
const node = name => nodes[name] ||= Object.assign(new Element("section"), {id: name});
page.document = {createElement: tag => new Element(tag), getElementById: node, body: new Element("body"), activeElement: null, querySelector: () => null, querySelectorAll: () => []};
const parts = ["ui.js", "limit.js", "payment.js", "offline.js", "bill.js", "statement.js", "stream.js", "orders.js"].map(read);
vm.runInNewContext(/^const DONE = [^;]*;/m.exec(read("hall.js"))[0] + "\n" + parts.join("\n") + "\nshowOrder = () => {}; Object.assign(this, {loadOrders});", page, {timeout: 3000});

const shown = title => node("orders").find(n => n.className.includes("tile") && n.children.length >= 3).map(n => n.children.map(c => c.textContent)).find(([name]) => name === title);
(async () => {
  for (const one of cases) {
    now = one;
    await page.loadOrders();  // not forced: what is on the page from the case before must not stay
    const [, says, hint] = shown("已付出");
    assert.equal(says, one.says, one.name);
    assert.ok(hint.includes(one.hint), one.name + ": " + hint);
    if (one.metered != null) {  // the fixed-price record is damaged, but the list of requests is intact
      assert.equal(shown("固定价锁定中")[1], "未知", one.name);
      assert.equal(shown("等你决定")[1], "未知", one.name);
      assert.equal(node("orders").find(n => n.id === "o-decide")[0].textContent, "等你决定 未知", one.name);
      assert.equal(shown("按量最多还会花")[1], "0", one.name);
      const [budget] = node("orders").find(n => n.id === "o-budget");
      assert.ok(budget && budget.textContent.includes("按量订单已花费|" + one.metered), one.name);
    }
  }
  console.log(cases.length);
})().catch(error => { console.error(error); process.exitCode = 1; });
