"use strict";
// The simulated wallet. It is a program of its own that alone holds the test key; this page only draws its question and
// brings the answer. The page and the hall see addresses and signed results, never a key.
const ENDINGS = {confirm: "验收并付款", reject: "拒收", refund: "全额退款", claim: "到期领取", dispute: "按你的计数结算", withdraw: "提取待领款项", note: "登记争议记录（只有摘要，不动资金）"};
const chainName = id => id === 31337 ? "31337（本机测试链）" : id + "（其他链，不能签名）";

// Draws one question into `root`. plan: `wallet` of GET /api/wallet, with a question pending. Whatever is pressed is answered by the
// wallet itself; `onChange` then has the page look again.
function walletStep(root, {plan, onSigned, onCancelled, onChange, renewed}) {
  const p = plan.pending, pay = p.kind === "pay";
  root.replaceChildren();
  const tell = async work => {  // a message below an open dialog would be hidden, so it stands in here
    wrongly.hidden = true;
    try { return await work(); } catch (error) { wrongly.textContent = error.message; wrongly.hidden = false; return null; } finally { if (onChange) onChange(); }
  };
  const top = el("div", "row spread", null, root);
  el("h2", "", pay ? "模拟钱包：确认付款" : "模拟钱包：确认操作", top);
  top.append(pill("模拟", "amber"));
  const fields = el("div", "fields", null, root);
  if (renewed && p.state === "waiting") note(root, "内容已重新读取，请核对后再决定。", "amber").setAttribute("role", "status");
  const choose = (name, id, list, now, send) => {
    const box = el("select", "", null, el("label", "", name, fields));
    box.id = id;
    for (const [value, text] of list) el("option", "", text, box).value = value;
    box.value = String(now);
    box.addEventListener("change", () => { box.disabled = true; tell(() => send(Number(box.value))); });
  };
  choose("账户", "w-account", plan.accounts.map((a, i) => [String(i), brief(a) + (i ? "（另一个，模拟切换）" : "")]), plan.account, n => api("wallet/switch", {account: n}));
  choose("链", "w-chain", plan.chains.map(c => [String(c), chainName(c)]), plan.chain_id, n => api("wallet/switch", {chain: n}));
  const wrong = plan.account !== 0 || plan.chain_id !== plan.chains[0];
  if (p.state === "changed") {
    note(root, wrong ? "账户或链已变更，刚才的内容作废，没有签名。请换回原来的账户和链。" : "账户或链曾经变更。请重新核对后再决定。", "amber").setAttribute("role", "alert");
  } else if (pay) {
    pairs(root, [
      ["付款账户", brief(p.account_address)], ["币", p.coin.label], ["收款方", "托管合约 " + brief(p.escrow)], ["卖家", brief(p.seller)], ["订单号", brief(p.order)],
      ["本次授权额度", coins(p.amount, p) + "，只够这一单"], ["最高支出", coins(p.amount, p), "big"],
      ["维护费", p.fee_bps ? "最多 " + coins(p.most_fee, p) + "，从卖家收入中扣，你不多付" : "直连免收"], ["Gas（另付）", "最多 " + ether(p.most_gas)],
      ["卖家没有交付", "全额退回 " + coins(p.back_if_not_delivered, p)],
      [p.by_use ? "没用到的部分" : "拒收", p.by_use ? "结算时退回" : "退回 " + coins(p.back_if_rejected, p)],
      ["请在此前确认", moment(p.answer_by)]]);
    note(root, "确认后会签名两笔交易：授权上面的额度，然后把款项锁进托管合约。各一次，不能用于其他订单。" + (p.by_use ? "接收内容时会自动签收据，总花费不超过最高支出。" : ""));
  } else {
    pairs(root, [["操作", ENDINGS[p.kind] || p.kind, "big"], ["账户", brief(p.account_address)], ["订单号", p.order && brief(p.order)], ["合约", brief(p.escrow)],
      ["争议记录", p.note && ({answer: "买家说明", withdrawRejection: "买家更正拒收"}[p.note] || p.note)], ["退给你", p.back && coins(p.back, p)], ["卖家净得", p.seller_net && coins(p.seller_net, p)], ["维护费", p.fee && coins(p.fee, p)],
      ["Gas（另付）", "最多 " + ether(p.most_gas)]]);
  }
  const wrongly = note(root, "", "red");
  wrongly.hidden = true;
  wrongly.setAttribute("role", "alert");
  note(root, "这是模拟钱包：独立的本机程序保管测试密钥，本页看不到密钥。真实钱包会用自己的窗口询问。", "dim");
  const row = el("div", "row", null, root);
  if (p.state === "changed") {
    const again = button(row, "重新核对", "do", () => tell(() => api("wallet/again", {id: p.id})));
    again.id = "w-again"; again.disabled = wrong;
  } else {
    button(row, pay ? "确认并签名" : "签名", "do", async () => { if (await tell(() => api("wallet/decide", {id: p.id, mark: p.mark, agreed: true})) && onSigned) onSigned(p); }).id = "w-yes";
  }
  button(row, "拒绝，不签名", "plain", async () => { if (await tell(() => api("wallet/decide", {id: p.id, mark: p.mark, agreed: false})) && onCancelled) onCancelled(p); }).id = "w-no";
}
const coins = (units, p) => money(units) + " " + COIN;

