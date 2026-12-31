"""What the page of the buyer's orders and the page of the orders paid by use say about the money: what was paid by use, what open orders
by use can still cost, and what counts against the budget, which is for all requests. `market api` buys at a fixed price, too, and both
pages gave such orders out as paid by use.

The answers are those of the hall itself, over orders on the simulated chain, and the sums are those of the wallet."""

import json
import shutil
import sqlite3
import subprocess
from importlib.resources import files
from pathlib import Path

import httpx
from test_api import START, Desk
from test_missing_list_orders import copied, leave
from test_paid_out_once import FIXED
from test_paid_out_ui import LIST, answers, behind, coins, missing
from test_recovery import staged  # noqa: F401
from test_streaming import until

from peercompute.buyer import BuyerService

COIN = "模拟 USDC"
BLIND = "暂时算不出花费，不是 0"


def shown(tmp_path, cases):
    told = tmp_path / "answers.json"
    told.write_text(json.dumps(cases), encoding="utf-8")
    script = Path(__file__).with_name("test_by_use_amounts.cjs")
    return subprocess.run([shutil.which("node"), str(script), str(files("peercompute") / "web"), str(told)], capture_output=True, encoding="utf-8",
                          timeout=60)


def says(spent=0, held=0, fixed_spent=0, fixed_held=0, undecided=0, budget=None):
    usd = lambda units: f"{coins(units)} {COIN}"  # noqa: E731
    all_spent, all_held = spent + fixed_spent, held + fixed_held + undecided
    return {"tile": coins(held), "way": held > 0, "hint": "，按量未结订单" if held else "，没有按量未结订单", "spent": usd(spent), "held": usd(held),
            "all_spent": usd(all_spent), "all_held": usd(all_held), "undecided": usd(undecided) if undecided else None,
            "limit": usd(budget) if budget else None, "left": usd(budget - all_spent - all_held) if budget else None}


NOBODY_KNOWS = {"tile": "未知", "hint": "暂时读不到，不是 0", "spent": None, "instead": BLIND, "silent": True}


