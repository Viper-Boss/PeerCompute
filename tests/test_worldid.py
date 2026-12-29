"""Optional certification of a node's operator. Everything here is made up: no person, no account, no request to World."""

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
from conftest import PRICE, START
from fastapi.testclient import TestClient
from test_market import NET, fair  # noqa: F401
from test_nodes import CARD
from typer.testing import CliRunner

from peercompute import cli, devchain, worldid
from peercompute import market as trading
from peercompute.buyer import BuyerService
from peercompute.chain import Chain, ChainError
from peercompute.local import load_or_create_key
from peercompute.protocol import ProtocolError, sign
from peercompute.worldid import Submission, Trust, VerifierConfig, VerifierService

LOW, HIGH = PRICE - 1000, PRICE


# -- World's published rules ------------------------------------------------------------------------
@pytest.mark.parametrize("data, expected", [
    (b"", "0x00c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a4"),
    (b"test_signal", "0x00c1636e0a961a3045054c4d61374422c31a95846b8442f0927ad2ff1d6112ed"),
    (bytes([1, 2, 3]), "0x00f1885eda54b7a053318cd41e2093220dab15d65381b1157a3633a83bfd5c92"),
    (b"hello", "0x001c8aff950685c2ed4bc3174f3472287b56d9517b9c948127319a09a7a36dea"),
])
def test_hash_to_field_as_documented(data, expected):
    assert worldid.hash_to_field(data) == expected


def test_request_message_as_documented():
    nonce = "0x008ae1aa597fa146ebd3aa2ceddf360668dea5e526567e92b0321816a4e895bd"
    assert worldid.rp_message(nonce, 1700000000, 1700000300, "test-action").hex() == (
        "01008ae1aa597fa146ebd3aa2ceddf360668dea5e526567e92b0321816a4e895bd000000006553f100000000006553f22c"
        "00aa0ce59768ae5b1c52f07a9387f14f09f277422c0d2f8a268c7bad0c60a46a")


# -- a market with certified and other nodes --------------------------------------------------------
@pytest.fixture
def town(fair):  # noqa: F811
    """alice is dear, bob is cheap; both have a node. A test verifier; the buyer trusts it."""
    fair.dear = fair.seller("alice", 9021, node=CARD, price=HIGH)
    fair.cheap = fair.seller("bob", 9022, node=CARD, price=LOW)
    fair.dear.publish()
    fair.cheap.publish()
    home = fair.tmp / "verifier"
    devchain.faucet(fair.rpc, fair.deployment, load_or_create_key(home).address, 0)
    chain = Chain(fair.rpc, fair.deployment, load_or_create_key(home)).node_market()
    fair.verifier = VerifierService(VerifierConfig(environment="test"), chain, home)
    fair.verifier_home = home
    fair.trust = Trust(environment="test", verifiers=[fair.verifier.address])
    fair.nodes = fair.chain.node_market()
    fair.simulator = worldid.simulator(home)

    def node(seller):
        return seller.service.binding.node

    def submission(seller, person="person one", request=None, result=None, signer=None):
        request = request or fair.verifier.challenge(node(seller))
        message = worldid.message_of(request, seller.chain)
        return Submission(nonce=request["nonce"], result=result or fair.simulator.prove(request, person),
                          signature=sign(message, fair.deployment.attestations, (signer or seller).chain.account))

    def certify(seller, person="person one"):
        return fair.verifier.submit(submission(seller, person))

    def order(**wanted):
        valid = {n for n, c in worldid.certifications(fair.nodes, fair.trust).items() if c.status == "certified"}
        return [e.seller for e in trading.choose(fair.board()[0], certified=valid, **wanted)]

    def status(seller):
        found = worldid.certifications(fair.nodes, fair.trust).get(node(seller))
        return found and found.status

    fair.node, fair.submission, fair.certify, fair.order, fair.status = node, submission, certify, order, status
    yield fair
    fair.verifier.close()


def refused(code, action, *args, **kwargs):
    with pytest.raises(worldid.Refused) as caught:
        action(*args, **kwargs)
    assert caught.value.code == code


