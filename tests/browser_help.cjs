// What several tests in a browser need.
"use strict";
// Shows the details of one offer, if they are not shown yet.
exports.unfold = async card => {
  const more = card.locator('[data-act="more"]');
  await more.waitFor();
  if (await more.getAttribute("aria-expanded") === "false") await more.click();
};
// One part of the page, however long: the strip that stays in sight does not lie over it meanwhile.
exports.piece = async (part, path) => {
  const stick = how => part.page().evaluate(how => { document.querySelector(".strip").style.position = how; }, how);
  await stick("static");
  await part.screenshot({path}).finally(() => stick(""));
};
// The whole page, seen from its top: what stays in sight while scrolling is drawn where one is.
exports.whole = async (page, path) => { await page.evaluate(() => scrollTo(0, 0)); await page.screenshot({path, fullPage: true}); };
// The chain is back: the page stays read only until the user has it checked (web/offline.js). Does nothing if the page never noticed that it was away.
exports.connect = async page => {
  const before = [];
  if (await page.evaluate(() => readLink().then(() => link)) === "online") return;
  const note = r => { if (r.method() === "POST") before.push(new URL(r.url()).pathname); };
  page.on("request", note);
  await page.locator("#link-check").click();
  await page.locator('#link-box[data-state="opened"]').waitFor({timeout: 60000});
  page.off("request", note);
  const sent = before.filter(p => !/\/(link\/check|pick|exposure)$/.test(p));
  if (sent.length) throw new Error("the check sent " + sent);
};
// Every text that is on a page now, against what is really behind it: at least 4.5 to 1, large text 3 to 1 (WCAG 2.2 AA).
exports.contrast = (page, where = "body") => page.evaluate(where => {
  const parse = c => { const n = c.match(/[\d.]+/g).map(Number); return n.length < 4 ? [...n, 1] : n; };
  const over = (top, under) => top.slice(0, 3).map((c, i) => c * top[3] + under[i] * (1 - top[3]));
  const light = c => { const [r, g, b] = c.map(v => (v /= 255) <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4); return .2126 * r + .7152 * g + .0722 * b; };
  const behind = node => {
    const layers = [];
    for (let n = node; n; n = n.parentElement) { const c = parse(getComputedStyle(n).backgroundColor); if (c[3]) layers.push(c); if (c[3] === 1) break; }
    return layers.reverse().reduce((under, c) => over(c, under), [255, 255, 255]);
  };
  const found = [], seen = new Set();
  const look = (node, style, text) => {
    const ground = behind(node), ink = over(parse(style.color), ground), [a, b] = [light(ink), light(ground)];
    const ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05), size = parseFloat(style.fontSize), large = size >= 24 || size >= 18.66 && Number(style.fontWeight) >= 700;
    const name = node.tagName + "." + node.className + " " + ratio.toFixed(2);
    if (ratio < (large ? 3 : 4.5) && !seen.has(name)) { seen.add(name); found.push(name + " “" + text.trim().slice(0, 20) + "”"); }
    return ratio;
  };
  let texts = 0, lowest = 99;
  const root = document.querySelector(where), walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  while (walk.nextNode()) {
    const node = walk.currentNode.parentElement;
    if (!walk.currentNode.data.trim() || ["SCRIPT", "STYLE", "OPTION"].includes(node.tagName) || !node.checkVisibility() || node.closest(":disabled")) continue;
    texts++;
    lowest = Math.min(lowest, look(node, getComputedStyle(node), walk.currentNode.data));
  }
  for (const node of root.querySelectorAll("input:not([type=checkbox]),select,textarea")) if (node.checkVisibility() && !node.disabled) {
    look(node, getComputedStyle(node), node.value);
    if (node.placeholder) lowest = Math.min(lowest, look(node, getComputedStyle(node, "::placeholder"), node.placeholder));
  }
  return {found, texts, lowest: Number(lowest.toFixed(2))};
}, where);
