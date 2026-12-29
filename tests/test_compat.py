"""Which versions two programs agree on. Nothing is ever sold in another way than was asked for."""

import pytest
from test_api import desk, world  # noqa: F401

from peercompute import compat
from peercompute.compat import Incompatible, agree, announce, offered
from peercompute.metered import Tariff
from peercompute.protocol import PROTOCOL, UNIT, MeteredQuote, Quote, digest

HERE = "0x" + "ab" * 20
USE = {"unit": UNIT, "escrow": HERE, "input_price": "1", "output_price": "2", "max_input": 5, "max_output": 5,
       "delivery_window": 60, "review_window": 60}
OLD = {"protocol": PROTOCOL, "reservations": {"seconds": 60}}


@pytest.mark.parametrize("info, found", [
    ({"protocol": PROTOCOL}, {"quote": (1,)}),
    (OLD, {"quote": (1,), "reservation": (1,)}),
    (OLD | {"pricing": {"base": 1}}, {"quote": (1, 2), "reservation": (1,), "bid": (1,)}),
    (OLD | {"metered": USE}, {"quote": (1,), "reservation": (1,), "metered": (1,)}),
])
def test_sellers_from_before_the_list(info, found):
    assert offered(info) == found
    assert agree(info, "bid") == (1 if "bid" in found else None)


def test_the_list_says_the_same_as_the_fields_of_before():
    for priced in (False, True):
        for metered in (False, True):
            info = OLD | ({"pricing": {}} | {"pricing": {"x": 1}} if priced else {}) | ({"metered": USE} if metered else {})
            assert offered(info | {"capabilities": announce(priced=priced, metered=metered)}) == offered(info)


def test_newest_common_version():
    info = OLD | {"capabilities": {"quote": [1, 2, 3], "later-thing": [9]}}
    assert agree(info, "quote") == 2 and agree(info, "metered") is None
    said = compat.describe(info)["capabilities"]
    assert said["later-thing"] == {"seller": [9], "here": [], "agreed": None} and said["quote"]["agreed"] == 2


@pytest.mark.parametrize("said", [
    [], "all", {"metered": []}, {"metered": ["1"]}, {"metered": [True]}, {"metered": [0]}, {"metered": 1},
    {"quote": [1]},  # but there are terms for paying by use
    {f"c{n}": [1] for n in range(51)},
])
def test_unusable_lists_end_the_talk(said):
    with pytest.raises(Incompatible):
        agree(OLD | {"metered": USE, "capabilities": said}, "metered")


def test_other_protocol():
    with pytest.raises(Incompatible, match="another protocol"):
        offered({"protocol": "peercompute/0.2"})


@pytest.mark.parametrize("change", [
    {"capabilities": {"quote": [1], "metered": [2]}},
    {"capabilities": {"quote": [1]}},
    {"metered": USE | {"escrow": "0x" + "cd" * 20}},
    {"metered": USE | {"unit": "0x" + "00" * 32}},
    {"metered": {"soon": True}},
    {"metered": "yes"},
])
def test_unusable_terms_by_use_are_an_error_and_not_silence(change):
    good = OLD | {"metered": USE, "capabilities": {"quote": [1], "metered": [1]}}
    assert Tariff.agreed(good, HERE).output_price == 2
    with pytest.raises(Incompatible):
        Tariff.agreed(good | change, HERE)
    assert Tariff.agreed(OLD, HERE) is None


def test_an_order_id_never_fits_two_kinds_of_order_or_two_contracts():
    parts = dict(buyer=HERE, seller=HERE, token=HERE, termsHash=UNIT, expiresAt=1, deliveryWindow=1, reviewWindow=1, nonce=UNIT)
    by_use = MeteredQuote(unit=UNIT, inputPrice=1, outputPrice=1, maxInput=1, maxOutput=1, **parts)
    ids = {digest(m, e) for m in (Quote(amount=1, **parts), by_use) for e in (HERE, "0x" + "cd" * 20)}
    assert len(ids) == 4


def _as(monkeypatch, w, change):
    """The seller announces this instead."""
    info = w.service.info
    monkeypatch.setattr(w.service, "info", lambda: change(info()))


# `n`: the name of the newest rule for paying by use that this seller offers, "staged" or "metered".
@pytest.mark.parametrize("change", [
    lambda i, n: i | {"capabilities": i["capabilities"] | {n: [7]}},
    lambda i, n: i | {"capabilities": {k: v for k, v in i["capabilities"].items() if k != n}},
    lambda i, n: i | {n: i[n] | {"escrow": "0x" + "cd" * 20}},
    lambda i, n: i | {"protocol": "peercompute/9"},
    lambda i, n: i | {n: {k: v for k, v in i[n].items() if k != ("step" if n == "staged" else "max_input")}},
    lambda i, n: i | {n: i[n] | {"step" if n == "staged" else "max_input": "200"}},
])
@pytest.mark.parametrize("billing", ["auto", "metered"])
def test_no_quiet_change_to_a_fixed_price(desk, monkeypatch, change, billing):  # noqa: F811
    d = desk()
    _as(monkeypatch, d.w, lambda info: change(info, d.w.rule))
    said = d.ask(peercompute={"billing": billing, "max_output_chars": None})
    assert said.status_code >= 400 and said.json()["error"]["code"] == "other_version"
    assert d.funded() == 0 and d.spent() == 0 and d.requests.used()["held"] == "0"


def test_fixed_price_after_a_plain_no_is_said_aloud(desk, world):  # noqa: F811
    d = desk(world(metered=None))
    unsaid = d.ask("a", peercompute={"max_output_chars": None})
    assert (unsaid.status_code, unsaid.json()["error"]["code"]) == (409, "fixed_only") and d.funded() == d.spent() == 0
    chosen = d.ask("a", peercompute={"max_output_chars": None}, max_tokens=8).json()["peercompute"]  # tokens: only a fixed price has them
    assert chosen["billing"] == "fixed" and chosen["fixed_because"] == "the seller does not sell by use"
    asked = d.ask("b", "second", peercompute={"billing": "fixed", "max_output_chars": None}).json()["peercompute"]
    assert asked["fixed_because"] == "asked for"
    refused = d.ask("c", "third", peercompute={"billing": "metered"}).json()["error"]
    assert refused["code"] == "not_metered" and d.funded() == 2


def test_a_seller_of_an_earlier_version_is_understood(desk, monkeypatch):  # noqa: F811
    d = desk()
    _as(monkeypatch, d.w, lambda i: {k: v for k, v in i.items() if k != "capabilities"})
    assert d.ask().json()["peercompute"]["billing"] == "metered"