def test_certified_node_comes_first_but_only_if_it_fits(town):
    a, b = town.dear.address, town.cheap.address
    assert town.order() == [b, a], "nobody certified: cheapest first"
    town.certify(town.dear)
    assert town.order() == [a, b], "certified first, although dearer"
    assert town.order(max_price=LOW) == [b], "certification does not lift the budget"
    assert town.order(model="another model") == []
    town.certify(town.cheap, "person two")
    assert town.order() == [b, a], "both certified: price decides"


def test_same_price_keeps_a_stable_order(town):
    town.dear.publish(price=LOW)
    a, b = town.dear.address, town.cheap.address
    expected = [e for _, e in sorted([(town.node(town.dear), a), (town.node(town.cheap), b)])]
    assert town.order() == expected == town.order()
    for number, seller in enumerate((town.dear, town.cheap)):
        town.certify(seller, f"person {number}")
    assert town.order() == expected


def test_withdrawn_expired_or_silent_nodes_are_not_offered(town):
    town.certify(town.dear)
    town.dear.service.pause()
    [first, *_] = trading.choose(town.board()[0], certified={town.node(town.dear)})
    asker = BuyerService(town.nodes, town.home, client=town.router)
    assert first.seller == town.dear.address and trading.availability(asker, first) == "paused"
    town.dear.chain.withdraw(trading.service_id("chat"), 2)
    assert town.order() == [town.cheap.address]
    town.dear.publish(lifetime=60)
    town.advance(61)
    assert town.dear.address not in town.order()


def test_copying_certifies_nobody_else(town):
    """The result of one node, handed in by, for, or together with another."""
    request = town.verifier.challenge(town.node(town.dear))
    result = town.simulator.prove(request, "person one")
    refused("bad_signature", town.verifier.submit, town.submission(town.dear, request=request, signer=town.cheap))
    with pytest.raises(ProtocolError, match="not about a node of this seller"):
        worldid.message_of(request, town.cheap.chain)
    refused("wrong_result", town.verifier.submit, town.submission(town.cheap, result=result))
    own = town.verifier.challenge(town.node(town.cheap))
    patched = {**result, "nonce": own["nonce"]}
    refused("wrong_result", town.verifier.submit, town.submission(town.cheap, request=own, result=patched))
    patched["responses"] = [{**result["responses"][0], "signal_hash": worldid.hash_to_field(own["signal"].encode())}]
    refused("not_verified", town.verifier.submit, town.submission(town.cheap, request=own, result=patched))
    assert town.status(town.cheap) is None and town.status(town.dear) is None
    # Saying so oneself has no effect: a listing cannot even carry such a field, and own statements are refused.
    with pytest.raises(ChainError):
        town.cheap.chain.attest(town.node(town.cheap), 1, town.chain.block_time() + 60)
    town.bob.chain.node_market().attest(town.node(town.dear), 4, town.chain.block_time() + 60)
    assert town.status(town.dear) is None, "nobody trusts that address"


def test_one_person_one_node_and_every_challenge_once(town):
    sent = town.submission(town.dear)
    town.verifier.submit(sent)
    refused("challenge_used", town.verifier.submit, sent)
    refused("already_used", town.certify, town.cheap, "person one")
    refused("already_used", town.certify, town.dear, "person two")
    assert town.status(town.cheap) is None and town.certify(town.dear)["node"] == town.node(town.dear), "renewal"
    town.verifier.revoke(town.node(town.dear))
    assert town.certify(town.cheap, "person one") and town.status(town.cheap) == "certified"


