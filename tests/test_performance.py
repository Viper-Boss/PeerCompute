import json

from conftest import PRICE, URL
from typer.testing import CliRunner

from peercompute import cli
from peercompute.insights import seller_summary
from peercompute.performance import Performance


def test_window_and_saturation():
    t = [0.0]
    p = Performance(clock=lambda: t[0], capacity=2)
    assert p.summary()["requests_per_s"] is None
    t[0] = 10
    p.completed(2, 20)
    t[0] = 20
    p.completed(1, 40)
    a = p.summary()
    assert a["completed_output_tokens_per_s"] == 3 and a["backend_seconds_p95"] == 2
    assert a["request_output_tokens_per_s_p50"] == 10
    p.completed(2, 20)
    assert p.summary()["truncated"] and p.summary()["requests_per_s"] is None
    t[0] = 70
    assert p.summary()["completed_output_tokens_per_s"] == 1
    t[0] = 80
    assert not p.summary()["sample_count"] and p.summary()["ttft_ms"] is None


def test_reports_and_replay(world, monkeypatch):
    w = world
    assert "load" not in w.provider.info()
    w.provider.config.server.publish_load = True
    assert w.provider._slots.acquire()
    try:
        load = w.buyer.info(URL)["load"]
        assert load["admission"] == "busy" and load["queued"] == 0 and load["estimated_wait_s"] is None
    finally:
        w.provider._slots.release()
    monkeypatch.setattr(cli, "_buyer", lambda *args: w.buyer)
    cmd = [
        "buyer",
        "buy",
        URL,
        "--max-spend",
        str(PRICE),
        "--prompt",
        "PrivateSampleText",
        "--max-tokens",
        "20",
        "--yes",
    ]
    run = CliRunner().invoke(cli.app, cmd)
    assert run.exit_code == 0, run.output
    assert '"ttft_ms": null' in run.output and '"effective_reported_output_tokens_per_s"' in run.output
    (order_id,) = w.buyer.list_ids()
    assert w.buyer.collect(w.buyer.load(order_id)).ok
    report = w.provider.status()["performance"]
    assert report["sample_count"] == 1 and report["completed_output_tokens_per_s"] > 0
    assert "performance" not in w.buyer.info(URL)
    for x in (order_id, "PrivateSampleText", w.buyer_address):
        assert x not in json.dumps(report)
    w.provider.pause()
    assert w.provider.info()["load"]["admission"] == "closed"


def test_cli_history(world, tmp_path):
    w = world
    assert seller_summary(w.chain, w.seller)["score"] is None
    p = w.buy("unique history marker")
    assert w.buyer.collect(p).ok
    w.buyer.close("reject", p.order_id)
    w.deployment.save(tmp_path / "test.json")
    result = CliRunner().invoke(
        cli.app, ["buyer", "history", w.seller, "--deployment", str(tmp_path / "test.json"), "--rpc", w.rpc]
    )
    assert result.exit_code == 0, result.output
    history = json.loads(result.output)
    assert history["adverse_events"][0]["state"] == "Rejected"
    assert history["low_evidence"] and history["last_week_base_units"] is None
    for text in ("unique history marker", p.order_id, w.buyer_address):
        assert text not in result.output
