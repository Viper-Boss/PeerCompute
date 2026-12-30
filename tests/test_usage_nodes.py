"""Buyer and seller as programs of their own that count dishonestly, and a defect that this has shown."""

import json
import time
from pathlib import Path

import httpx
import usage_nodes
from metered_world import STEP, Cutting, Writer, make_world
from test_two_nodes import finish, start

from peercompute import devchain

PIECES = [f"{n}🙂你好。" for n in range(8)]  # 40 characters, confirmed in steps of 6


def test_one_lost_reply_is_not_the_last_word(rpc, tmp_path, monkeypatch):
    """The seller has the confirmation, but its reply is lost while the end is written. The buyer repeats it before it reads
    the end, and then confirms that, too."""
    w = make_world(rpc, tmp_path, devchain.deploy(rpc), backend=Writer(*PIECES), metered={**STEP, "confirm_wait": 15}, staged=True)
    signed, honest = [], Cutting.handle_request

    def loses_one(self, request):
        if not request.url.path.endswith("/confirm"):
            return honest(self, request)
        signed.append(json.loads(request.read())["progress"]["outputUnits"])
        if signed[-1] < 34 or sum(n >= 34 for n in signed) > 1:  # from 34 on, all the rest may be written
            return honest(self, request)
        time.sleep(0.5)  # so that the seller asks meanwhile
        honest(self, request).close()
        time.sleep(0.5)
        raise httpx.ReadError("lost")

    monkeypatch.setattr(Cutting, "handle_request", loses_one)
    try:
        buyer = w.buyer()
        stream = buyer.run(w.buy(buyer))
        order = buyer.chain.order(stream.order_id)
        assert any(a == b for a, b in zip(signed, signed[1:], strict=False)), "it was repeated"
        assert (order.output_units, order.confirmed_output, stream.confirmed) == (40, 40, 40), signed
    finally:
        w.close()


def test_usage_run(tmp_path, tmp_path_factory):
    out, script = tmp_path_factory.mktemp("evidence"), Path(usage_nodes.__file__)
    report = finish(start(tmp_path, script, "--timeout", 550, "--out", out, "--judge", "--json"), tmp_path, 600)
    assert report["passed"], json.dumps(report, indent=2)
    by_name = {s["name"]: s for s in report["scenarios"]}
    assert len(by_name) == usage_nodes.UsageRun.scenarios == 12
    # Each lie gains no more than half of one step, but by the earlier rule half of all that is left up to the limit.
    step, worth = usage_nodes.OUTPUT * usage_nodes.STEP // 1000, usage_nodes.price(len(usage_nodes.TEXT))
    gains = {name: s["price_of_what_arrived"] + s["balance_changes"][s["buyer"]] for name, s in by_name.items() if s["state"] != "Refunded"}
    assert all(abs(gain) <= step // 2 for name, gain in gains.items() if name not in (
        "earlier rule, seller reports the limit", "buyer confirms another text")), gains
    assert gains["earlier rule, seller reports the limit"] == -(usage_nodes.price(usage_nodes.MOST) - worth) // 2
    folders = sorted(out.iterdir())
    assert len(folders) == 12 and all([p.name for p in f.iterdir()] == ["order.json"] for f in folders), "the private files are gone"
    shown = [json.loads((f / "order.json").read_text(encoding="utf-8")) for f in folders]
    assert not any("output_salt" in s["receipt"] or "prompt_salt" in json.dumps(s) for s in shown)
    assert [bool(s["case"]) for s in shown] == [s["scenario"] == "buyer counts fewer" for s in shown]
    kinds = [f.get("kind") for side in shown[5]["case"].values() for f in side["files"]]
    assert "appeal" in kinds and "rejection-withdrawal" in kinds
    recount, ledger = report["judges"]
    assert (recount["name"], ledger["name"]) == ("recount.py", "usage_ledger.py")
    losses = [o["losses"][side] for o in ledger["report"]["orders"] for side in ("buyer", "seller")]
    assert len(losses) == 24 and all(0 <= one["lost"] <= one["most in this order"] for one in losses)
    judged = report["judges"][0]["report"]["orders"].values()
    assert [j["verdict"] for j in judged] == [
        "both counted right" if s["lie"] is None or s["lie"]["what"].startswith("read all") else f"{s['lie']['by']} wrong" for s in shown]
