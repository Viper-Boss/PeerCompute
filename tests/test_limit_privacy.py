"""Regression tests for `limit_nodes.public_info_hides_limit` and its HTTP response wrapper."""

import copy
import json
from types import SimpleNamespace

import limit_nodes
import pytest

from peercompute import devchain
from peercompute.backends import SimulatedBackend
from peercompute.chain import Chain
from peercompute.config import ProviderConfig
from peercompute.local import load_or_create_key
from peercompute.owner import LimitsWanted, Owner
from peercompute.provider import ProviderService
from peercompute.store import Store

LIMIT = 8550
COLLIDING_ADDR = "0x1234567890abcdef8550" + "ab" * 10
OTHER_ADDR = "0x" + "11" * 20
TOKEN_ADDR = "0x" + "22" * 20
SELLER_ADDR = "0x" + "33" * 20
METERED_ADDR = "0x" + "44" * 20
STAGED_ADDR = "0x" + "55" * 20

ADDRESS_PATHS = (
    ("escrow",),
    ("token",),
    ("seller",),
    ("metered", "escrow"),
    ("staged", "escrow"),
)


def _base_info() -> tuple[dict, dict[tuple[str, ...], str]]:
    info = {
        "protocol": "peercompute/0.1",
        "chain_id": 31337,
        "escrow": OTHER_ADDR,
        "token": TOKEN_ADDR,
        "seller": SELLER_ADDR,
        "accepting": True,
        "price": "250001",
        "capabilities": {"quote": [1], "metered": [1], "staged": [1]},
        "terms": {"model": "simulated", "max_output_tokens": 64},
        "metered": {"escrow": METERED_ADDR, "input_price": "100003", "output_price": "400033"},
        "staged": {"escrow": STAGED_ADDR, "step": 40},
        "notice": "Checks cover signatures only.",
        "has_free_place": True,
        "can_start": True,
    }
    expected = {
        ("escrow",): OTHER_ADDR,
        ("token",): TOKEN_ADDR,
        ("seller",): SELLER_ADDR,
        ("metered", "escrow"): METERED_ADDR,
        ("staged", "escrow"): STAGED_ADDR,
    }
    return info, expected


def _set_path(obj: dict, path: tuple[str, ...], value) -> None:
    cur = obj
    for part in path[:-1]:
        cur = cur[part]
    cur[path[-1]] = value


def _resp(status_code: int, payload=None, *, bad_json: bool = False, raw_text: str | None = None):
    text = raw_text if raw_text is not None else ("{" if bad_json else json.dumps(payload))

    def parse():
        if bad_json:
            raise ValueError("invalid json")
        return json.loads(text)

    return SimpleNamespace(status_code=status_code, text=text, json=parse)


@pytest.mark.parametrize("path", ADDRESS_PATHS)
def test_known_public_address_collision_passes(path):
    """Exact match at an independently known public address path may contain limit digits."""
    before, expected = _base_info()
    _set_path(before, path, COLLIDING_ADDR)
    expected[path] = COLLIDING_ADDR
    after = copy.deepcopy(before)
    assert limit_nodes.public_info_hides_limit(before, after, LIMIT, expected) is True


@pytest.mark.parametrize("path", ADDRESS_PATHS)
def test_spoofed_or_mismatched_address_at_known_path_fails(path):
    """A colliding hex address at a known path that differs from independent data must fail."""
    before, expected = _base_info()
    _set_path(before, path, COLLIDING_ADDR)
    after = copy.deepcopy(before)
    assert limit_nodes.public_info_hides_limit(before, after, LIMIT, expected) is False


def test_known_address_value_at_wrong_or_nested_path_fails():
    """Copying a colliding known address to any non-designated path must still fail."""
    base, expected = _base_info()
    base["escrow"] = COLLIDING_ADDR
    expected[("escrow",)] = COLLIDING_ADDR

    for mut in (
        lambda d: d.__setitem__("other_field", COLLIDING_ADDR),
        lambda d: d["terms"].__setitem__("extra", COLLIDING_ADDR),
        lambda d: d.__setitem__("extra_list", [COLLIDING_ADDR]),
    ):
        leaked = copy.deepcopy(base)
        mut(leaked)
        assert limit_nodes.public_info_hides_limit(leaked, copy.deepcopy(leaked), LIMIT, expected) is False


def test_address_exemptions_require_a_known_field_and_an_actual_address():
    info, expected = _base_info()
    info["extra"] = COLLIDING_ADDR
    assert not limit_nodes.public_info_hides_limit(info, info, LIMIT, {**expected, ("extra",): COLLIDING_ADDR})
    del info["extra"]
    del info["seller"]
    assert not limit_nodes.public_info_hides_limit(info, info, LIMIT, expected)
    info["seller"] = expected[("seller",)] = str(LIMIT)
    assert not limit_nodes.public_info_hides_limit(info, info, LIMIT, expected)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.__setitem__("cap", LIMIT),
        lambda d: d.__setitem__("cap", 18550),
        lambda d: d.__setitem__("cap", str(LIMIT)),
        lambda d: d["terms"].__setitem__("extra", str(LIMIT)),
        lambda d: d.__setitem__("extra", [{"v": LIMIT}]),
        lambda d: d["capabilities"]["quote"].append(str(LIMIT)),
        lambda d: d.__setitem__("notice", f"rejected above {LIMIT}"),
        lambda d: d.__setitem__("unknown_hex", COLLIDING_ADDR),
        lambda d: d.__setitem__("max_loss", "0"),
        lambda d: d["terms"].__setitem__("loss_cap", 1),
        lambda d: d.__setitem__("LOSS", "none"),
        lambda d: d.__setitem__("notice", "Loss limit enabled"),
        lambda d: d.__setitem__(f"cap{LIMIT}", True),
        lambda d: d["terms"].__setitem__(f"k{LIMIT}", 1),
        lambda d: d.__setitem__("extra", [{f"k{LIMIT}": True}]),
    ],
)
def test_static_nested_renamed_key_and_text_leaks_fail(mutator):
    """Recursive inspection catches leaks even if present identically in both before and after."""
    base, expected = _base_info()
    leaked = copy.deepcopy(base)
    mutator(leaked)
    assert limit_nodes.public_info_hides_limit(leaked, copy.deepcopy(leaked), LIMIT, expected) is False
    assert limit_nodes.public_info_hides_limit(base, leaked, LIMIT, expected) is False


