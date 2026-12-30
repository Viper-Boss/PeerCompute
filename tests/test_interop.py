"""The public format, seen from a program that shares no code with this one, and from this one.

`interop/vectors.json` is written by `interop/client.mjs`, which first has to reproduce published examples of the
standards it implements. Nothing in it was computed by the code under test.
"""

import copy
import json
import os
import subprocess
from pathlib import Path

import interop_nodes
import pytest
from eth_account import Account
from eth_utils import keccak
from test_two_nodes import finish, start

from peercompute import compat, devchain, protocol
from peercompute.chain import Chain, load_artifact
from peercompute.local import load_or_create_key
from peercompute.market import Listing, service_id
from peercompute.protocol import Binding, MeteredOffer, Offer, Terms, digest, fee_on, require_signer, salted_digest, sign, units

HERE = Path(__file__).resolve().parents[1] / "interop"
FORMAT, VECTORS = (json.loads((HERE / f"{name}.json").read_text(encoding="utf-8")) for name in ("format", "vectors"))


def client(command: str, options: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["node", str(HERE / "client.mjs"), command], input=json.dumps(options or {}), capture_output=True,
                          encoding="utf-8", timeout=60)


def test_client_reproduces_published_examples_and_its_own_vectors():
    done = client("selftest")
    assert done.returncode == 0, done.stderr
    assert json.loads(client("vectors").stdout) == VECTORS


def test_client_shares_no_code():
    text = (HERE / "client.mjs").read_text(encoding="utf-8")
    imported = [line.split(" from ")[1] for line in text.splitlines() if line.startswith("import ")]
    assert imported == ['"node:crypto";', '"node:fs";', '"node:url";']
    assert "child_process" not in text and "import(" not in text and "require(" not in text


@pytest.mark.parametrize("case", VECTORS["messages"], ids=lambda c: c["name"])
def test_messages(case):
    """Digest and signature of every message, in either market, and none of them fits the other market."""
    message = getattr(protocol, case["name"]).model_validate(case["value"])
    who = VECTORS["accounts"][case["signed_by"]]
    account = Account.from_key(keccak(text=VECTORS["keys_are_derived_from"][case["signed_by"] == "buyer"]))
    assert account.address.lower() == who
    for market, other in (("first", "second"), ("second", "first")):
        escrow = VECTORS["markets"][market]
        assert digest(message, escrow) == case["digests"][market]
        assert sign(message, escrow, account) == case["signatures"][market]  # RFC 6979: the same to the last byte
        require_signer(message, escrow, case["signatures"][market], account.address)
        with pytest.raises(protocol.ProtocolError):
            require_signer(message, escrow, case["signatures"][other], account.address)
    assert case["digests"]["first"] != case["digests"]["second"]


def test_hashes_counts_and_prices():
    terms, binding = Terms.model_validate(VECTORS["terms"]), Binding.model_validate(VECTORS["binding"])
    assert protocol._canonical(terms.model_dump()).decode() == VECTORS["canonical_terms"]
    assert terms.hash() == VECTORS["terms_hash"]
    assert Offer.model_construct(terms=terms, binding=binding).terms_hash() == VECTORS["bound_terms_hash"]
    assert protocol.UNIT == VECTORS["unit"]
    for t in VECTORS["texts"]:
        assert (units(t["text"]), salted_digest(t["salt"], t["text"])) == (t["units"], t["digest"])
    for c in VECTORS["charges"]:
        quote = protocol.MeteredQuote.model_construct(inputPrice=c["inputPrice"], outputPrice=c["outputPrice"], maxInput=100, maxOutput=100)
        whole = protocol.charge(quote, c["input"], c["output"])
        _, half = protocol.split_use(quote, (c["input"], c["output"]), (0, 0))
        assert [str(n) for n in (whole, fee_on(whole, 100), half, fee_on(half, 100))] == [
            c["charge"], c["fee"], c["rejected"], c["fee_if_rejected"]]