@pytest.mark.parametrize("change, code", [
    ({"action": "another-action"}, "wrong_result"), ({"environment": "production"}, "wrong_result"),
    ({"environment": "staging"}, "wrong_result"), ({"protocol_version": "3.0"}, "wrong_result"),
    ({"nonce": "0x01"}, "wrong_result"), ({"responses": []}, "wrong_result"), ({"responses": "x"}, "wrong_result"),
    ({"item": {"identifier": "selfie"}}, "wrong_result"), ({"item": {"issuer_schema_id": 11}}, "wrong_result"),
    ({"item": {"nullifier": "0x0"}}, "wrong_result"), ({"item": {"nullifier": None}}, "wrong_result"),
    ({"item": {"nullifier": "0x1234"}}, "not_verified"), ({"item": {"proof": ["0x1"] * 5}}, "not_verified"),
])
def test_altered_results_are_refused(town, change, code):
    request = town.verifier.challenge(town.node(town.dear))
    result = town.simulator.prove(request, "person one")
    if "item" in change:
        result["responses"][0].update(change["item"])
    else:
        result.update(change)
    refused(code, town.verifier.submit, town.submission(town.dear, request=request, result=result))
    assert town.status(town.dear) is None


def test_late_answers_are_refused(town):
    sent = town.submission(town.dear)
    town.advance(301)
    refused("expired", town.verifier.submit, sent)


def test_expired_and_revoked_nodes_fall_back(town):
    town.certify(town.dear)
    town.advance(30 * 86400 + 1)
    assert town.status(town.dear) == "expired"
    town.dear.publish()
    town.cheap.publish()
    assert town.order() == [town.cheap.address, town.dear.address]
    town.certify(town.dear)
    assert town.order()[0] == town.dear.address
    town.verifier.revoke(town.node(town.dear))
    assert town.status(town.dear) == "revoked" and town.order() == [town.cheap.address, town.dear.address]


def test_everybody_rebuilds_the_same_after_a_restart(town):
    town.certify(town.dear)
    town.verifier.close()
    fresh = Chain(town.rpc, town.deployment).node_market()
    assert worldid.certifications(fresh, town.trust) == worldid.certifications(town.nodes, town.trust)
    chain = Chain(town.rpc, town.deployment, load_or_create_key(town.verifier_home)).node_market()
    town.verifier = VerifierService(VerifierConfig(environment="test"), chain, town.verifier_home)
    refused("already_used", town.certify, town.cheap, "person one")


@pytest.mark.parametrize("certified", [False, True])
def test_trade_needs_no_certification_and_no_verifier(town, certified):
    """The verifier is gone. Certified or not: the same price, fee and rules."""
    if certified:
        town.certify(town.dear)
    town.verifier.close()
    buyer = BuyerService(town.nodes, town.home, client=town.router)
    offer = buyer.request_offer("http://127.0.0.1:9021", PRICE, town.dear.address)
    purchase = buyer.fund("http://127.0.0.1:9021", offer, "hello", 32)
    assert buyer.collect(purchase, wait=5).ok
    buyer.close("confirm", purchase.order_id)
    b = town.chain.balance
    assert (b(town.address), b(town.dear.address), b(town.chain.maintenance)) == (START - PRICE, NET, 2_500)
    chain = Chain(town.rpc, town.deployment, load_or_create_key(town.verifier_home)).node_market()
    town.verifier = VerifierService(VerifierConfig(environment="test"), chain, town.verifier_home)


# -- the real interface, answered by a stand-in -----------------------------------------------------
@pytest.fixture
def world_api(town, monkeypatch):
    """A verifier set up for production, whose requests end in this file instead of at World."""
    key = town.tmp / "app-key"
    key.write_text("0x" + "ab" * 32, encoding="utf-8")
    config = VerifierConfig(environment="production", rp_id="rp_example", app_id="app_example", signing_key_file=key)
    api = SimpleNamespace(calls=[], answer=None)

    def respond(request):
        api.calls.append((str(request.url), json.loads(request.content)))
        if isinstance(api.answer, Exception):
            raise api.answer
        return api.answer(api.calls[-1][1]) if callable(api.answer) else api.answer

    home = town.tmp / "real"
    devchain.faucet(town.rpc, town.deployment, load_or_create_key(home).address, 0)
    chain = Chain(town.rpc, town.deployment, load_or_create_key(home)).node_market()
    client = httpx.Client(transport=httpx.MockTransport(respond))
    api.verifier = VerifierService(config, chain, home, worldid.WorldAPI(config.rp_id, client))

    def sent():
        request = api.verifier.challenge(town.node(town.dear))
        result = {**town.simulator.prove(request, "x"), "environment": "production", "unknown_field": [1, {"a": None}]}
        return Submission(nonce=request["nonce"], result=result, signature=sign(
            worldid.message_of(request, town.dear.chain), town.deployment.attestations, town.dear.chain.account))

    api.sent = sent
    yield api
    api.verifier.close()