@pytest.mark.parametrize(
    "raw_dup",
    [
        lambda b: '{"notice":"8550",' + json.dumps(b)[1:],
        lambda b: json.dumps(b).replace('"terms": {', '"terms": {"x": "8550", "x": "ok", ', 1),
        lambda b: json.dumps(b)[:-1] + ', "extra": [{"v": "8550", "v": "ok"}]}',
    ],
)
def test_duplicate_json_keys_hiding_limit_fail(raw_dup):
    """Duplicate JSON keys overwriting an earlier limit value must be rejected during parsing."""
    base, expected = _base_info()
    ok = _resp(200, base)
    dup_resp = _resp(200, raw_text=raw_dup(base))
    assert limit_nodes.public_info_responses_hide_limit(dup_resp, dup_resp, LIMIT, expected) is False
    assert limit_nodes.public_info_responses_hide_limit(ok, dup_resp, LIMIT, expected) is False
    assert limit_nodes.public_info_responses_hide_limit(dup_resp, ok, LIMIT, expected) is False


def test_differential_boolean_and_type_changes_fail():
    """Any change in content or JSON type between before and after must fail."""
    before, expected = _base_info()

    flipped = copy.deepcopy(before)
    flipped["accepting"] = False
    assert limit_nodes.public_info_hides_limit(before, flipped, LIMIT, expected) is False

    added = copy.deepcopy(before)
    added["flag"] = "changed"
    assert limit_nodes.public_info_hides_limit(before, added, LIMIT, expected) is False

    bool_vs_int_before = copy.deepcopy(before)
    bool_vs_int_after = copy.deepcopy(before)
    bool_vs_int_before["flag"] = True
    bool_vs_int_after["flag"] = 1
    assert limit_nodes.public_info_hides_limit(bool_vs_int_before, bool_vs_int_after, LIMIT, expected) is False


def test_invalid_responses_and_inputs_fail_safely():
    """Non-200 status, bad/non-dict/empty JSON, non-finite floats, and invalid limits return False."""
    base, expected = _base_info()
    ok = _resp(200, base)

    for bad_resp in (
        _resp(500, base),
        _resp(404, base),
        _resp(503, base),
        _resp(200, bad_json=True),
        _resp(200, []),
        _resp(200, None),
        _resp(200, "ok"),
        _resp(200, 123),
        _resp(200, {}),
    ):
        assert limit_nodes.public_info_responses_hide_limit(bad_resp, ok, LIMIT, expected) is False
        assert limit_nodes.public_info_responses_hide_limit(ok, bad_resp, LIMIT, expected) is False

    for bad_limit in (-1, True, False, "8550", None):
        assert limit_nodes.public_info_hides_limit(base, copy.deepcopy(base), bad_limit, expected) is False

    non_finite = copy.deepcopy(base)
    non_finite["ratio"] = float("nan")
    assert limit_nodes.public_info_hides_limit(non_finite, copy.deepcopy(non_finite), LIMIT, expected) is False


def test_live_provider_info_unchanged_across_private_limit_change(rpc, tmp_path):
    """Real Anvil + ProviderService + Owner.change_limits passes with independent address map."""
    deployment = devchain.deploy(rpc)
    seller = load_or_create_key(tmp_path / "seller")
    devchain.faucet(rpc, deployment, seller.address, 0)
    cfg_path = tmp_path / "provider.toml"
    cfg_path.write_text(
        "[server]\npublic_port = 0\nadmin_port = 0\nrequests_per_minute = 6000\n"
        "[offer]\nprice = 250001\nreservation_ttl = 20\nmax_concurrency = 3\n"
        "[terms]\nmodel = \"simulated\"\nrevision = \"none\"\nweights_sha256 = \"none\"\n"
        "quantization = \"none\"\nlicense = \"none\"\nbackend = \"simulated\"\n"
        "max_prompt_chars = 200\nmax_output_tokens = 64\n"
        "[metered]\ninput_price = 100003\noutput_price = 400033\nmax_output_chars = 160\n"
        f"step_chars = 40\nconfirm_wait = {limit_nodes.CONFIRM}\nquote_ttl = 20\n",
        encoding="utf-8",
    )
    market = Chain(rpc, deployment, seller).market()
    store = Store(tmp_path / "orders.sqlite")
    service = ProviderService(ProviderConfig.load(cfg_path), market, SimulatedBackend(), store)
    owner = Owner(service, cfg_path, tmp_path / "home")
    try:
        owner.change_limits(LimitsWanted(version=owner.view()["version"], max_loss=str(LIMIT + 1)))
        before = service.info()
        owner.change_limits(LimitsWanted(version=owner.view()["version"], max_loss=str(LIMIT)))
        after = service.info()
        expected = {
            ("escrow",): market.deployment.escrow,
            ("token",): market.deployment.token,
            ("seller",): seller.address,
            ("metered", "escrow"): market.metered().deployment.escrow,
            ("staged", "escrow"): market.staged().deployment.escrow,
        }
        assert limit_nodes.public_info_hides_limit(before, after, LIMIT, expected) is True
    finally:
        store.close()
