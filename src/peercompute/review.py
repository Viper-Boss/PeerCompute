"""Why one listing has the score it has: how new it is, who traded with whom, what was measured, and what was corrected.

Rebuilt from the chain and the files the buyer trusts, each time. It never says that somebody cheated:

* without a history the score is a neutral starting value, not praise;
* one customer is one voice, however many orders it makes, and one to whom the seller itself is linked raises no score
  (counterparties.py). What the earlier rule would say stands next to it;
* trades in both directions, or mostly with one address, and a rejection, which one side decides alone, are reasons
  to look closer. A rejection counts in the delivery record, and neither proves fraud;
* independent measurements can lower the score further, and a meter that was wrong can take its statement back. What it had said
  stays in the record.

Nothing here names a buyer, an order, a question or the wording of an objection. Small numbers are given as ranges.
"""

from collections import Counter

from . import comparison, disputes, metering
from . import market as trading
from .evidence import HOUR, WEEK, trade_signals
from .counterparties import VERDICTS
from .insights import RULE, evaluate, rating
from .metering import OBJECTIONS
from .protocol import ProtocolError, digest, require_signer

HOW_MANY = ((0, "0"), (19, "1-19"), (49, "20-49"), (99, "50-99"), (499, "100-499"))
HOW_MANY_BUYERS = ((0, "0"), (9, "1-9"), (19, "10-19"), (49, "20-49"), (99, "50-99"))
NEUTRAL = rating([], 0)["score"]


def span(n: int, steps=HOW_MANY) -> str:
    """Roughly how many. Exact small numbers would help to find single customers."""
    return next((name for most, name in steps if n <= most), f"{steps[-1][0] + 1}+")


def _sample(trades) -> dict:
    return {"orders": span(len(trades)), "buyer_addresses": span(len({t.buyer for t in trades}), HOW_MANY_BUYERS)}


def _counting(history, entry, trades, now: int, certified: bool, factor: float) -> dict:
    """How much the customers behind a score weigh. Everybody can check it with the chain; no address is named."""
    credit = evaluate(trades, (), now, verified=certified)
    owner, linked = {t.buyer for t in history.trades[entry.node or entry.seller]}, history.links.of(entry.seller)
    here = {b: why for b, why in linked.items() if b in owner}
    verdicts = {b: history.links.verdict(entry.seller, b) for b in here}
    weight = credit["history"]
    return {
        "rule": RULE, "earlier_rule": {"rule": 1, "score": round(evaluate(trades, (), now, verified=certified, rule=1)["score"] * factor, 1)},
        "range": [round(n * factor, 1) for n in credit["range"]], "independent_customers": span(
            len({t.buyer for t in trades if not t.linked}), HOW_MANY_BUYERS),
        "confidence": "none" if not weight else "low" if weight < 10 else "medium" if weight < 40 else "high",
        "linked": {
            "customers": span(len(here), HOW_MANY_BUYERS), "orders": span(sum(t.buyer in here for t in trades)),
            "reasons": sorted({why for found in here.values() for why in found}), "proof": "none: this can be perfectly honest",
            "effect_on_score": "their orders do not raise it, their rejections count",
            "reviewed": {name: span(n, HOW_MANY_BUYERS) for name in VERDICTS if (n := sum(v == name for v in verdicts.values()))},
            "statements": sorted(({"at": s.issuedAt, "independent": bool(s.independent)}
                                  for b in here for s in history.links.record(entry.seller, b)), key=lambda s: (s["at"], s["independent"]))},
    }