def test_what_is_paid_by_use(staged, tmp_path):  # noqa: F811
    w, cases, pages, budget = staged, [], 0, 3_000_000
    desk = Desk(w, budget=budget)
    chain, me = desk.chain, desk.chain.account.address

    def paid():
        """By the wallet itself. Each page gave it as much again."""
        return (1 + pages) * START - chain.balance(me)

    def look(name, source=w, **sums):
        nonlocal pages
        said = answers(source)
        pages += 1
        cases.append({"name": name, "says": says(**sums), **said})
        return said

    def order(key, **more):
        response = desk.ask(key, "question " + key, **more)
        assert response.status_code == 200, response.text
        return response.json()["peercompute"]["order"]

    look("nothing yet")  # a real zero

    # A fixed price alone: open, paid, rejected and given back. By use nothing was paid, and nothing can be.
    fixed = 0
    for decision in ("confirm", "reject"):
        name, before = order(decision, **FIXED), paid()
        price = before - fixed
        assert price > 0
        look("fixed price alone, open: " + decision, fixed_spent=fixed, fixed_held=price)
        chain.close(decision, name)
        fixed = paid()
        look("fixed price alone: " + decision, fixed_spent=fixed)
    assert 0 < fixed < 2 * price
    count, generate = desk.funded(), w.backend.generate
    w.backend.generate = lambda *_, **__: 1 / 0  # it was paid, nothing came, and the seller gave it back
    assert desk.ask("refund", "question refund", **FIXED).status_code != 200
    w.backend.generate = generate
    until(lambda: desk.funded() == count + 1 and paid() == fixed)
    look("fixed price alone: given back", fixed_spent=fixed)

    # Both. What is open by use is what the wallet has paid in the end.
    by_use = order("by use")
    open_fixed, before = order("another", **FIXED), paid()
    both = look("both open", fixed_spent=fixed, fixed_held=price, held=int(desk.requests.view(by_use)["cost"]))
    assert desk.http.post(f"/v1/orders/{by_use}/confirm").json()["state"] == "Settled"
    spent = paid() - fixed - price
    assert 0 < spent < before - fixed and cases[-1]["says"]["tile"] == coins(spent)
    look("by use paid, fixed price open", spent=spent, fixed_spent=fixed, fixed_held=price)
    chain.close("confirm", open_fixed)
    fixed += price
    assert paid() == fixed + spent
    end = look("both paid", spent=spent, fixed_spent=fixed)

    # The program with the budget says how much is left. The budget is for all requests, as before, and what `market api` tells is the same.
    old = {"budget": str(budget), "spent": str(paid()), "held": "0", "left": str(budget - paid())}
    assert desk.requests.used() == old and desk.http.get("/v1/usage").json() == old | {"max_per_request": str(desk.most)}
    cases.append({**end, "name": "with the budget", "streams": desk.http.get("/v1/orders").json(), "says": says(spent, 0, fixed, budget=budget)})
    count, before, desk.requests.budget = desk.funded(), paid(), paid() + price - 1
    for code, named in (("over_budget", {}), ("budget", {"max_spend": str(price)})):  # one unit is missing, whether the request names a limit or not
        refused = desk.ask("too much", "question too much", max_tokens=16, peercompute={**FIXED["peercompute"], **named})
        assert (refused.status_code, refused.json()["error"]["code"]) == (402, code) and (desk.funded(), paid()) == (count, before)
    desk.requests.budget += 1
    chain.close("confirm", order("just enough", **FIXED))
    fixed += price
    assert paid() == fixed + spent == desk.requests.budget and desk.requests.used()["left"] == "0"
    leave(desk)

    # Bought directly: not a request of a program, so it does not count against the budget.
    direct = BuyerService(chain, w.tmp / "buyer", client=httpx.Client(trust_env=False))
    purchase = direct.fund(w.url, direct.request_offer(w.url, 1_000_000), "directly", 32)
    direct.collect(purchase, wait=30)
    look("bought directly, open", spent=spent, fixed_spent=fixed)
    chain.close("confirm", purchase.order_id)
    look("bought directly", spent=spent, fixed_spent=fixed)

    # A list that cannot be used says nothing: neither zero nor what it said before.
    for spoil in (missing, behind):
        spoiled = copied(w, spoil.__name__)
        spoil(spoiled.tmp / "buyer")
        look("list " + spoil.__name__, spoiled)
        cases[-1]["says"] = NOBODY_KNOWS
        look("and back: " + spoil.__name__, spent=spent, fixed_spent=fixed)

    # A request for which no seller was chosen yet has no way of paying either.
    choosing = copied(w, "choosing")
    with sqlite3.connect(choosing.tmp / "buyer" / LIST) as db:
        db.execute("INSERT INTO requests (key, body, cap, at) VALUES ('made up', 'made up', 40500, 0)")
    db.close()
    picked = look("no seller yet", choosing, spent=spent, fixed_spent=fixed, undecided=40500)

    # Only one figure is another one than a moment ago, and the page is not told to draw anew: the sum of all stays the same.
    used = picked["streams"]["used"]
    for name, one, sums in (("fixed", {"undecided": "0"}, {"fixed_held": 40500}),
                            ("by use", {"undecided": "0", "by_use": {**used["by_use"], "held": "40500"}}, {"held": 40500}),
                            ("fixed after all", {"undecided": "0"}, {"fixed_held": 40500})):
        cases.append({**picked, "name": "chosen: " + name, "streams": {**picked["streams"], "used": {**used, **one}},
                      "says": says(spent=spent, fixed_spent=fixed, **sums)})
    never = {**end["streams"], "offered": False, "orders": [], "total": 0, "used": None}
    silent = [{**o, "state": "unknown"} for o in both["orders"]["orders"]]
    cases += [
        {**end, "name": "no contract for it", "streams": never, "says": {
            "tile": "0", "hint": "没有按量计费合约", "spent": None, "instead": "没有按量计费合约", "silent": True}},
        {**both, "name": "the chain is silent about the orders", "orders": {**both["orders"], "orders": silent}, "says": {
            **next(c["says"] for c in cases if c["name"] == "both open"), "tile": "未知", "hint": "单读不到，不是 0", "silent": True}},
        {**end, "name": "a program that does not tell them apart", "streams": {**end["streams"], "used": {
            k: v for k, v in end["streams"]["used"].items() if k not in ("by_use", "undecided")}}, "says": {
            **next(c["says"] for c in cases if c["name"] == "both paid"), "tile": "未知", "hint": "暂时读不到，不是 0", "spent": "未知", "held": "未知"}}]
    done = shown(tmp_path, cases)
    assert done.returncode == 0 and int(done.stdout) == len(cases) == 23, done.stderr