def good(body, **changes):
    nullifier = body["responses"][0]["nullifier"]
    return httpx.Response(200, json={
        "success": True, "action": body["action"], "nullifier": nullifier, "environment": "production",
        "results": [{"identifier": "proof_of_human", "success": True, "nullifier": nullifier}], **changes})


def test_result_is_forwarded_unchanged(town, world_api):
    world_api.answer, sent = good, world_api.sent()
    assert world_api.verifier.submit(sent)["environment"] == "production"
    assert world_api.calls == [("https://developer.world.org/api/v4/verify/rp_example", sent.result)]
    address = world_api.verifier.address
    node = town.node(town.dear)
    assert worldid.certifications(town.nodes, Trust(environment="production", verifiers=[address]))[node].status == "certified"
    # Neither kind of statement counts for a buyer who asked for the other one.
    assert worldid.certifications(town.nodes, Trust(environment="test", verifiers=[address])) == {}
    town.certify(town.cheap)
    assert worldid.certifications(town.nodes, Trust(environment="production", verifiers=[town.verifier.address])) == {}


@pytest.mark.parametrize("answer, code", [
    (httpx.ConnectError("down"), "verification_unavailable"),
    (httpx.Response(500, json={}), "verification_unavailable"),
    (httpx.Response(302, headers={"location": "https://example.org"}), "verification_unavailable"),
    (httpx.Response(404, json={"success": False, "code": "x", "detail": "y"}), "verification_unavailable"),
    (httpx.Response(200, content=b"x" * 300_000), "verification_unavailable"),
    (httpx.Response(200, json=[]), "verification_unavailable"),
    (httpx.Response(400, json={"success": False, "code": "all_verifications_failed", "detail": "y"}), "not_verified"),
    (httpx.Response(200, json={"success": True}), "not_verified"),
    (lambda body: good(body, success=False), "not_verified"),
    (lambda body: good(body, action="other"), "not_verified"),
    (lambda body: good(body, environment="staging"), "not_verified"),
    (lambda body: good(body, nullifier="0x1"), "not_verified"),
    (lambda body: good(body, results=[]), "not_verified"),
])
def test_anything_but_a_clear_yes_is_a_no(town, world_api, answer, code):
    world_api.answer, sent = answer, world_api.sent()
    refused(code, world_api.verifier.submit, sent)
    trust = Trust(environment="production", verifiers=[world_api.verifier.address])
    assert worldid.certifications(town.nodes, trust) == {}
    world_api.answer = good
    if code == "verification_unavailable":  # nobody said no, so the same result can be tried again
        assert world_api.verifier.submit(sent)
    else:
        refused("challenge_used", world_api.verifier.submit, sent)


@pytest.mark.parametrize("wrong", [
    {"environment": "production"}, {"environment": "staging", "rp_id": "rp_x", "app_id": "app_x"},
    {"environment": "test", "rp_id": "rp_x"}, {"environment": "test", "signing_key_file": "key"}, {"environment": "none"},
    {"environment": "production", "rp_id": "rp_x/../y", "app_id": "app_x", "signing_key_file": "key"},
])
def test_test_and_real_settings_do_not_mix(wrong):
    with pytest.raises(ValueError):
        VerifierConfig(**wrong)


def test_nothing_private_is_logged_or_published(town, caplog):
    caplog.set_level(logging.DEBUG, "peercompute")
    sent = town.submission(town.dear)
    town.verifier.submit(sent)
    item = sent.result["responses"][0]
    eth = town.chain.w3.eth
    public = b"".join(bytes(tx["input"]) for n in range(eth.block_number + 1) for tx in eth.get_block(n, True)["transactions"])
    stored = (town.verifier_home / "test" / "verifier.sqlite").read_bytes()
    for private in (item["nullifier"], *item["proof"], "person one"):
        assert private not in caplog.text and private.encode() not in public + stored
        if private.startswith("0x"):
            assert bytes.fromhex(private[2:]) not in public


