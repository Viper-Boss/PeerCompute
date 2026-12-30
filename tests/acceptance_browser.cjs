// Pictures of both pages for `scripts/acceptance.py --pictures`, which starts this and says what to show.
// Addresses and digests are blotted out before a picture is taken; a picture with anything private is an error.
"use strict";
const assert = require("node:assert/strict");
const {execSync} = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
function playwright() {
  try { return require("playwright"); } catch { return require(path.join(execSync("npm root -g", {encoding: "utf8"}).trim(), "playwright")); }
}
if (process.argv[2] === "--check") {  // before a long run: can a picture be taken here at all
  Promise.resolve().then(() => playwright().chromium.launch()).then(b => b.close()).catch(() => process.exit(1));
  return;
}
const {piece} = require("./browser_help.cjs");
const plan = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));

function blot() {
  const all = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (all.nextNode()) all.currentNode.data = all.currentNode.data.replace(/0x[0-9a-f]{2,}(…[0-9a-f]+)?/gi, "0x……");
  for (const field of document.querySelectorAll("input, textarea")) if (/0x[0-9a-f]{4}/i.test(field.value)) field.value = "0x……";
}
async function main() {
  const browser = await playwright().chromium.launch(), seen = [];
  for (const [size, width] of [["wide", 1280], ["narrow", 390]]) {
    for (const {page: which, tab, name, card, press, part} of plan.shots) {
      const context = await browser.newContext({viewport: {width, height: size === "wide" ? 900 : 1200}, deviceScaleFactor: 2, locale: "zh-CN"});
      const page = await context.newPage();
      page.on("pageerror", e => seen.push("error " + e.message));
      page.on("request", r => { if (!r.url().startsWith("http://127.0.0.1:")) seen.push("outside"); });
      await page.goto(plan.pages[which]);
      if (tab) await page.getByRole("tab", {name: tab}).click();
      if (press) {
        const one = page.locator("article", {hasText: card}).first(), more = one.getByRole("button", {name: /^展开/});
        await one.waitFor();
        if (await more.count()) await more.click();
        await one.getByRole("button", {name: press}).click();
        await page.locator(part).getByText("证据时间线").waitFor();
      }
      await page.waitForLoadState("networkidle").catch(() => {});  // a page that asks again and again is never idle
      const over = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      assert.ok(over <= 0, name + " " + size + " is " + over + " px too wide");
      await page.route("**/*", route => route.abort());  // so that nothing is drawn anew over the blots
      await page.evaluate(blot);
      const text = await page.evaluate(() => document.body.innerText);
      assert.ok(!/0x[0-9a-f]{4}/i.test(text) && !plan.private.some(p => text.includes(p)), "something private on " + name);
      const file = path.join(plan.out, name + "-" + size + ".png");
      if (part) await piece(page.locator(part).first(), file); else await page.screenshot({path: file});
      await context.close();
    }
  }
  assert.deepEqual(seen, []);
  await browser.close();
}
main().catch(e => { console.error(e); process.exit(1); });
