"""Is a seller slower than they say, or was there only a wait? From the buyer's own answers, by model and time of day.

A queue and the loading of a model come before the first character. After it only the model writes. So the two are looked
at apart: a late start says nothing about the hardware, and a low pace is not explained by a queue.

What a seller says about the last day is compared with the answers which this buyer received from the same model in the
same six hours: a busy evening says nothing against a claim about the morning. Hours about which the seller says nothing
are not judged, and one slow window alone is never enough.

The result is a hint for one buyer: "slower than said" or "not enough to tell". It says nothing about the reason, it is
never sent anywhere, and it changes no score, no order and no payment.
"""

from .load_report import _percentile

DAY, WINDOW = 86400, 6 * 3600
LEAST, EACH, WINDOWS = 20, 8, 2  # answers in all, answers in a window that counts, slow windows needed
MARGIN = 0.8  # for the way through the network, and for clocks


def judge(answers, claim: dict | None) -> dict:
    """answers: (unix time, milliseconds to the first character, characters per second) of one model at one seller; either
    figure may be None. claim: `streaming` of the seller's own report, checked for its shape."""
    result = {"status": "unknown", "why": "no claim", "waiting": None, "answers": 0, "windows": []}
    # 95 of 100 answers are at least this fast, by the claim. Without that figure, half of the claimed median.
    said = {w["from"]: w["chars_per_s_p5"] or w["chars_per_s_p50"] / 2 for w in (claim or {}).get("windows", ())
            if w["chars_per_s_p50"]}
    if not said:
        return result
    until = claim["sampled_until"]
    same = [a for a in answers if until - DAY <= a[0] < until]
    paced = [(at, pace) for at, _, pace in same if pace]
    windows = {}
    for at, pace in paced:
        if (start := int(at // WINDOW) * WINDOW) in said:
            windows.setdefault(start, []).append(pace)
    result["answers"] = counted = sum(map(len, windows.values()))
    result["windows"] = [
        {"from": start, "answers": len(seen), "chars_per_s_p50": round(_percentile(seen, 50), 1),
         "slower": len(seen) >= EACH and 2 * sum(p < MARGIN * said[start] for p in seen) > len(seen)}
        for start, seen in sorted(windows.items())]
    starts, latest = [first for _, first, _ in same if first is not None], claim.get("first_ms_p95")
    if latest is not None and len(starts) >= EACH:
        result["waiting"] = MARGIN * _percentile(starts, 50) > latest
    enough = [w for w in result["windows"] if w["answers"] >= EACH]
    if counted < LEAST or len(enough) < WINDOWS:
        return result | {"why": "too few answers"}
    if sum(w["slower"] for w in enough) >= WINDOWS:
        return result | {"status": "slower than said", "why": None}
    if any(w["slower"] for w in enough):
        return result | {"why": "one slow window only"}
    return result | {"status": "as said", "why": None}
