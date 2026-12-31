// Run: node tests/test_by_use_amounts.cjs src/peercompute/web answers.json
// Node's built-ins only. What both pages of the buyer say about orders paid by use and about all requests, from the answers of the program.
// answers.json: [{name, orders, streams, says}]; says: {tile, hint, way, spent, held, all_spent, all_held, limit, left, undecided}, null where the page must name nothing.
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
vm.runInNewContext([/^const DONE = [^;]*;/m, /^let rows = [^;]*;/m].map(line => line.exec(read("hall.js"))[0]).join("\n") + "\n" + parts.join("\n") + "\nshowOrder = () => {}; Object.assign(this, {loadOrders, loadStreamList});", page, {timeout: 3000});

// The rows of the first list of names and values below a node, if there is one.
const rows = root => {
  const [dl] = root.find(n => n.tag === "dl"), all = dl ? dl.children.map(c => c.textContent) : [];
  return Object.fromEntries(all.flatMap((text, i) => i % 2 ? [] : [[text, all[i + 1]]]));
};
const SPENT = "按量订单已花费", HELD = "按量未结订单最多还会花", ALL_SPENT = "计入总额度，已花费", ALL_HELD = "计入总额度，未结最多", LIMIT = "总额度", LEFT = "总额度还剩", UNDECIDED = "计费方式未定，最多";
(async () => {
  for (const {name, says, ...answers} of cases) {
    now = answers;
    await page.loadOrders();  // not forced: what is on the page from the case before must not stay
    await page.loadStreamList();
    const tile = node("orders").find(n => n.className.includes("tile") && n.children.length >= 3).map(n => n.children.map(c => c.textContent)).find(([title]) => title === "按量最多还会花");
    const below = rows({find: f => node("orders").find(n => n.id === "o-budget" && f(n))});
    const above = node("s-list").children.filter(n => n.tag !== "article"), list = rows({find: f => above.flatMap(n => n.find(f))});  // without the cards of the orders
    assert.equal(tile[1], says.tile, name);
    assert.ok(tile[2].includes(says.hint), name + ": " + tile[2]);
    assert.equal(tile.length > 3, Boolean(says.way), name + ": the way to these orders");
    const whole = {[ALL_SPENT]: says.all_spent, [ALL_HELD]: says.all_held, [LIMIT]: says.limit, [LEFT]: says.left, [UNDECIDED]: says.undecided};
    const told = given => Object.fromEntries(Object.entries(given).filter(([, text]) => text != null));
    assert.deepEqual(below, says.silent ? {} : told({[SPENT]: says.spent, ...whole}), name);
    if (says.spent != null) assert.deepEqual(list, told({[SPENT]: says.spent, [HELD]: says.held, ...whole}), name);
    else assert.ok(!Object.keys(list).length && above.some(n => n.textContent.includes(says.instead)), name + ": " + above.map(n => n.textContent));
  }
  console.log(cases.length);
})().catch(error => { console.error(error); process.exitCode = 1; });