def test_contracts_know_the_same_types():
    """The type hash in the contracts is the one that follows from the public format."""
    for name, artifact in (("Quote", "PeerComputeMarket"), ("MeteredQuote", "PeerComputeMetered"),
                           ("StagedQuote", "PeerComputeStaged"), ("Progress", "PeerComputeStaged")):
        text = f"{name}({','.join(f'{t} {n}' for n, t in FORMAT['messages'][name])})"
        assert keccak(text=text).hex() in load_artifact(artifact)["bytecode"]


def test_format_is_the_one_of_this_version():
    for name, fields in FORMAT["messages"].items():
        assert [list(f) for f in protocol._TYPES[getattr(protocol, name)]] == fields
    assert FORMAT["domain"] == {"name": "PeerCompute", "version": "0.1", "chainId": protocol.CHAIN_ID}
    assert (FORMAT["protocol"], FORMAT["priced_units"], FORMAT["market_fee_bps"]) == (
        protocol.PROTOCOL, protocol.PRICED_UNITS, protocol.FEE_BPS)
    assert (tuple(FORMAT["states"]), tuple(FORMAT["finish"])) == (protocol.STATES, protocol.FINISH)
    assert FORMAT["metered_protocol"] == MeteredOffer.model_fields["protocol"].default
    assert FORMAT["staged_protocol"] == protocol.StagedOffer.model_fields["protocol"].default
    for name, versions in FORMAT["capabilities"].items():
        assert set(versions) <= set(compat.KNOWN[name])
    assert keccak(text=FORMAT["hashes"]["unit"]).hex() == protocol.UNIT[2:]
    assert all(f in Listing.model_fields for f in FORMAT["contracts"]["listings"]["data"][6:].split(", "))
    for kind, artifact in (("fixed", "PeerComputeMarket"), ("metered", "PeerComputeMetered"), ("staged", "PeerComputeStaged")):
        abi = {e["name"]: e for e in load_artifact(artifact)["abi"] if e["type"] == "function"}
        order = [[c["name"], c["type"]] for c in abi["getOrder"]["outputs"][0]["components"]]
        assert order == FORMAT["contracts"][kind]["order"]
        for signature in FORMAT["contracts"][kind]["decisions"]:
            name, types = signature[:-1].split("(")
            assert [i["type"] for i in abi[name]["inputs"]] == types.split(",")


def evidence() -> dict:
    """What a buyer holds after an order paid by use, put together from the vectors."""
    by_name = {m["name"]: m for m in VECTORS["messages"]}
    receipt = by_name["UsageReceipt"]
    answer = VECTORS["texts"][1]
    return {"kind": "UsageReceipt", "contract": VECTORS["markets"]["first"], "id": by_name["MeteredQuote"]["digests"]["first"],
            "offer": {"quote": by_name["MeteredQuote"]["value"]}, "request": by_name["StreamRequest"]["value"], "prompt": "hello",
            "output": answer["text"], "salt": answer["salt"], "receipt": receipt["value"], "signature": receipt["signatures"]["first"]}


def test_client_checks_receipts():
    good = evidence()
    assert client("check", good).returncode == 0
    other = VECTORS["markets"]["second"]
    for change, reason in (
        ({"contract": other}, "not signed"), ({"output": good["output"] + "!"}, "answer"), ({"prompt": "hello!"}, "count"),
        ({"id": "0x" + "00" * 32}, "order"), ({"request": good["request"] | {"seed": 1}}, "question"),
        ({"receipt": good["receipt"] | {"outputUnits": 1}}, "not signed"),
        ({"offer": {"quote": good["offer"]["quote"] | {"termsHash": "0x" + "11" * 32}}}, "terms"),
    ):
        done = client("check", copy.deepcopy(good) | change)
        assert done.returncode == 1 and reason in done.stderr, (change, done.stderr)
    # A receipt that the seller did sign, with one character too many in it.
    seller = Account.from_key(keccak(text=VECTORS["keys_are_derived_from"][0]))
    more = good["receipt"] | {"outputUnits": good["receipt"]["outputUnits"] + 1}
    signature = sign(protocol.UsageReceipt.model_validate(more), good["contract"], seller)
    assert "count" in client("check", good | {"receipt": more, "signature": signature}).stderr