def _disputed(chain, trades, now: int, block: int, trust) -> dict | None:
    """What became of the rejections in the register of appeals, in numbers only. The score itself stays as it is: a
    second count, without rejections that were taken back or that trusted reviewers contradict, stands next to it."""
    if not chain.deployment.disputes:
        return None
    orders = {t.key: "0x" + t.key.rsplit("/", 1)[1] for t in trades if t.state == "Rejected"}
    said = disputes.recount(disputes.all_cases(chain, block), orders.values(), trust.reviewers if trust else ())
    again = evaluate([t for t in trades if orders.get(t.key) not in said["left_out"]], (), now)["score"]
    return {"states": said["states"], "left_out": len(said["left_out"]), "score_of_second_count": again,
            "effect_on_score": "none", "fault": "never decided here"}


def _objections(files, chain, seller: str, statements: dict, rejected: set, pools: set, now: int) -> list[dict]:
    """Of this seller, about something that is really there. They change nothing and are never dropped for that."""
    found = {}
    for record in dict.fromkeys(o for file in files for o in file.objections):
        said = record.objection
        if said.seller != seller or said.reason not in OBJECTIONS or said.issuedAt > now + metering.CLOCKS_DIFFER:
            continue
        note = statements.get(said.about)
        if said.kind == 0 and (note is None or note["pool"] not in pools) or said.kind == 1 and said.about not in rejected:
            continue
        try:
            require_signer(said, chain.deployment.market, record.signature, seller)
        except ProtocolError:
            continue
        found.setdefault((said.kind, said.about, said.text), {
            "about": "rejection" if said.kind else "measurement", "hour": None if said.kind else note["hour"],
            "reason": OBJECTIONS[said.reason], "at": said.issuedAt, "text_digest": said.text,
            "outcome": "the meter took the statement back" if note and note["status"] == "taken back" else "open; nobody decides it here"})
    return sorted(found.values(), key=lambda o: (o["at"], o["text_digest"]))


