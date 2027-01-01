"""Cross-layer reconciliation tests: Anvil events -> real `Income.view()` -> `#51` `console.js` export.

Every test runs against an isolated local test chain (Anvil) and the built-in simulated wallet
(`WalletAccount`). Exported summaries are produced by executing the repository's original
`src/peercompute/web/console.js` inside Node VM (no duplicated export logic, no synthetic JSON).
"""

import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from importlib.resources import files

import pytest
from conftest import START
from test_settlement import issuer

from peercompute import devchain, settlement
from peercompute.chain import Chain
from peercompute.income import DAY, Income
from peercompute.local import load_or_create_key
from peercompute.protocol import CHAIN_ID, PROTOCOL, Offer, Quote, Terms, digest, sign

SETTLED, REFUNDED, REJECTED = 3, 4, 5
MICRO_RE = re.compile(r"^(0|[1-9]\d*)$")
HEX_ZERO = "0x" + "00" * 32
DELIVERY_HASH = "0x" + "22" * 32
WALLET_TIMEOUT = 20.0

TERMS = Terms(
    model="simulated-ledger-model",
    revision="rev-1",
    weights_sha256="none",
    quantization="none",
    license="Apache-2.0",
    backend="simulated",
    max_prompt_chars=4096,
    max_output_tokens=256,
)

# Inline Node VM driver mirroring tests/test_income_export.cjs, loading #51's original scripts verbatim.
_NODE_EXPORT_SCRIPT = r"""
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const webDir = process.argv[1];
const input = JSON.parse(fs.readFileSync(0, "utf8"));

class Element {
  constructor(tag) {
    Object.assign(this, {
      tag, className: "", id: "", textContent: "", dataset: {}, children: [], handlers: {},
      parent: null, disabled: false, href: "", download: "", rel: "", type: "", checked: false,
      value: "", hidden: false, style: {},
    });
  }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get isConnected() { return true; }
  append(...nodes) { for (const n of nodes) if (n && typeof n === "object") { n.parent = this; this.children.push(n); } }
  prepend(...nodes) { for (const n of nodes) if (n && typeof n === "object") { n.parent = this; this.children.unshift(n); } }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); }
  setAttribute(k, v) { this[k] = v; }
  getAttribute(k) { return this[k]; }
  addEventListener(k, fn) { this.handlers[k] = fn; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  contains() { return false; }
  focus() {}
  click() { if (this.onClick) this.onClick(this); }
}

const byId = {};
for (const id of ["live", "income", "price", "idle", "cap", "cap-now", "listings", "cases", "who", "toast"]) {
  const e = new Element("div");
  e.id = id;
  byId[id] = e;
}

const downloads = [];
const revoked = [];
const fetchCalls = [];
const createdElLog = [];
let lastBlob = null;

const sandbox = {
  document: {
    createElement: tag => {
      const e = new Element(tag);
      if (tag === "a") {
        e.onClick = node => downloads.push({href: node.href, download: node.download, rel: node.rel});
      }
      createdElLog.push(e);
      return e;
    },
    getElementById: id => {
      if (byId[id]) return byId[id];
      for (const node of [...createdElLog].reverse()) if (node.id === id) return node;
      return null;
    },
    querySelector: () => new Element("main"),
    querySelectorAll: () => [],
    activeElement: null,
    addEventListener() {},
    body: new Element("body"),
  },
  location: {hash: "#key=local", pathname: "/"},
  sessionStorage: {setItem() {}, getItem: () => "local"},
  history: {replaceState() {}},
  addEventListener() {},
  URLSearchParams,
  Blob,
  Node: Element,
  URL: {
    createObjectURL: blob => { lastBlob = blob; return "blob:ledger-" + downloads.length; },
    revokeObjectURL: url => revoked.push(url),
  },
  setTimeout: fn => { fn(); return 1; },
  clearTimeout() {},
  setInterval: () => 1,
  console,
  fetch: async (url, opts) => {
    fetchCalls.push({url, opts});
    return new Promise(() => {});
  },
};
sandbox.window = sandbox;

for (const name of ["ui.js", "case.js", "console.js"]) {
  vm.runInNewContext(fs.readFileSync(path.join(webDir, name), "utf8"), sandbox, {filename: name, timeout: 3000});
}
vm.runInNewContext(
  "this.__exportApi = {readIncomeSummary, showIncome, downloadIncomeSummary, getState: () => ({incomeSummary, incomeStale})};",
  sandbox,
);

(async () => {
  // The console starts a read that waits for linkKnown. Count that initial GET separately,
  // then keep the network silent through the asynchronous Blob read as well.
  await new Promise(resolve => setImmediate(resolve));
  if (fetchCalls.length !== 1 || fetchCalls[0].url !== "/api/state" || (fetchCalls[0].opts.method || "GET") !== "GET")
    throw new Error("expected only the console's initial status read");
  const api = sandbox.__exportApi;
  const parsed = api.readIncomeSummary(input.income);
  api.showIncome({quotes: {open: true}, staged: null, metered: null}, input.owner);
  const state = api.getState();
  const callsBefore = fetchCalls.length;
  api.downloadIncomeSummary();
  const rawText = lastBlob ? await lastBlob.text() : null;
  process.stdout.write(JSON.stringify({
    parsed,
    stale: state.incomeStale,
    download_count: downloads.length,
    revoked_count: revoked.length,
    filename: downloads[0] ? downloads[0].download : null,
    rel: downloads[0] ? downloads[0].rel : null,
    fetch_calls: fetchCalls.length - callsBefore,
    raw_text: rawText,
    downloaded: rawText ? JSON.parse(rawText) : null,
  }));
})().catch(err => {
  process.stderr.write(String(err) + "\n");
  process.exitCode = 1;
});
"""