def test_nothing_private_in_the_examples():
    text = json.dumps([VECTORS, FORMAT])
    keys = [keccak(text=t).hex() for t in VECTORS["keys_are_derived_from"]]
    assert not any(k in text for k in keys)


# The first port that is chosen for the separate seller is taken by the time it starts, as it happened once in the CI.
TAKEN = """
import socket, sys, interop_nodes
other, choose, begin = socket.create_server(("127.0.0.1", 0)), interop_nodes.free_port, interop_nodes.InteropRun.start_separate_seller
def start(run):
    interop_nodes.free_port = lambda: (setattr(interop_nodes, "free_port", choose), other.getsockname()[1])[1]
    log = begin(run)
    assert interop_nodes.free_port is choose and run.node_port != other.getsockname()[1]
    return log
interop_nodes.InteropRun.start_separate_seller = start
sys.exit(interop_nodes.main())
"""


def test_run_with_two_markets(tmp_path):
    report = finish(start(tmp_path, "-c", TAKEN, "--timeout", 280), tmp_path, 320)
    if path := os.environ.get("INTEROP_REPORT"):
        Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    assert report["passed"], json.dumps(report, indent=2)


READ = """import { pathToFileURL } from "node:url";
const { Chain, fromBoard } = await import(pathToFileURL(process.argv[4]));
const [, rpc, listings, contract] = process.argv, found = {};
for (const name of ["chat", "gone", "bad", "over", "other"]) {
  found[name] = await fromBoard(new Chain(rpc, Buffer.alloc(32, 1)), { listings, contract, name }).catch((error) => error.message);
}
console.log(JSON.stringify(found));"""


def test_the_chain_says_whose_listing_it_is_and_whether_it_still_counts(rpc, tmp_path):
    """The text of a listing is whatever its publisher wrote. A service that was withdrawn, or whose newest text is unusable, is gone."""
    deployment, chains = devchain.deploy(rpc), []
    for name in ("honest", "liar"):
        account = load_or_create_key(tmp_path / name)
        devchain.faucet(rpc, deployment, account.address, 0)
        chains.append(Chain(rpc, deployment, account).market())
    honest, liar = chains
    until = honest.block_time() + 3600

    def put(chain, name, said, revision=1, end=until):
        chain.publish(service_id(name), revision, end, json.dumps(said).encode())

    def text(name, **more):
        return {"version": 1, "name": name, "url": "http://127.0.0.1:1", "market": deployment.market, "price": 5, **more}

    put(honest, "chat", text("chat"))
    put(honest, "gone", text("gone"))
    honest.withdraw(service_id("gone"), 2)
    put(honest, "bad", text("bad"))
    put(honest, "bad", None, 2)
    put(liar, "over", text("over", until=2**40), end=honest.block_time() + 30)
    put(liar, "other", text("other", seller=honest.account.address, revision=7, until=2**40))
    for wrong in (None, 5, [], {"name": {"toString": 1}}):
        put(liar, "chat", wrong, liar.revision(service_id("chat")) + 1)
    for number, market in enumerate(({"toString": 1}, None, [deployment.market], 5)):
        put(liar, f"odd-{number}", text(f"odd-{number}", market=market))
    honest.w3.provider.make_request("evm_mine", [])
    done = subprocess.run(["node", "--input-type=module", "-e", READ, rpc, deployment.listings, deployment.market, str(HERE / "client.mjs")],
                          capture_output=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert (found["chat"]["seller"], found["chat"]["revision"], found["chat"]["until"]) == (honest.account.address.lower(), 1, until)
    assert found["gone"] == found["bad"] == "no such listing in this market"
    assert (found["other"]["seller"], found["other"]["revision"], found["other"]["until"]) == (liar.account.address.lower(), 1, until)
    assert found["over"]["until"] < until, "the end is the one of the chain"
