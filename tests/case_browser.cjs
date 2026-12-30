// One disagreement from both sides, wide and narrow, against a running demo: countdown, what can be proven, the worst for
// each, objection, answer, correction, and files of evidence, also a changed one. Not part of CI: needs Playwright.
//   uv run python scripts/hall_demo.py --json urls.json
//   node tests/case_browser.cjs urls.json [folder for pictures]
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {chromium} = require("playwright");
const {contrast, piece} = require("./browser_help.cjs");
const urls = JSON.parse(fs.readFileSync(process.argv[2], "utf8")), folder = process.argv[3];
const SECRET = "示例说明：<b>这段文字只留在本机</b>";

async function main() {
  const browser = await chromium.launch(), seen = [], keep = fs.mkdtempSync(path.join(os.tmpdir(), "case-"));
  async function open(url, width) {
    const context = await browser.newContext({viewport: {width, height: 900}, deviceScaleFactor: 2, locale: "zh-CN", acceptDownloads: true});
    const page = await context.newPage();
    page.on("pageerror", e => seen.push("error " + e.message));
    page.on("console", m => { if (m.type() === "error") seen.push("console " + m.text()); });
    page.on("request", r => { if (!/^(blob:)?http:\/\/127\.0\.0\.1:/.test(r.url())) seen.push("outside " + r.url()); });
    await page.goto(url);
    return page;
  }
  // The whole of one case: readable, not too wide, and a picture of it.
  async function good(page, box, name) {
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert.ok(wide <= 0, name + " is " + wide + " px too wide");
    const {found, texts} = await contrast(page, ".case");
    assert.ok(texts > 20, "texts were looked at");
    assert.deepEqual(found, [], name + ": hard to read");
    const small = await box.locator("button:visible").evaluateAll(all => all.filter(b => b.isConnected && !b.classList.contains("link") && b.getBoundingClientRect().height < 32).map(b => b.outerHTML + b.getBoundingClientRect().height));
    assert.deepEqual(small, [], "buttons large enough to hit");
    if (folder) { await page.locator("#toast").waitFor({state: "hidden"}); await piece(box, path.join(folder, name + ".png")); }
  }
  async function enter(page, name, yes) {
    await page.locator(".case").getByRole("button", {name, exact: true}).click();
    const box = page.locator("dialog");
    await box.locator("textarea").fill(SECRET);
    assert.ok(await box.getByRole("button", {name: yes}).isDisabled(), "nothing without the tick");
    await box.getByRole("checkbox").last().check();
    await box.getByRole("button", {name: yes}).click();
  }
  const found = (box, code) => box.locator('[data-finding="' + code + '"]');
  const balance = page => page.locator("#who").textContent();

  const hall = await open(urls.hall, 1280);
  await hall.locator(".offer").first().waitFor();
  const order = await hall.evaluate(async () => {
    const row = rows.find(r => money(r.price) === "0.25"), d = await api("quotes", {listing: row.node, revision: row.revision, budget: String(row.price)});
    await api("quotes/" + d.id + "/reserve", {});
    const paid = await api("quotes/" + d.id + "/pay", {amount: d.price, prompt: "示例问题", max_tokens: 64, agreed: true});
    for (;;) {
      const o = (await api("orders")).orders.find(o => o.order === paid.order);
      if (o.state === "Delivered" && o.answer === "ready") return o.order;
      await new Promise(go => setTimeout(go, 300));
    }
  });
  const place = page => page.locator('.case[data-order="' + order + '"]');
  const show = async page => {
    await page.getByRole("tab", {name: "我的订单"}).click();
    await page.getByRole("button", {name: "争议中心"}).first().click();
    await place(page).getByText("证据时间线").waitFor();
    return place(page);
  };

  // Delivered: the time runs, and what each can still lose is said before anybody decides.
  let box = await show(hall);
  const clock = box.locator('[data-clock="review"] .big'), first = await clock.textContent();
  assert.match(first, /^\d\d:\d\d:\d\d$|天/);
  await hall.waitForFunction(was => document.querySelector('[data-clock="review"] .big').textContent !== was, first, {timeout: 65000});
  assert.match(await box.locator('[data-side="buyer"]').innerText(), /按时提出异议\s*0\.125 模拟 USDC\s*一直不操作\s*0\.25 模拟 USDC/);
  assert.match(await box.locator('[data-side="seller"]').innerText(), /被拒收\s*0\.125 模拟 USDC/);
  await found(box, "as_delivered").getByText("事实").waitFor();
  await box.getByText("没有争议").waitFor();
  assert.equal(await box.getByText("示例问题").count(), 0, "the question is not part of it");
  await good(hall, box, "case-open-wide");
  // The seller sees the same order in its list.
  const console_ = await open(urls.console, 390), cases = console_.locator("#cases");
  await cases.getByText("款项还没结清").waitFor();
  await cases.getByRole("button", {name: "查看"}).first().click();
  await place(console_).getByText("没有争议").waitFor();

  // Rejected: no breach is found, so it is a matter of taste, and nobody gets the money again.
  await hall.evaluate(async order => { const o = (await api("orders")).orders.find(o => o.order === order); await api("orders/" + order + "/reject", {amount: o.amount, agreed: true}); await loadOrders(true); }, order);
  await box.getByText("只剩质量分歧").waitFor({timeout: 15000});
  await box.getByText("三项相加等于锁定的 0.25 模拟 USDC").waitFor();
  await hall.reload();
  await hall.locator(".offer").first().waitFor();
  const money = await balance(hall);
  await console_.reload();
  await cases.getByRole("button", {name: "查看"}).first().click();
  // The list comes late. What one opens as soon as the case shows the appeal must not be shut by it.
  let go; const late = new Promise(done => { go = done; });
  await console_.route(/\/api\/cases$/, async r => { await late; await r.continue(); });
  setTimeout(go, 3000);
  await enter(console_, "申诉", "登记申诉");
  await place(console_).getByText("已申诉，待复核").waitFor({timeout: 15000});
  assert.equal(await console_.getByText("这段文字只留在本机").count(), 0, "one's own words only when asked for");
  await place(console_).getByRole("button", {name: "看我写的说明"}).click();
  go(); await console_.waitForTimeout(1000);
  assert.equal(await place(console_).locator(".said b").count(), 0, "words are not turned into the page");
  await place(console_).getByText("<b>这段文字只留在本机</b>").waitFor();
  await good(console_, place(console_), "case-seller-narrow");

  // The buyer on a phone answers, and checks a file of the seller.
  const phone = await open(urls.hall, 390);
  box = await show(phone);
  await box.getByText("已申诉，待复核").waitFor();
  assert.equal(await phone.getByText("这段文字只留在本机").count(), 0, "nothing of the other side's words");
  await enter(phone, "登记我的说明", "登记说明");
  await box.getByText("双方已说明，待复核").waitFor({timeout: 15000});
  const [saved] = await Promise.all([console_.waitForEvent("download"), (async () => {
    await place(console_).getByRole("button", {name: "导出证据文件"}).click();
    await console_.locator("dialog").getByRole("checkbox").check();
    await console_.locator("dialog").getByRole("button", {name: "保存文件"}).click();
  })()]);
  const whole = path.join(keep, "case.json"), changed = path.join(keep, "changed.json"), broken = path.join(keep, "broken.json");
  await saved.saveAs(whole);
  const files = JSON.parse(fs.readFileSync(whole, "utf8"));
  assert.deepEqual(files.map(f => f.kind || "receipt"), ["receipt", "appeal"]);
  fs.writeFileSync(changed, JSON.stringify([{...files[0], output: "改过的回答"}, {...files[1], text: "改过的说明"}, files[0], files[0]]));
  fs.writeFileSync(broken, "no evidence");
  const input = box.getByLabel("核对对方给你的证据文件");
  await input.setInputFiles(whole);
  await box.getByText("申诉理由").or(box.getByText("“" + SECRET + "”")).first().waitFor();
  assert.equal(await box.getByText("可用", {exact: true}).count(), 2);
  await input.setInputFiles(changed);
  await box.getByText("回答与签名不符").waitFor();
  await box.getByText("与链上登记不符").waitFor();
  await box.getByText("与前一份重复").waitFor();
  await good(phone, box, "case-buyer-narrow");
  await input.setInputFiles(broken);
  await phone.getByText("这不是证据文件。").waitFor();
  await enter(phone, "更正：我拒收错了", "确认更正");
  await box.getByText("已更正", {exact: true}).waitFor({timeout: 15000});
  await phone.reload();
  await phone.locator("#who").getByText("模拟").first().waitFor();
  assert.equal(await balance(phone), money, "no money moved");
  await hall.reload();
  await good(hall, await show(hall), "case-closed-wide");
  await browser.close();
  assert.deepEqual(seen, []);
  console.log("PASS: one case from both sides, wide and narrow: countdown, findings, stakes, objection, answer, correction, evidence.");
}
main().catch(e => { console.error(e); process.exit(1); });
