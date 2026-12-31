"""In place of the demo and of the browser, for test_browser_acceptance.py: a real small test chain, real orders, and no page.

  python acceptance_stand_ins.py demo <options> --json <file>
  python acceptance_stand_ins.py browser <script> <file> --width <n> --report <file>

What goes wrong is said by STAND_IN in the environment. Everything is invented and worthless."""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SLEEPS = "import time; time.sleep(300)"


def waits_forever() -> None:
    """A program that nobody waits for, in a group of its own, as Playwright starts its browser."""
    subprocess.Popen([sys.executable, "-c", SLEEPS], start_new_session=os.name != "nt", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def demo(how: str, words: list[str]) -> int:
    from demo import free_port

    from peercompute import devchain
    from peercompute.local import load_or_create_key
    from peercompute.procs import interrupt_on_termination

    interrupt_on_termination()
    if how == "no demo":
        print("it does not start, key=" + "ab" * 20 + " in " + str(Path.cwd() / "folder" / "file.py"))
        return 1
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as name, socket.create_server(("127.0.0.1", 0)) as page:
        home = Path(name) / "buyer/.peercompute/buyer"
        chain = devchain.start_anvil(port := free_port())
        try:
            rpc = f"http://127.0.0.1:{port}"
            buyer, deployment = load_or_create_key(home).address, devchain.deploy(rpc)
            deployment.save(home.parent.parent / "deployment.json")
            devchain.faucet(rpc, deployment, buyer, 5_000_000)
            if how == "demo dies":
                waits_forever()
            if how == "stubborn":
                signal.signal(signal.SIGINT, signal.SIG_IGN)
            told = {"hall": f"http://127.0.0.1:{page.getsockname()[1]}/#key=secret-of-the-page", "home": str(home), "chain": rpc, "line": None}
            Path(words[words.index("--json") + 1]).write_text(json.dumps(told), encoding="utf-8")
            for _ in range(600):
                time.sleep(0.5)  # as the demo does it: on Windows only Ctrl+C ends a long sleep, and not Ctrl+Break, which `stop` sends
        except KeyboardInterrupt:
            return 0
        finally:
            if how != "demo dies":
                devchain.stop_anvil(chain)
    return 0


def browser(how: str, words: list[str]) -> int:
    import bill_world

    from peercompute.chain import Deployment

    urls = json.loads(Path(words[1]).read_text(encoding="utf-8"))
    print("up", flush=True)
    if how == "never ends":
        waits_forever()
        time.sleep(300)
    if how == "crashes":
        raise ValueError(f"{urls['hall']} {urls['home']}")
    if how == "demo dies":
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit() and b"acceptance_stand_ins.py\0demo\0" in (entry / "cmdline").read_bytes() and urls["home"].startswith(tmp_of(entry)):
                os.kill(int(entry.name), signal.SIGKILL)
        time.sleep(300)
    if how == "elsewhere":
        near = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        near.connect(("192.0.2.1", 9))  # an address for examples. Nothing is sent by this
        time.sleep(1.5)
    home = Path(urls["home"])
    world = bill_world.World(urls["chain"], Deployment.load(home.parent.parent / "deployment.json"), home)
    bill_world.devchain.faucet = lambda *_: None  # no coins from nowhere: the buyer has some already
    notes = world.add([("market", "confirmed", "kept"), ("direct", "rejected", "kept"), ("staged-market", "disputed", "kept"), ("market", "delivered", "kept")])
    if how == "pays once more":
        world.add([("market", "confirmed", "kept")])
    sent = world.chain.w3.eth.get_transaction_count(world.buyer.address)
    orders = [{"id": n.order, "kind": n.kind, "way": n.way, "state": n.state, "locked": str(n.locked), "back": None if n.back is None else str(n.back),
               "seller_net": None if n.seller_net is None else str(n.seller_net), "fee": None if n.fee is None else str(n.fee)} for n in notes]
    if how == "says another amount":
        orders[0]["fee"] = str(int(orders[0]["fee"]) - 1)
    is_early_fail = how in ("early fails", "early fails null", "early fails unknown")
    is_fails = how == "fails" or is_early_fail
    is_outside = how in ("asks outside", "asks outside null", "asks outside unknown")
    failed = f"4. check: {orders[0]['id']} of {world.buyer.address} in {home / 'orders' / 'a.json'}" if is_fails else None
    if is_fails:
        print("last words", home, json.loads(next((home / "orders").glob("0x*.json")).read_text(encoding="utf-8"))["sent"]["prompt"], (home / "test-key").read_text(encoding="utf-8"))
    steps = [{"name": "1. step", "sent": sent, "seconds": 0.1}] if is_early_fail else [{"name": f"{n}. step", "sent": sent, "seconds": 0.1} for n in range(1, 7)]
    report_data = {
        "width": int(words[words.index("--width") + 1]), "passed": not is_fails, "failed": failed,
        "steps": steps, "orders": orders,
        "expected": {"transactions": sent + (how == "says another number"), "payments": len(notes)},
        "requests": {"local": 12, "outside": ["example.invalid"] if is_outside else []}}
    if how == "recovery auto":
        report_data["recovery_path"] = "auto_confirmed"
    elif how in ("recovery omitted", "early fails"):
        pass
    elif how in ("recovery unknown", "early fails unknown", "asks outside unknown"):
        report_data["recovery_path"] = f"SENTINEL_BAD_RECOVERY {world.buyer.address} SENTINEL_PROMPT /fake/secret/path"
    elif how in ("recovery null", "early fails null", "asks outside null"):
        report_data["recovery_path"] = None
    elif how == "recovery non-string":
        report_data["recovery_path"] = 123
    else:
        report_data["recovery_path"] = "manual_lookup"
    Path(words[words.index("--report") + 1]).write_text(json.dumps(report_data), encoding="utf-8")
    return int(is_fails)


def tmp_of(entry: Path) -> str:
    return next((e[7:].decode() for e in (entry / "environ").read_bytes().split(b"\0") if e.startswith(b"TMPDIR=")), "\0")


if __name__ == "__main__":
    raise SystemExit({"demo": demo, "browser": browser}[sys.argv[1]](os.environ.get("STAND_IN", ""), sys.argv[2:]))
