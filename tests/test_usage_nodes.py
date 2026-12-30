"""Buyer and seller as programs of their own that count dishonestly, and a defect that this has shown."""

import json
import time

import httpx
from metered_world import STEP, Cutting, Writer, make_world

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