_EXPECTED_SCHEMA_KEYS = {
    "root": {"format", "format_version", "asset", "snapshot", "earned", "waiting", "working", "accounting_notes"},
    "asset": {"name", "simulated", "decimals", "amount_unit", "amount_encoding"},
    "snapshot": {"as_of_unix", "as_of_iso", "block"},
    "earned": {
        "net_micro", "last_day_micro", "fee_micro", "kept_owed_micro",
        "settled_orders", "rejected_orders", "refunded_orders",
    },
    "waiting": {"net_micro", "orders", "claim_from_unix", "claim_from_iso"},
    "working": {"at_most_micro", "orders"},
    "accounting_notes": {"kept_owed_excluded_from_net", "waiting_and_working_excluded_from_earned"},
}


def _floor_fee(gross: int, fee_bps: int) -> int:
    return (gross * fee_bps) // 10_000


def _export_via_console_js(income_view: dict, *, sensitive_values: list[str]) -> dict:
    """Pass real `Income.view()` output into #51's original `console.js` via Node VM."""
    node = shutil.which("node")
    assert node, "node is required to execute console.js in VM"
    web_dir = str(files("peercompute") / "web")

    # Inject non-allowlisted sibling fields carrying real addresses/order IDs and synthetic sentinels
    # to verify the export allowlist drops everything outside summary fields.
    enriched_income = {
        **income_view,
        "seller": sensitive_values[0] if sensitive_values else "0x" + "aa" * 20,
        "prompt": "SECRET_PROMPT_SENTINEL",
        "url": "https://private.invalid/order",
        "token": "SECRET_TOKEN_SENTINEL",
        "earned": {**income_view["earned"], "extra_order": "SECRET_ORDER_SENTINEL"},
        "waiting": {**income_view["waiting"], "buyer": sensitive_values[1] if len(sensitive_values) > 1 else "0x" + "bb" * 20},
        "working": {**income_view["working"], "node": "SECRET_NODE_SENTINEL"},
    }
    owner_payload = {
        "income": enriched_income,
        "orders": [
            {
                "order": v,
                "state": "paid",
                "buyer": sensitive_values[1][:10] if len(sensitive_values) > 1 else "0xbbbbbbbb",
                "amount": "100",
                "fee": "1",
                "net": "99",
                "until": income_view["as_of"] + 60,
                "prompt": "SECRET_PROMPT_SENTINEL",
            }
            for v in sensitive_values
            if v.startswith("0x") and len(v) == 66
        ],
        "listings": [{"name": "chat", "state": "active", "url": "https://private.invalid/listing"}],
        "wallet": sensitive_values[0] if sensitive_values else "0x" + "aa" * 20,
    }
    done = subprocess.run(
        [node, "-e", _NODE_EXPORT_SCRIPT, web_dir],
        input=json.dumps({"income": enriched_income, "owner": owner_payload}),
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, f"node VM failed: {done.stderr}"
    result = json.loads(done.stdout)
    assert result["stale"] is False
    assert result["download_count"] == 1
    assert result["revoked_count"] == 1
    assert result["fetch_calls"] == 0, "download must remain strictly local without fetch"
    assert result["rel"] == "noopener"
    assert result["downloaded"] == result["parsed"]
    assert result["filename"].startswith(f"peercompute-income-summary-b{income_view['block']}-")
    assert result["filename"].endswith(".json")
    return result


class _WalletBuyer:
    """Buyer backed by the repository's real simulated wallet subprocess (`WalletAccount`)."""

    def __init__(self, rpc: str, deployment, home):
        from peercompute.wallet import WalletAccount

        self.rpc = rpc
        self.deployment = deployment
        self.home = home
        home.mkdir(parents=True, exist_ok=True)
        devchain.faucet(rpc, deployment, load_or_create_key(home).address, START)
        self.deployment_file = home / "wallet-deployment.json"
        deployment.save(self.deployment_file)
        self.held = WalletAccount.open(home, rpc, self.deployment_file)
        self.address = self.held.address
        self.base = Chain(rpc, deployment, self.held)
        self.market = self.base.market()
        self.direct = self.base.direct()

    def close(self) -> None:
        with suppress(OSError, ValueError):
            self.held.close()

    def _make_offer(self, contract: Chain, seller_key, amount: int) -> Offer:
        now = contract.block_time()
        quote = Quote(
            buyer=self.address,
            seller=seller_key.address,
            token=self.deployment.token,
            amount=amount,
            termsHash=TERMS.hash(),
            expiresAt=now + 120,
            deliveryWindow=60,
            reviewWindow=60,
            nonce="0x" + secrets.token_hex(32),
        )
        sig = sign(quote, contract.deployment.escrow, seller_key)
        return Offer(
            protocol=PROTOCOL,
            chain_id=CHAIN_ID,
            escrow=contract.deployment.escrow,
            terms=TERMS,
            quote=quote,
            signature=sig,
        )

    def _approve_pending(self, expected_kind: str, expected_order: str) -> None:
        deadline = time.monotonic() + WALLET_TIMEOUT
        while time.monotonic() < deadline:
            pending = self.held.view()["pending"]
            if pending is not None:
                assert pending["kind"] == expected_kind, f"unexpected plan kind: {pending['kind']}"
                assert pending["order"] == expected_order, f"unexpected plan order: {pending['order']}"
                self.held.decide(pending["id"], pending["mark"], True)
                return
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for simulated wallet {expected_kind} plan")

    def pay_order(self, contract: Chain, seller_key, amount: int) -> tuple[str, Offer]:
        offer = self._make_offer(contract, seller_key, amount)
        order_id = digest(offer.quote, contract.deployment.escrow)
        self.held._ask("pay", offer=offer.model_dump(), patience=None)
        self._approve_pending("pay", order_id)
        contract.approve(amount)
        contract.fund(offer.quote, offer.signature)
        return order_id, offer

    def deliver_order(self, contract: Chain, seller_key, order_id: str) -> None:
        base = Chain(self.rpc, self.deployment, seller_key)
        seller_chain = base.market() if contract.fee_bps else base.direct()
        seller_chain.deliver(order_id, DELIVERY_HASH)

    def close_order(self, contract: Chain, action: str, order_id: str) -> None:
        errors = []
        done = threading.Event()

        def run():
            try:
                contract.close(action, order_id)
            except BaseException as err:  # pragma: no cover - surfaced below
                errors.append(err)
            finally:
                done.set()

        worker = threading.Thread(target=run, name=f"wallet-close-{action}")
        worker.start()
        try:
            deadline = time.monotonic() + WALLET_TIMEOUT
            approved = False
            while not done.is_set() and time.monotonic() < deadline:
                pending = self.held.view()["pending"]
                if pending is not None and not approved:
                    assert pending["order"] == order_id
                    self.held.decide(pending["id"], pending["mark"], True)
                    approved = True
                done.wait(0.05)
            worker.join(WALLET_TIMEOUT)
            assert not worker.is_alive(), f"wallet close({action}) hung"
        finally:
            if worker.is_alive():
                worker.join(5)
        assert not errors, f"wallet close({action}) failed: {errors!r}"


def _block_as_of(chain: Chain, block_num: int) -> int:
    return int(chain.w3.eth.get_block(block_num)["timestamp"])


def _capture_snapshot(chain: Chain, index: Income) -> tuple[dict, int, int]:
    """Bracket `Income.view()` with chain block heights before and after the read."""
    low = chain.w3.eth.block_number
    view = index.view()
    high = chain.w3.eth.block_number
    block = view["block"]
    assert isinstance(block, int) and not isinstance(block, bool)
    assert low <= block <= high, f"snapshot block {block} outside bracket [{low}, {high}]"
    return view, low, high


def _reconcile_chain_events(chain: Chain, seller_addr: str, *, at_block: int) -> dict:
    """Independently compute seller income figures directly from Anvil event logs at `at_block`."""
    contracts = [chain.market(), chain.direct()]
    head = at_block
    now = _block_as_of(chain, head)

    orders: dict[tuple[str, bytes], dict] = {}
    kept_by_contract: dict[str, int] = {}
    arrived: list[tuple[int, int]] = []
    fee_events: list[tuple[str, bytes, int, int]] = []  # (escrow, orderId, fee_bps, fee)

    for c in contracts:
        addr = c.deployment.escrow
        events = c.escrow.events
        funded = list(events.Funded.get_logs(argument_filters={"seller": seller_addr}, from_block=0, to_block=head))
        own = {bytes(log["args"]["orderId"]) for log in funded}
        if not own:
            continue
        raw_logs = list(funded)
        names = ["Delivered", "Closed", "Owed"]
        if c.fee_bps:
            names.append("FeePaid")
        for name in names:
            raw_logs.extend(log for log in events[name].get_logs(from_block=0, to_block=head) if bytes(log["args"]["orderId"]) in own)
        raw_logs.extend(events.Withdrawn.get_logs(argument_filters={"account": seller_addr}, from_block=0, to_block=head))
        raw_logs.sort(key=lambda log: (log["blockNumber"], log["logIndex"]))

        for log in raw_logs:
            kind = log["event"]
            args = log["args"]
            if kind == "Owed":
                if args["account"] == seller_addr:
                    kept_by_contract[addr] = kept_by_contract.get(addr, 0) + int(args["amount"])
                    arrived.append((int(log["blockNumber"]), -int(args["amount"])))
                continue
            if kind == "Withdrawn":
                arrived.append((int(log["blockNumber"]), kept_by_contract.pop(addr, 0)))
                continue
            key = (addr, bytes(args["orderId"]))
            entry = orders.setdefault(key, {"fee_bps": c.fee_bps})
            entry[kind] = log
            if kind == "Closed":
                arrived.append((int(log["blockNumber"]), int(args["toSeller"])))
            if kind == "FeePaid":
                fee_events.append((addr, bytes(args["orderId"]), c.fee_bps, int(args["fee"])))

    settled = rejected = refunded = 0
    total_fee = 0
    waiting_orders = waiting_net = 0
    claim_from = None
    working_orders = working_max = 0

    for (addr, oid), o in orders.items():
        bps = o["fee_bps"]
        if "Closed" in o:
            state = int(o["Closed"]["args"]["state"])
            if state == SETTLED:
                settled += 1
                gross = int(o["Funded"]["args"]["amount"])
                expected_fee = _floor_fee(gross, bps)
            elif state == REJECTED:
                rejected += 1
                gross = int(o["Funded"]["args"]["amount"]) // 2
                expected_fee = _floor_fee(gross, bps)
            elif state == REFUNDED:
                refunded += 1
                gross = 0
                expected_fee = 0
            else:
                raise AssertionError(f"unexpected close state {state}")
            assert int(o["Closed"]["args"]["toSeller"]) == gross - expected_fee
            actual_fee = int(o["FeePaid"]["args"]["fee"]) if "FeePaid" in o else 0
            assert actual_fee == expected_fee, (
                f"order fee mismatch: bps={bps} gross={gross} actual={actual_fee} expected={expected_fee}"
            )
            if state != REFUNDED:
                total_fee += actual_fee
        elif "Delivered" in o:
            waiting_orders += 1
            gross = int(o["Funded"]["args"]["amount"])
            waiting_net += gross - _floor_fee(gross, bps)
            review_by = int(o["Delivered"]["args"]["reviewBy"])
            claim_from = review_by if claim_from is None else min(claim_from, review_by)
        else:
            working_orders += 1
            gross = int(o["Funded"]["args"]["amount"])
            working_max += gross - _floor_fee(gross, bps)

    cutoff = now - DAY
    last_day = 0
    for block_num, amount in arrived:
        if chain.w3.eth.get_block(block_num)["timestamp"] >= cutoff:
            last_day += amount

    return {
        "block": head,
        "as_of": now,
        "earned": {
            "net": str(sum(amount for _, amount in arrived)),
            "last_day": str(last_day),
            "fee": str(total_fee),
            "kept": str(sum(kept_by_contract.values())),
            "orders": settled,
            "rejected": rejected,
            "refunded": refunded,
        },
        "waiting": {"orders": waiting_orders, "net": str(waiting_net), "claim_from": claim_from},
        "working": {"orders": working_orders, "at_most": str(working_max)},
        "fee_events": fee_events,
    }


def _assert_export_matches_and_private(
    exported: dict,
    income_view: dict,
    expected: dict,
    forbidden: list[str],
    *,
    block_range: tuple[int, int],
) -> None:
    doc = exported["downloaded"]
    raw_text = exported["raw_text"]
    filename = exported["filename"]
    low, high = block_range
    assert low <= income_view["block"] <= high, (
        f"snapshot block {income_view['block']} outside bracket [{low}, {high}]"
    )

    # Exact recursive allowlist check — no unexpected keys anywhere.
    assert set(doc.keys()) == _EXPECTED_SCHEMA_KEYS["root"]
    for section in ("asset", "snapshot", "earned", "waiting", "working", "accounting_notes"):
        assert set(doc[section].keys()) == _EXPECTED_SCHEMA_KEYS[section], f"unexpected keys in {section}"

    # Format metadata and strict string integer encoding.
    assert doc["format"] == "peercompute.seller_income_summary"
    assert doc["format_version"] == 1
    assert doc["asset"] == {
        "name": "模拟 USDC",
        "simulated": True,
        "decimals": 6,
        "amount_unit": "micro_unit",
        "amount_encoding": "base10_integer_string",
    }
    assert doc["accounting_notes"] == {
        "kept_owed_excluded_from_net": True,
        "waiting_and_working_excluded_from_earned": True,
    }

    for section, field in (
        ("earned", "net_micro"), ("earned", "last_day_micro"), ("earned", "fee_micro"), ("earned", "kept_owed_micro"),
        ("waiting", "net_micro"), ("working", "at_most_micro"),
    ):
        val = doc[section][field]
        assert isinstance(val, str) and MICRO_RE.match(val), f"{section}.{field} not canonical int string: {val!r}"

    # Three-way match: independent chain events == Income.view() == console.js exported JSON.
    for key in ("net", "last_day", "fee", "kept", "orders", "rejected", "refunded"):
        assert income_view["earned"][key] == expected["earned"][key], f"Income earned.{key} mismatch"
    assert income_view["waiting"] == expected["waiting"], "Income waiting mismatch"
    assert income_view["working"] == expected["working"], "Income working mismatch"

    expected_iso = datetime.fromtimestamp(expected["as_of"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert doc["snapshot"]["block"] == income_view["block"] == expected["block"]
    assert doc["snapshot"]["as_of_unix"] == income_view["as_of"] == expected["as_of"]
    assert doc["snapshot"]["as_of_iso"] == expected_iso
    assert doc["earned"] == {
        "net_micro": expected["earned"]["net"],
        "last_day_micro": expected["earned"]["last_day"],
        "fee_micro": expected["earned"]["fee"],
        "kept_owed_micro": expected["earned"]["kept"],
        "settled_orders": expected["earned"]["orders"],
        "rejected_orders": expected["earned"]["rejected"],
        "refunded_orders": expected["earned"]["refunded"],
    }
    assert doc["waiting"]["net_micro"] == expected["waiting"]["net"]
    assert doc["waiting"]["orders"] == expected["waiting"]["orders"]
    assert doc["waiting"]["claim_from_unix"] == expected["waiting"]["claim_from"]
    assert doc["working"]["at_most_micro"] == expected["working"]["at_most"]
    assert doc["working"]["orders"] == expected["working"]["orders"]

    # Zero leakage of real addresses, order IDs, or injected sentinels (case-insensitive for hex addresses).
    lower_text = raw_text.lower()
    lower_name = filename.lower()
    for secret in forbidden:
        assert secret.lower() not in lower_text, f"exported JSON leaked forbidden identifier: {secret}"
        assert secret.lower() not in lower_name, f"exported filename leaked forbidden identifier: {secret}"


def _forbidden_list(deployment, addresses: list[str], order_ids: list[str]) -> list[str]:
    return [
        *addresses,
        deployment.token,
        deployment.market,
        deployment.escrow,
        deployment.maintenance,
        *order_ids,
        "SECRET_PROMPT_SENTINEL",
        "SECRET_TOKEN_SENTINEL",
        "SECRET_ORDER_SENTINEL",
        "SECRET_NODE_SENTINEL",
        "private.invalid",
    ]


def _advance(chain: Chain, seconds: int) -> None:
    chain.w3.provider.make_request("evm_increaseTime", [seconds])
    chain.w3.provider.make_request("evm_mine", [])


def test_market_micro_rounding_and_direct_zero_fee_reconcile_across_export(rpc, tmp_path):
    """Per-order floor 1% market fees and 0% direct fees reconcile from Anvil events to console.js export."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    other_seller = load_or_create_key(tmp_path / "other_seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    devchain.faucet(rpc, deployment, other_seller.address, 0)

    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    order_ids: list[str] = []
    try:
        # Market confirmed orders spanning floor-fee boundaries:
        # 50 -> fee 0, net 50; 99 -> fee 0, net 99; 199 -> fee 1, net 198.
        for amount in (50, 99, 199):
            oid, _ = buyer.pay_order(buyer.market, seller, amount)
            order_ids.append(oid)
            buyer.deliver_order(buyer.market, seller, oid)
            buyer.close_order(buyer.market, "confirm", oid)

        # Market rejected order: 201 -> half=100, fee=1, net=99, buyer back=101.
        oid_rej_mkt, _ = buyer.pay_order(buyer.market, seller, 201)
        order_ids.append(oid_rej_mkt)
        buyer.deliver_order(buyer.market, seller, oid_rej_mkt)
        buyer.close_order(buyer.market, "reject", oid_rej_mkt)

        # Direct (0% fee) confirmed 123_456 and rejected 1_001 (half=500, fee=0, net=500).
        oid_dir_ok, _ = buyer.pay_order(buyer.direct, seller, 123_456)
        order_ids.append(oid_dir_ok)
        buyer.deliver_order(buyer.direct, seller, oid_dir_ok)
        buyer.close_order(buyer.direct, "confirm", oid_dir_ok)

        oid_dir_rej, _ = buyer.pay_order(buyer.direct, seller, 1_001)
        order_ids.append(oid_dir_rej)
        buyer.deliver_order(buyer.direct, seller, oid_dir_rej)
        buyer.close_order(buyer.direct, "reject", oid_dir_rej)

        # Waiting (delivered market order: 1_099 -> fee=10, net=1_089) and Working (funded direct: 777).
        oid_wait, _ = buyer.pay_order(buyer.market, seller, 1_099)
        order_ids.append(oid_wait)
        buyer.deliver_order(buyer.market, seller, oid_wait)

        oid_work, _ = buyer.pay_order(buyer.direct, seller, 777)
        order_ids.append(oid_work)

        # Unrelated seller confirmed market order: must stay isolated from seller's totals.
        oid_other, _ = buyer.pay_order(buyer.market, other_seller, 50_000)
        order_ids.append(oid_other)
        buyer.deliver_order(buyer.market, other_seller, oid_other)
        buyer.close_order(buyer.market, "confirm", oid_other)

        # Per-order floor sum (0+0+1+1 = 2) strictly differs from combined floor ((50+99+199+100)//100 = 4).
        per_order_fees = sum(_floor_fee(g, 100) for g in (50, 99, 199, 100))
        combined_fee = _floor_fee(50 + 99 + 199 + 100, 100)
        assert per_order_fees == 2 and combined_fee == 4 and per_order_fees != combined_fee

        seller_chain = Chain(rpc, deployment, seller).market()
        income_view, low, high = _capture_snapshot(seller_chain, Income(seller_chain, seller.address))
        expected = _reconcile_chain_events(seller_chain, seller.address, at_block=income_view["block"])
        forbidden = _forbidden_list(deployment, [seller.address, other_seller.address, buyer.address], order_ids)
        exported = _export_via_console_js(income_view, sensitive_values=[seller.address, buyer.address, *order_ids])

        _assert_export_matches_and_private(exported, income_view, expected, forbidden, block_range=(low, high))
        assert expected["earned"] == {
            "net": "124402",
            "last_day": "124402",
            "fee": "2",
            "kept": "0",
            "orders": 4,
            "rejected": 2,
            "refunded": 0,
        }
        assert expected["waiting"]["orders"] == 1 and expected["waiting"]["net"] == "1089"
        assert expected["waiting"]["claim_from"] == buyer.market.order(oid_wait).review_by
        assert expected["working"] == {"orders": 1, "at_most": "777"}
        assert seller_chain.balance(seller.address) == 124_402
        assert seller_chain.balance(deployment.maintenance) == 2 + 500
        assert sum(fee for _, _, _, fee in expected["fee_events"]) == 2
    finally:
        buyer.close()


def test_owed_pending_claim_and_withdraw_no_double_count_across_export(rpc, tmp_path):
    """Failed payout (`Owed`) is excluded from net until `Withdrawn`, and claiming never double-counts."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)

    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    order_ids: list[str] = []
    try:
        # Order 1: settled normally -> net=9_900, fee=100.
        oid_ok, _ = buyer.pay_order(buyer.market, seller, 10_000)
        order_ids.append(oid_ok)
        buyer.deliver_order(buyer.market, seller, oid_ok)
        buyer.close_order(buyer.market, "confirm", oid_ok)

        # Order 2: delivered, then token paused before buyer rejects -> seller Owed 9_900, fee=100.
        oid_owed, _ = buyer.pay_order(buyer.market, seller, 20_000)
        order_ids.append(oid_owed)
        buyer.deliver_order(buyer.market, seller, oid_owed)
        issuer(buyer.market, "pause")
        buyer.close_order(buyer.market, "reject", oid_owed)

        seller_market = Chain(rpc, deployment, seller).market()
        index = Income(seller_market, seller.address)
        forbidden = _forbidden_list(deployment, [seller.address, buyer.address], order_ids)

        before_view, before_low, before_high = _capture_snapshot(seller_market, index)
        before_expected = _reconcile_chain_events(seller_market, seller.address, at_block=before_view["block"])
        before_export = _export_via_console_js(before_view, sensitive_values=[seller.address, buyer.address, *order_ids])
        _assert_export_matches_and_private(
            before_export, before_view, before_expected, forbidden, block_range=(before_low, before_high),
        )
        assert before_expected["earned"] == {
            "net": "9900",
            "last_day": "9900",
            "fee": "200",
            "kept": "9900",
            "orders": 1,
            "rejected": 1,
            "refunded": 0,
        }
        assert seller_market.balance(seller.address) == 9_900
        assert seller_market.owed(seller.address) == 9_900

        # Unpause, move past 24h, withdraw owed balance in a new block.
        issuer(buyer.market, "unpause")
        _advance(seller_market, DAY + 60)
        settlement.collect(seller_market, seller.address)

        # Incremental index, repeated read, and fresh index must all agree without double-counting.
        for reader in (index, index, Income(seller_market, seller.address)):
            view, low, high = _capture_snapshot(seller_market, reader)
            after_expected = _reconcile_chain_events(seller_market, seller.address, at_block=view["block"])
            exported = _export_via_console_js(view, sensitive_values=[seller.address, buyer.address, *order_ids])
            _assert_export_matches_and_private(exported, view, after_expected, forbidden, block_range=(low, high))
            assert after_expected["earned"] == {
                "net": "19800",
                "last_day": "9900",
                "fee": "200",
                "kept": "0",
                "orders": 1,
                "rejected": 1,
                "refunded": 0,
            }
        assert seller_market.balance(seller.address) == 19_800
        assert seller_market.owed(seller.address) == 0
    finally:
        buyer.close()


def test_refunds_and_dual_role_buyer_refund_excluded_from_exported_income(rpc, tmp_path):
    """Seller-side refunds and buyer-side refunds on the same address never inflate exported seller income."""
    deployment = devchain.deploy(rpc)
    dual = load_or_create_key(tmp_path / "dual_role")
    peer = load_or_create_key(tmp_path / "peer")
    devchain.faucet(rpc, deployment, dual.address, 0)
    devchain.faucet(rpc, deployment, peer.address, 0)

    buyer_peer = _WalletBuyer(rpc, deployment, tmp_path / "wallet_peer")
    buyer_dual = _WalletBuyer(rpc, deployment, tmp_path / "dual_role")
    order_ids: list[str] = []
    try:
        # Part A: dual sells to peer (5_000), never delivers, peer refunds after delivery window.
        oid_ref, _ = buyer_peer.pay_order(buyer_peer.market, dual, 5_000)
        order_ids.append(oid_ref)
        _advance(buyer_peer.market, 65)
        buyer_peer.close_order(buyer_peer.market, "refund", oid_ref)

        # Part B: dual buys from peer (20_000), token pauses, dual rejects -> dual is Owed 10_000 (buyer refund).
        oid_buy_ref, _ = buyer_dual.pay_order(buyer_dual.market, peer, 20_000)
        order_ids.append(oid_buy_ref)
        buyer_dual.deliver_order(buyer_dual.market, peer, oid_buy_ref)
        issuer(buyer_dual.market, "pause")
        buyer_dual.close_order(buyer_dual.market, "reject", oid_buy_ref)

        # Unpause; dual sells to peer (2_000), token pauses, peer confirms -> dual is Owed 1_980 (seller income, fee=20).
        issuer(buyer_dual.market, "unpause")
        oid_sell_ok, _ = buyer_peer.pay_order(buyer_peer.market, dual, 2_000)
        order_ids.append(oid_sell_ok)
        buyer_peer.deliver_order(buyer_peer.market, dual, oid_sell_ok)
        issuer(buyer_peer.market, "pause")
        buyer_peer.close_order(buyer_peer.market, "confirm", oid_sell_ok)

        dual_market = Chain(rpc, deployment, dual).market()
        index = Income(dual_market, dual.address)
        forbidden = _forbidden_list(deployment, [dual.address, peer.address, buyer_peer.address], order_ids)

        # Before withdraw: combined contract owed is 11_980, yet seller kept is strictly 1_980.
        assert dual_market.owed(dual.address) == 10_000 + 1_980
        before_view, before_low, before_high = _capture_snapshot(dual_market, index)
        before_expected = _reconcile_chain_events(dual_market, dual.address, at_block=before_view["block"])
        before_export = _export_via_console_js(before_view, sensitive_values=[dual.address, peer.address, *order_ids])
        _assert_export_matches_and_private(
            before_export, before_view, before_expected, forbidden, block_range=(before_low, before_high),
        )
        assert before_expected["earned"] == {
            "net": "0",
            "last_day": "0",
            "fee": "20",
            "kept": "1980",
            "orders": 1,
            "rejected": 0,
            "refunded": 1,
        }

        # Unpause and withdraw all owed (single Withdrawn event for 11_980):
        # exported seller net must be 1_980 ONLY, excluding the 10_000 buyer refund.
        issuer(dual_market, "unpause")
        settlement.collect(dual_market, dual.address)

        for reader in (index, Income(dual_market, dual.address)):
            view, low, high = _capture_snapshot(dual_market, reader)
            after_expected = _reconcile_chain_events(dual_market, dual.address, at_block=view["block"])
            exported = _export_via_console_js(view, sensitive_values=[dual.address, peer.address, *order_ids])
            _assert_export_matches_and_private(exported, view, after_expected, forbidden, block_range=(low, high))
            assert after_expected["earned"] == {
                "net": "1980",
                "last_day": "1980",
                "fee": "20",
                "kept": "0",
                "orders": 1,
                "rejected": 0,
                "refunded": 1,
            }
        assert dual_market.owed(dual.address) == 0
    finally:
        buyer_peer.close()
        buyer_dual.close()


def test_snapshot_reconciliation_handles_empty_blocks_and_rejects_wrong_block(rpc, tmp_path):
    """Bracketed reconciliation tracks advancing empty blocks and strictly rejects wrong block/timestamp."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    buyer = _WalletBuyer(rpc, deployment, tmp_path / "buyer")
    try:
        oid, _ = buyer.pay_order(buyer.market, seller, 10_000)
        buyer.deliver_order(buyer.market, seller, oid)
        buyer.close_order(buyer.market, "confirm", oid)

        seller_market = Chain(rpc, deployment, seller).market()
        index = Income(seller_market, seller.address)
        forbidden = _forbidden_list(deployment, [seller.address, buyer.address], [oid])
        sensitive = [seller.address, buyer.address, oid]

        # Capture three snapshots separated by explicit empty blocks.
        seen_blocks = []
        exports = []
        expecteds = []
        for idx, reader in enumerate((index, index, Income(seller_market, seller.address))):
            if idx:
                seller_market.w3.provider.make_request("evm_mine", [])
            view, low, high = _capture_snapshot(seller_market, reader)
            expected = _reconcile_chain_events(seller_market, seller.address, at_block=view["block"])
            exported = _export_via_console_js(view, sensitive_values=sensitive)
            _assert_export_matches_and_private(exported, view, expected, forbidden, block_range=(low, high))
            assert expected["earned"] == {
                "net": "9900",
                "last_day": "9900",
                "fee": "100",
                "kept": "0",
                "orders": 1,
                "rejected": 0,
                "refunded": 0,
            }
            seen_blocks.append((view, low, high))
            exports.append(exported)
            expecteds.append(expected)

        assert seen_blocks[0][0]["block"] < seen_blocks[1][0]["block"] < seen_blocks[2][0]["block"]

        # Negative controls: stale block, out-of-bracket range, and wrong timestamp must all fail.
        view2, low2, high2 = seen_blocks[1]
        with pytest.raises(AssertionError):
            _assert_export_matches_and_private(
                exports[1], view2, expecteds[0], forbidden, block_range=(low2, high2),
            )
        with pytest.raises(AssertionError):
            _assert_export_matches_and_private(
                exports[1], view2, expecteds[1], forbidden, block_range=(view2["block"] + 1, view2["block"] + 2),
            )
        with pytest.raises(AssertionError):
            _assert_export_matches_and_private(
                exports[1], view2, expecteds[1], forbidden, block_range=(view2["block"] - 2, view2["block"] - 1),
            )
        bad_time = {**expecteds[1], "as_of": expecteds[1]["as_of"] - 1}
        with pytest.raises(AssertionError):
            _assert_export_matches_and_private(
                exports[1], view2, bad_time, forbidden, block_range=(low2, high2),
            )
    finally:
        buyer.close()