def review(chain, ref: str, *, trust=None, evidence=(), certified: bool | None = None) -> dict:
    """One listing at one block. `certified` saves looking it up again."""
    block = chain.height()
    entry = trading.find(trading.read_board(chain, block=block)[0], ref)
    history = comparison.History(chain, block, trust.reviewers if trust else (), evidence)
    now, bound = history.time, chain.node_market() if chain.deployment.node_market else None
    capacity = comparison.Capacity(bound, block, now, files=evidence, trust=trust)
    first = comparison.Capacity(bound, block, now, files=evidence, trust=trust, corrected=False)
    if certified is None:
        checked = comparison.worldid.certifications(bound, trust, block) if bound else {}
        certified = entry.node in checked and checked[entry.node].status == "certified"
    trades, events = history.of(entry)
    states = Counter(t.state for t in trades)
    plain, raw = (evaluate(trades, (), now, verified=v)["score"] for v in (False, certified))
    unrejected = evaluate([t for t in trades if t.state != "Rejected"], (), now)["score"]
    disputed = _disputed(chain, trades, now, block, trust)

    node, pools = entry.node, set()
    if node:
        pools = set(capacity.lately[node]) | {capacity.known[node][-1].pool}
    here = [n for n in capacity.trail if n["pool"] in pools]
    report, _ = capacity.of(node)
    before, after = first.factor(node), capacity.factor(node)
    stop = now // HOUR * HOUR
    said = Counter(n["status"] for n in here)
    contradicted = {n["hour"] for n in here if n["status"] == "contradicted"}
    objections = _objections(evidence, chain, entry.seller, {n["statement"]: n for n in capacity.trail},
                             {"0x" + t.key.rsplit("/", 1)[1] for t in history.trades[entry.seller] if t.state == "Rejected"},
                             pools, now)
    week = now - (now - 345600) % WEEK - WEEK
    signal = trade_signals(history.trades, entry.seller, now)
    lately = [t for t in history.trades[entry.seller] if week <= t.closed < week + WEEK and t.state == "Settled"]

    findings = []
    if not trades:
        findings.append("no_history")
    elif evaluate(trades, (), now)["sparse"]:
        findings.append("little_history")
    findings += [name for name in ("concentrated", "reciprocal") if signal[name]]
    if any(t.linked for t in trades):
        findings.append("linked")
    if states["Rejected"]:
        findings.append("rejections")
    if after < 1:
        findings.append("above_capacity")
    if contradicted:
        findings.append("contradicted")
    if any(e[2] == "Corrected" for e in events):
        findings.append("rejection_corrected")
    if before != after:
        findings.append("corrected")
    steps = [{"step": "history", "score": plain, "from": "chain"}]
    if certified:
        steps.append({"step": "certified operator", "score": raw, "from": "verifier"})
    if before != 1 or after != 1:
        steps.append({"step": "first measurements", "score": round(raw * before, 1), "from": "meter"})
    if before != after:
        steps.append({"step": "after corrections", "score": round(raw * after, 1), "from": "meter"})
    return {
        "listing": entry.ref, "scope": "node" if node else "seller", "block": block, "as_of": now,
        "findings": findings,
        "fraud": "never decided here", "effect_of_findings": "rejections and refunds count in the delivery record; independent measurements can lower the score;"
                              " customers linked to the seller do not raise it",
        "score": {"now": round(raw * after, 1), "steps": steps, "neutral_start": NEUTRAL,
                  "meaning": "a neutral starting value, not a good record" if not trades else "from finished orders"},
        "counting": _counting(history, entry, trades, now, certified, after),
        "history": {**_sample(trades), "period": {"from": "the first order", "to": now}, "refunded": states["Refunded"],
                    "enough": bool(trades) and "little_history" not in findings},
        "rejections": {
            "count": states["Rejected"],
            # Orders paid by use only: over, still on record, and no longer in the score.
            "corrected": {"count": sum(e[2] == "Corrected" for e in events), "effect_on_score": "left out",
                          "events": [{"block": b, "index": i} for b, i, state in sorted(events, reverse=True)
                                     if state == "Corrected"][:6]},
            "decided_by": "the buyer alone; no proof of a fault",
            "with_objection": len({o["text_digest"] for o in objections if o["about"] == "rejection"}),
            "score_if_not_counted": unrejected, "score_with_them": plain, "disputes": disputed,
            "events": [{"block": b, "index": i} for b, i, state in sorted(events, reverse=True) if state == "Rejected"][:6]},
        "linked_trades": {
            "status": signal["status"], "period": {"from": week, "to": week + WEEK}, **_sample(lately),
            "needed": {"orders": 20, "buyer_addresses": 10}, "mostly_one_address": signal["concentrated"],
            "in_both_directions": signal["reciprocal"], "effect_on_score": "none",
            "corrected_by": "computed anew each week from the chain"},
        "capacity": {
            "status": report["status"], "period": {"from": stop - 24 * HOUR, "to": stop},
            "simulated": trust.environment != "production" if here and trust else None,
            "hours_complete": len(report["hours"]), "hours_missing": 24 - len(report["hours"]) if node else None,
            "hours_contradicted": len(contradicted), "above": [h for h in report["hours"] if h["ratio"] > 1],
            "statements": {k: said[k] for k in (
                "counted", "repeated", "contradicted", "claimed for two pools", "taken back")},
            "factor_before_corrections": before, "factor": after,
            "corrected_by": "the meter that made the statement"},
        "corrections": sorted(({"hour": n["hour"], "reason": n["reason"], "at": n["corrected_at"]}
                               for n in here if n["status"] == "taken back"), key=lambda c: (c["hour"], c["at"])),
        "objections": objections,
        "not_used": {"evidence": capacity.account["ignored"] if capacity.account else {}},
    }


def statements_about(chain, files, seller: str) -> list[str]:
    """Digests of the statements about pools of this seller's nodes, for an objection."""
    bound = chain.node_market()
    pools = {v.pool for versions in comparison.nodes.read_nodes(bound).values() if versions[0].seller == seller for v in versions}
    return list(dict.fromkeys(
        digest(h.statement, bound.deployment.nodes) for f in files for h in f.hours if h.statement.pool in pools))
