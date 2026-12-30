#!/usr/bin/env python3
"""Standalone validator for PeerCompute scripts/upgrade_nodes.py JSON reports.

Uses Python standard library only. Never trusts top-level ``passed: true`` alone:
independently verifies required scenarios, buyer/seller compatibility matrix
checks, duplicate-payment / duplicate-settlement guards, exact per-scenario
integer balance conservation, aggregate buyer/seller/fee totals, log hygiene,
and cleanup status.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BY_USE = 11_000
EXPECTED_FEE_PERCENT = 1
EXPECTED_SCENARIO_ORDER = (
    "four pairs, fixed price",
    "versions and paying by use",
    "upgrade with open orders",
    "back to the earlier version",
    "forward again",
)
SUPPORTED_REVISIONS = {
    "709e59c": {"reserves": False},
    "af4d387": {"reserves": True},
}
BUYER_KEYS = ("old-buyer", "new-buyer")
SELLER_KEYS = ("old-seller", "new-seller", "old-direct", "new-direct")
DIRECT_KEYS = ("old-direct", "new-direct")
EXPECTED_CLEANUP = {
    "programs_that_had_to_be_killed": 0,
    "ports_still_open": 0,
    "temporary_folder_removed": True,
}


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _expected_spec(price: int, reserves: bool) -> dict[str, dict[str, Any]]:
    fee = price // 100
    net = price - fee
    half = price // 2
    half_fee = half // 100
    half_net = half - half_fee
    use_fee = BY_USE // 100
    extra = price if reserves else 0
    extra_fee = extra // 100
    extra_net = extra - extra_fee

    common_checks = (
        "no order was paid twice",
        "payments",
        "inferences",
        "balance changes",
    )

    four_pairs_checks = [
        "old-buyer got the answer of old-seller",
        "old-buyer got the answer of new-seller",
        "old-buyer got the answer of old-direct",
        "old-buyer got the answer of new-direct",
        "new-buyer got the answer of new-seller",
        "new-buyer got the answer of old-direct",
        "new-buyer got the answer of new-direct",
        (
            "new-buyer got the answer of old-seller"
            if reserves
            else "this buyer pays no market seller that cannot keep a slot"
        ),
        "settled in the records of old-buyer",
        "settled in the records of new-buyer",
        *common_checks,
    ]

    versions_checks = [
        "the earlier seller announces no versions",
        "this seller announces its versions",
        "the earlier version has no command to buy by use",
        "the earlier version stops at a deployment file of this one",
        "by use from the earlier seller: refused",
        "and nothing was paid",
        "by use from this seller",
        (
            "a fixed price only if either is fine, and it says why"
            if reserves
            else "either is fine, but the seller cannot keep a slot"
        ),
        *common_checks,
    ]

    upgrade_checks = [
        "four orders are under way, one of them a quote",
        "money of the seller as before",
        "rehearsal of the seller",
        "money of the buyer as before",
        "rehearsal of the buyer",
        "orders of the seller",
        "orders of the buyer",
        "a second run changes nothing",
        "work that was interrupted is not repeated but refunded",
        "answer for the order paid before",
        "answer for the order quoted before",
        "every order ended as it should",
        "nothing is locked any more",
        *common_checks,
    ]

    back_checks = [
        "no way back with an open order by use",
        "and no file for the earlier version",
        "then it is possible, with all orders",
        "the file is the one that the earlier version had",
        "the buyer's earlier program reads what this one wrote",
        "the earlier program knows the orders made meanwhile",
        *common_checks,
    ]

    forward_checks = [
        "done by the program itself",
        "all orders are there",
        "each of them was paid once",
        "the seller's balance is what its orders brought",
        "the backups can be deleted",
        *common_checks,
    ]

    def nz(mapping: dict[str, int]) -> dict[str, int]:
        return {k: v for k, v in mapping.items() if v != 0}

    return {
        "four pairs, fixed price": {
            "checks": four_pairs_checks,
            "payments": 7 + (1 if reserves else 0),
            "inferences": 7 + (1 if reserves else 0),
            "balance_changes": nz({
                "old-buyer": -4 * price,
                "new-buyer": -3 * price - extra,
                "old-seller": net + extra_net,
                "new-seller": 2 * net,
                "old-direct": 2 * price,
                "new-direct": 2 * price,
                "maintenance": 3 * fee + extra_fee,
            }),
        },
        "versions and paying by use": {
            "checks": versions_checks,
            "payments": 1 + (1 if reserves else 0),
            "inferences": 1 + (1 if reserves else 0),
            "balance_changes": nz({
                "new-buyer": -extra - BY_USE,
                "old-seller": extra_net,
                "new-seller": BY_USE - use_fee,
                "maintenance": extra_fee + use_fee,
            }),
        },
        "upgrade with open orders": {
            "checks": upgrade_checks,
            "payments": 5,
            "inferences": 5,
            "balance_changes": nz({
                "old-buyer": -3 * price - half,
                "old-seller": 3 * net + half_net,
                "maintenance": 3 * fee + half_fee,
            }),
        },
        "back to the earlier version": {
            "checks": back_checks,
            "payments": 2,
            "inferences": 2,
            "balance_changes": nz({
                "new-buyer": -price - BY_USE,
                "old-seller": net + BY_USE - use_fee,
                "maintenance": fee + use_fee,
            }),
        },
        "forward again": {
            "checks": forward_checks,
            "payments": 0,
            "inferences": 0,
            "balance_changes": {},
        },
    }


def check_report(
    report: Any,
    expected_old: str | None = None,
) -> tuple[bool, list[str], dict[str, Any]]:
    errors: list[str] = []
    summary: dict[str, Any] = {}

    if not isinstance(report, dict):
        return False, ["report root must be a JSON object"], summary

    if report.get("passed") is not True:
        errors.append(f"top-level passed must be True (got {report.get('passed')!r})")
    if report.get("error") is not None:
        errors.append(f"top-level error must be None (got {report.get('error')!r})")
    if report.get("logs_are_clean") is not True:
        errors.append(f"logs_are_clean must be True (got {report.get('logs_are_clean')!r})")

    cleanup = report.get("cleanup")
    if cleanup != EXPECTED_CLEANUP:
        errors.append(f"cleanup mismatch: got {cleanup!r}, expected {EXPECTED_CLEANUP!r}")

    fee_percent = report.get("fee_percent")
    if not _is_strict_int(fee_percent) or fee_percent != EXPECTED_FEE_PERCENT:
        errors.append(f"fee_percent must be integer {EXPECTED_FEE_PERCENT} (got {fee_percent!r})")

    price = report.get("price")
    if not _is_strict_int(price) or price <= 0:
        errors.append(f"price must be a positive integer (got {price!r})")

    earlier_version = report.get("earlier_version")
    if not isinstance(earlier_version, str) or earlier_version not in SUPPORTED_REVISIONS:
        errors.append(
            f"unsupported earlier_version {earlier_version!r}; expected one of {sorted(SUPPORTED_REVISIONS)}"
        )
    elif expected_old is not None and earlier_version != expected_old:
        errors.append(
            f"earlier_version mismatch: got {earlier_version!r}, expected {expected_old!r}"
        )

    scenarios = report.get("scenarios")
    if not isinstance(scenarios, list):
        errors.append("scenarios must be a list")
        return False, errors, summary

    actual_names = [s.get("name") if isinstance(s, dict) else None for s in scenarios]
    if tuple(actual_names) != EXPECTED_SCENARIO_ORDER:
        errors.append(
            f"scenario list/order mismatch: got {actual_names!r}, expected {list(EXPECTED_SCENARIO_ORDER)!r}"
        )

    if errors and (not _is_strict_int(price) or price <= 0 or earlier_version not in SUPPORTED_REVISIONS):
        return False, errors, summary

    reserves = SUPPORTED_REVISIONS[earlier_version]["reserves"]
    spec = _expected_spec(price, reserves)

    by_name: dict[str, dict[str, Any]] = {}
    for idx, sc in enumerate(scenarios):
        if not isinstance(sc, dict):
            errors.append(f"scenario[{idx}] must be an object")
            continue
        name = sc.get("name")
        if name in by_name:
            errors.append(f"duplicate scenario name: {name!r}")
        else:
            by_name[name] = sc

    account_totals: dict[str, int] = {}
    total_payments = 0
    total_inferences = 0

    for name in EXPECTED_SCENARIO_ORDER:
        sc = by_name.get(name)
        if sc is None:
            errors.append(f"missing scenario: {name!r}")
            continue
        expected = spec[name]

        if sc.get("passed") is not True:
            errors.append(f"scenario {name!r}: passed must be True (got {sc.get('passed')!r})")

        checks = sc.get("checks")
        if not isinstance(checks, dict):
            errors.append(f"scenario {name!r}: checks must be a dict")
        else:
            for key in expected["checks"]:
                if key not in checks:
                    errors.append(f"scenario {name!r}: missing required check {key!r}")
                elif checks[key] is not True:
                    errors.append(f"scenario {name!r}: check {key!r} is not True (got {checks[key]!r})")
            for key, val in checks.items():
                if val is not True:
                    errors.append(f"scenario {name!r}: check {key!r} failed (got {val!r})")

        payments = sc.get("payments")
        inferences = sc.get("inferences")
        if not _is_strict_int(payments) or payments != expected["payments"]:
            errors.append(
                f"scenario {name!r}: payments mismatch (got {payments!r}, expected {expected['payments']!r})"
            )
        else:
            total_payments += payments

        if not _is_strict_int(inferences) or inferences != expected["inferences"]:
            errors.append(
                f"scenario {name!r}: inferences mismatch (got {inferences!r}, expected {expected['inferences']!r})"
            )
        else:
            total_inferences += inferences

        if _is_strict_int(payments) and _is_strict_int(inferences) and payments != inferences:
            errors.append(
                f"scenario {name!r}: payments ({payments}) != inferences ({inferences})"
            )

        changes = sc.get("balance_changes")
        if not isinstance(changes, dict):
            errors.append(f"scenario {name!r}: balance_changes must be a dict")
            continue

        bad_type = False
        for acct, delta in changes.items():
            if not _is_strict_int(delta):
                errors.append(
                    f"scenario {name!r}: balance_changes[{acct!r}] must be strict int (got {delta!r})"
                )
                bad_type = True
                continue
            account_totals[acct] = account_totals.get(acct, 0) + delta

        if not bad_type:
            if changes.get("contracts", 0) != 0:
                errors.append(
                    f"scenario {name!r}: non-zero locked contracts delta ({changes.get('contracts')!r})"
                )
            zero_sum = sum(changes.values())
            if zero_sum != 0:
                errors.append(f"scenario {name!r}: balance_changes do not sum to 0 (sum={zero_sum})")
            if changes != expected["balance_changes"]:
                errors.append(
                    f"scenario {name!r}: balance_changes mismatch: got {changes!r}, expected {expected['balance_changes']!r}"
                )

    buyer_spend = sum(-account_totals.get(k, 0) for k in BUYER_KEYS)
    seller_net = sum(account_totals.get(k, 0) for k in SELLER_KEYS)
    maintenance_fee = account_totals.get("maintenance", 0)
    direct_net = sum(account_totals.get(k, 0) for k in DIRECT_KEYS)
    net_sum = sum(account_totals.values())
    if net_sum != 0:
        errors.append(f"aggregate balance_changes do not sum to 0 (sum={net_sum})")
    if buyer_spend != seller_net + maintenance_fee:
        errors.append(
            f"conservation mismatch: buyer_spend={buyer_spend} != seller_net={seller_net} + maintenance={maintenance_fee}"
        )

    summary = {
        "earlier_version": earlier_version,
        "reserves": reserves,
        "price": price,
        "scenario_count": len(scenarios),
        "total_payments": total_payments,
        "total_inferences": total_inferences,
        "buyer_spend": buyer_spend,
        "seller_net": seller_net,
        "direct_net": direct_net,
        "maintenance_fee": maintenance_fee,
        "account_totals": account_totals,
        "zero_sum_delta": net_sum,
    }
    return len(errors) == 0, errors, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path, help="path to upgrade_nodes.py JSON report")
    parser.add_argument(
        "--expected-old",
        choices=sorted(SUPPORTED_REVISIONS),
        default=None,
        help="require earlier_version to match this revision",
    )
    parser.add_argument("--json", action="store_true", help="output machine-readable JSON")
    args = parser.parse_args(argv)

    try:
        data = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        payload = {"ok": False, "errors": [f"failed to read JSON report: {exc}"], "summary": {}}
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"FAIL: {payload['errors'][0]}", file=sys.stderr)
        return 1

    ok, errors, summary = check_report(data, expected_old=args.expected_old)
    if args.json:
        print(json.dumps({"ok": ok, "errors": errors, "summary": summary}, indent=2))
    elif ok:
        print(
            "PASS:",
            f"earlier={summary['earlier_version']}",
            f"scenarios={summary['scenario_count']}",
            f"payments={summary['total_payments']}",
            f"inferences={summary['total_inferences']}",
            f"buyer_spend={summary['buyer_spend']}",
            f"seller_net={summary['seller_net']}",
            f"maintenance={summary['maintenance_fee']}",
            f"diff={summary['zero_sum_delta']}",
        )
    else:
        print(f"FAIL ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