// Money that came back while the coin refused the payment. The contract keeps it for this account until somebody asks for it.
(() => {
  let shown = null;
  const look = async () => {
    try {
      await linkKnown;
      if (linkClosed()) return;
      const {owed} = await api("owed"), sum = String(owed.reduce((all, o) => all + BigInt(o.amount), 0n));
      if (shown) { shown.remove(); shown = null; }
      if (owed.length) {
        shown = el("section", "stack", null, null);
        shown.id = "owed";
        note(shown, "有 " + usd(sum) + " 没能转给你（可能当时币被暂停，或账户被冻结）。款项由合约替你留着，只能转到你的账户。", "amber");
        button(el("div", "row", null, shown), "领取待领款项", "do", async () => {
          const said = await change("owed/collect", {}, {name: "领取待领款项", happened: async () => { const now = await api("owed"); return !now.owed.length || (now.sending ? null : false); }, again: () => Promise.all([look(), loadState()])});
          toast(said.collected.length ? "已领取。" : "没有待领款项，可能已经领取过。"); await Promise.all([look(), loadState()]); }).id = "owed-collect";
        $("orders").before(shown);
      }
    } catch { /* an earlier version, or no answer just now */ }
  };
  look();
  setInterval(() => { if (!document.hidden) look(); }, 15000);
})();

// Shows whatever the wallet asks, wherever the page is at that moment.
(() => {
  let box = null, drawn = "", timer, last = {};
  const close = () => { if (box) { box.close(); box.remove(); box = null; drawn = ""; } };
  const signed = () => { close(); for (const ms of [1500, 4000]) setTimeout(() => loadState().catch(() => {}), ms); };  // the balance follows
  const look = async () => {
    clearTimeout(timer);
    let next = 700;
    try {
      await linkKnown;
      const plan = linkClosed() ? {} : (await api("wallet")).wallet;  // nothing can be signed then, and the banner must be within reach
      if (!plan) return;  // this hall signs by itself, or an earlier version
      if (!plan.pending) { close(); next = document.hidden ? 3000 : 700; } else {
        const now = JSON.stringify(plan);
        if (!box) {
          box = el("dialog", "stack", null, document.body);
          box.id = "wallet";
          box.addEventListener("cancel", event => { event.preventDefault(); box.querySelector("#w-no").click(); });  // Escape means no
          box.showModal();
        }
        if (now !== drawn) {
          const p = plan.pending, renewed = p.id === last.id && p.mark !== last.mark;
          drawn = now;
          last = p;
          walletStep(box, {plan, renewed, onSigned: signed, onCancelled: close, onChange: () => { timer = setTimeout(look, 50); }});
          box.querySelector("#w-no").focus();
        }
      }
    } catch { next = 3000; }
    clearTimeout(timer);
    timer = setTimeout(look, next);
  };
  look();
})();