# -- programs ---------------------------------------------------------------------------------------
def test_whole_way_by_command_line(town, monkeypatch):
    town.verifier.close()
    config = town.tmp / "verifier.toml"
    config.write_text('environment = "test"\n', encoding="utf-8")
    service = {"now": None}

    class Net:
        def __init__(self, **_):
            pass

        def stream(self, method, url, **options):
            if ":8710" in url:
                return service["now"].stream(method, url.split(":8710")[1], json=options.get("json"))
            return town.router.stream(method, url, **options)

    monkeypatch.setattr(cli.httpx, "Client", Net)
    town.deployment.save(town.tmp / "deployment.json")
    options = ["--rpc", town.rpc, "--deployment", str(town.tmp / "deployment.json")]
    seller = town.tmp / "alice.toml"
    raw = town.dear.config.model_dump(exclude_none=True)
    seller.write_text("\n".join(f"[{part}]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in raw[part].items())
                                for part in ("server", "offer", "terms", "node")), encoding="utf-8")

    def run(*args, code=0, chain=True):
        done = CliRunner().invoke(cli.app, [*map(str, args), *(options if chain else [])])
        assert done.exit_code == code, done.output
        return done.stdout

    operator, home = cli._verifier(config, town.rpc, town.tmp / "deployment.json", town.verifier_home), town.dear.home
    service["now"] = TestClient(worldid.verifier_app(operator), base_url="http://127.0.0.1")
    request, result, url = town.tmp / "x" / "request.json", town.tmp / "x" / "result.json", "http://127.0.0.1:8710"
    said = run("market", "certify-request", seller, "--verifier", url, "--out", request, "--home", home)
    said += run("verifier", "simulate", request, "--person", "made up", "--out", result, "--home", town.verifier_home, chain=False)
    assert said.count(worldid.SIMULATED) == 2
    run("market", "certify-submit", request, result, "--verifier", url, "--home", home)
    operator.close()
    trust = town.tmp / "trust.toml"
    trust.write_text(f'environment = "test"\nverifiers = ["{operator.address}"]\n', encoding="utf-8")

    first, second = json.loads(run("market", "list", "--verifiers", trust))["listings"]
    assert first["listing"].startswith(town.dear.address)
    assert first["price"] > second["price"] and "certified" in first["listed_first"] and second["listed_first"] is None
    check = first["operator_check"]
    assert check["simulated"] is True and "SIMULATED" in check["meaning"] and "not a real check" in check["status"]
    assert second["operator_check"]["status"] == "not certified"
    assert set(first["record"]["this_node"]) == {"settled", "refunded", "rejected"}
    plain = json.loads(run("market", "list"))["listings"]
    assert [e["price"] for e in plain] == [LOW, HIGH], "without a trust file nobody comes first"
    assert "SIMULATED" in run("market", "node", first["node"]["id"], "--verifiers", trust)
    run("verifier", "revoke", config, first["node"]["id"], "--home", town.verifier_home)
    after = json.loads(run("market", "list", "--verifiers", trust))["listings"]
    assert [e["price"] for e in after] == [LOW, HIGH] and after[1]["operator_check"]["status"].startswith("revoked")


def test_verifier_service_limits_what_it_reads(town):
    http = TestClient(worldid.verifier_app(town.verifier), base_url="http://127.0.0.1")
    assert http.post("/v0/challenges", json={"node": "0x" + "ab" * 32}).json()["error"] == "unknown_node"
    assert http.post("/v0/certifications", content=b"x" * 300_000).status_code == 413
    bad = http.post("/v0/certifications", json={"nonce": "secret-in-the-wrong-place", "result": {}})
    assert bad.status_code == 422 and "secret" not in bad.text
