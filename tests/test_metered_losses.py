"""The comparison of both rules for paying by use, as it is printed for people."""

import json
import subprocess
import sys

import metered_losses


def test_losses_under_both_rules(tmp_path):
    done = subprocess.run([sys.executable, metered_losses.__file__, "--out", str(tmp_path / "r.json")], capture_output=True, encoding="utf-8",
                          timeout=400)
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    whole, question = 805_000, 5000
    earlier, staged = (report["worst"][rule] for rule in ("earlier", "staged"))
    step = report["agreed"]["price_of_a_step"]
    # Under the earlier rule a lie costs the other side half of everything, or all of it if nobody looks.
    assert earlier["seller_loses"] == whole // 2 and earlier["buyer_loses"] == 800_000
    # In steps it is half a step, before the first confirmation with the question, or one step if nobody looks.
    assert staged["seller_loses"] == (step + question) // 2 and staged["buyer_loses"] == step
    assert staged["paid_for_what_never_arrived"] <= step + question < earlier["paid_for_what_never_arrived"]
    by_name = {(r["rule"], r["scenario"]): r for r in report["trials"]}
    assert len(by_name) == len(report["trials"]) == 29 and all(r["passed"] for r in report["trials"])
    # And what it costs the buyer: a useless answer that was confirmed is paid in full, which was half before.
    assert [by_name[rule, "buyer read all, says nothing arrived"]["buyer_paid"] for rule in ("earlier", "staged")] == [whole // 2, whole]
