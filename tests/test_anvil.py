"""A fresh test chain must be the one that bound its port, even with other chains running."""

import sys
from urllib.parse import urlsplit

import pytest
from conftest import running_chain

from peercompute import devchain
from peercompute.chain import ChainError


def stopped(process):
    assert process.poll() is not None
    assert process.stdout.closed
    assert not process.reader.is_alive()


def test_anvil_chooses_its_own_port(rpc, capfd):
    second = devchain.start_anvil()
    try:
        assert second.args[second.args.index("--port") + 1] == "0"
        assert second.rpc_url != rpc
        assert urlsplit(second.rpc_url).hostname == "127.0.0.1"
        assert devchain.connect(second.rpc_url).eth.chain_id == devchain.CHAIN_ID
    finally:
        devchain.stop_anvil(second)
    stopped(second)
    logs = capfd.readouterr()
    # Report only the lengths on failure. The startup banner contains ephemeral test keys.
    assert (len(logs.out), len(logs.err)) == (0, 0)


def test_busy_explicit_port_does_not_probe_or_reuse_another_chain(rpc, monkeypatch):
    other = devchain.connect(rpc)
    monkeypatch.setattr(devchain, "connect", lambda url: pytest.fail("contacted the existing listener"))
    port = urlsplit(rpc).port
    with pytest.raises(ChainError, match=f"exited with code .*port {port}"), running_chain(port):
        pass
    assert other.eth.chain_id == devchain.CHAIN_ID


@pytest.mark.parametrize("port", [0, 65536])
def test_invalid_explicit_port_does_not_select_another_one(port):
    with pytest.raises(ChainError, match="invalid anvil port"), running_chain(port):
        pass


def test_startup_failure_is_not_retried_as_a_port_conflict(monkeypatch):
    made, spawn = [], devchain.Anvil

    def fail(args, **kwargs):
        made.append(spawn([sys.executable, "-c", "raise SystemExit(23)"], **kwargs))
        return made[-1]

    monkeypatch.setattr(devchain, "Anvil", fail)
    with pytest.raises(ChainError, match="exited with code 23"):
        devchain.start_anvil()
    assert len(made) == 1
    stopped(made[0])


@pytest.mark.parametrize("failure", [ChainError("wrong chain"), KeyboardInterrupt()])
def test_interrupted_probe_reaps_the_child(monkeypatch, failure):
    seen, stop = [], devchain.stop_anvil

    def broken(url):
        raise failure

    def record(process):
        stop(process)
        seen.append(process)

    monkeypatch.setattr(devchain, "connect", broken)
    monkeypatch.setattr(devchain, "stop_anvil", record)
    with pytest.raises(type(failure)) as caught:
        devchain.start_anvil()
    assert caught.value is failure
    assert len(seen) == 1
    stopped(seen[0])
