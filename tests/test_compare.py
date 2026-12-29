"""Reports should not grant seller claims the status of independently verified evidence."""

import json
import time

import pytest
from test_market import PRICE, entry
from test_market import fair as market_fixture
from typer.testing import CliRunner

from peercompute import cli
from peercompute import comparison as view

fair = market_fixture


def test_demo_needs_no_chain_and_does_not_overwrite(tmp_path):
    runner = CliRunner()
    path = tmp_path / "compare.html"
    cmd = ["market", "compare", "--demo", "--html", str(path)]
    result = runner.invoke(cli.app, cmd)
    assert result.exit_code == 0, result.output
    text = path.read_text(encoding="utf-8")
    assert '"demo":true' in text and "%%REPORT%%" not in text
    assert runner.invoke(cli.app, cmd).exit_code != 0
    assert path.read_text(encoding="utf-8") == text
    assert runner.invoke(cli.app, cmd + ["--probe"]).exit_code != 0
    data = json.loads(runner.invoke(cli.app, ["market", "compare", "--demo", "--max-price", "160000"]).output)
    assert len(data["rows"]) == 3 and all(r["price"] <= 160000 for r in data["rows"])


def test_html_data_is_inert_and_exact():
    report = view.demo()
    first = report["rows"][0]
    first["model"] = "</script><script>untrusted()</script>"
    first["price"] = 2**160 - 1
    content = view.render(report)
    assert "<script>untrusted" not in content and f'"{2**160 - 1}"' in content
    assert "\\u003c/script>" in content
    assert "https://" not in content and "http://" not in content


def test_read_only_market_snapshot(fair):
    f = fair
    a = f.alice.publish()["listing"]
    b = f.bob.publish()["listing"]
    f.alice.config.server.publish_load = True
    before = f.balances()
    original = f.chain.height()
    data = view.compare(f.chain)
    assert f.router.paths == [] and original <= data["block"]
    assert [r["node"] for r in data["rows"]] == [b, a]
    assert all(r["state"] == "unchecked" and r["new"] for r in data["rows"])
    assert view.compare(f.chain, max_price=PRICE - 1)["rows"][0]["node"] == b
    assert view.compare(f.chain, model="unavailable")["rows"] == []
    f.bob.service.pause()
    data = view.compare(f.chain, f.buyer)
    assert [r["state"] for r in data["rows"]] == ["available", "paused"]
    assert data["rows"][0]["load"]["running"] == 0
    assert f.balances() == before and all(v == "info" for v in f.router.paths)
    assert f.alice.service.store.open_count() == 0 and f.bob.service.store.open_count() == 0
    p = f.buy(entry(f, a))
    f.buyer.collect(p)
    f.buyer.close("reject", p.order_id)
    data = view.compare(f.chain, f.buyer)
    assert data["rows"][0]["rejections"] == 1 and data["rows"][0]["weekly"] is None
    assert data["rows"][0]["score"] < 47.5
    output = view.render(data)
    for private in (p.order_id, p.sent.prompt_salt, f.address, p.delivery.output):
        assert private not in output
    assert "http://127.0.0.1" not in output
    f.deployment.save(f.tmp / "deployment.json")
    args = ["market", "compare", "--deployment", str(f.tmp / "deployment.json"), "--rpc", f.rpc]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert all(x["state"] == "unchecked" for x in json.loads(result.output)["rows"])


def test_claims_cannot_grant_identity_or_change_credit(fair, monkeypatch):
    f = fair
    f.alice.publish()
    real = f.buyer.info

    def claimed(*a, **kw):
        return dict(
            real(*a, **kw),
            verified=True,
            identity_mode="verified",
            score=100,
            attested=True,
            risk={"factor": 0.35},
            signals=["reciprocal"],
            quality=True,
            ttft=1,
        )

    monkeypatch.setattr(f.buyer, "info", claimed)
    r = view.compare(f.chain, f.buyer)["rows"][0]
    assert not r["verified"] and r["identity_mode"] is None
    assert r["score"] == 47.5 and r["risk"]["factor"] == 1 and r["signals"] == []
    assert r["new"] and "L" in r["missing"] and "Q" in r["missing"]


@pytest.mark.parametrize(
    "bad",
    [
        {"queued": False},
        {"running": 1},
        {"slots": True},
        {"slots": 2},
        {"running": -1},
        {"observed_at": 83},
        {"observed_at": 105},
    ],
)
def test_load_validation(bad):
    data = {"slots": 1, "queued": 0, "running": 0, "observed_at": 100, "secret": "never ship"}
    assert "secret" not in view.workload({"load": data}, 100, 1)
    assert not view.workload({"load": {**data, **bad}, "can_start": True}, 100, 1)


def test_forecast_preserves_bounds_and_drops_incomplete_windows():
    data = {
        "slots": 1,
        "queued": 0,
        "running": 0,
        "observed_at": 100,
        "sample_state": "estimated",
        "estimated_finish_s": 4,
        "slow_finish_s": 10,
        "deadline_risk": True,
        "completed_output_tokens_per_s": 20,
    }
    clean = view.workload({"load": data}, 100, 1)
    assert (clean["estimated_finish_s"], clean["slow_finish_s"]) == (4, 10)
    data["sample_state"] = "insufficient"
    limited = view.workload({"load": data}, 100, 1)
    assert "slow_finish_s" not in limited and "completed_output_tokens_per_s" not in limited


def test_load_and_price_conflicts(fair, monkeypatch):
    f = fair
    f.alice.publish()
    f.alice.config.server.publish_load = True
    real = f.buyer.info

    def stale(*a, **kw):
        report = real(*a, **kw)
        report["load"]["observed_at"] = int(time.time()) - 100
        return report

    monkeypatch.setattr(f.buyer, "info", stale)
    row = view.compare(f.chain, f.buyer)["rows"][0]
    assert row["state"] == "stale" and row["load"] == {}
    f.alice.publish(price=PRICE - 1)
    row = view.compare(f.chain, f.buyer)["rows"][0]
    assert row["state"] == "differs from listing"


def test_pinned_market_height(fair, monkeypatch):
    f = fair
    f.alice.publish()
    original = view.snapshot

    def publish_after(chain, block, *more):
        result = original(chain, block, *more)
        f.bob.publish()
        return result

    monkeypatch.setattr(view, "snapshot", publish_after)
    assert len(view.compare(f.chain)["rows"]) == 1
    assert len(f.board()[0]) == 2


def test_no_service_held_after_a_failed_order(world):
    w = world
    w.provider.config.server.publish_load = True
    w.backend.generate = lambda *a: (_ for _ in ()).throw(RuntimeError("test"))
    p = w.buy()
    result = w.http.post("/v0/inference", json=p.sent.model_dump())
    assert result.status_code == 502
    assert w.provider.status()["load"]["running"] == 0
    assert w.provider.status()["performance"]["sample_count"] == 0
    assert w.provider.info()["load"]["sample_state"] == "insufficient"
