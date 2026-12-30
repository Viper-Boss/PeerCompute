#!/usr/bin/env python3
"""Standalone validator for PeerCompute scripts/upgrade_nodes.py JSON reports.

Uses Python standard library only. Never trusts top-level ``passed: true`` alone:
independently verifies required scenarios, buyer/seller compatibility matrix
checks, duplicate-payment / duplicate-settlement guards, exact per-scenario
integer balance conservation, aggregate buyer/seller/fee totals, log hygiene,
and strict per-key cleanup status.

Untrusted inputs (unhashable types, invalid UTF-8, malformed JSON, overly long
integers, non-finite constants, or unexpected values) are rejected cleanly with
sanitized errors that never leak tracebacks, raw private values, or local paths.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

BY_USE = 11_000
EXPECTED_FEE_PERCENT = 1
MAX_INT_DIGITS = 100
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
KNOWN_ACCOUNT_KEYS = frozenset((*BUYER_KEYS, *SELLER_KEYS, "maintenance", "contracts"))
CLEANUP_INT_ZERO_KEYS = ("programs_that_had_to_be_killed", "ports_still_open")
CLEANUP_BOOL_TRUE_KEYS = ("temporary_folder_removed",)
EXPECTED_CLEANUP_KEYS = frozenset((*CLEANUP_INT_ZERO_KEYS, *CLEANUP_BOOL_TRUE_KEYS))


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def _is_strict_bool(value: Any) -> bool:
    return type(value) is bool


def _parse_int(raw: str) -> int:
    digits = raw[1:] if raw.startswith("-") else raw
    if len(digits) > MAX_INT_DIGITS:
        raise ValueError("integer exceeds maximum digit limit")
    return int(raw)


def _reject_constant(_token: str) -> Any:
    raise ValueError("non-finite JSON constant is not allowed")


def _validate_cleanup(cleanup: Any, errors: list[str]) -> None:
    if not isinstance(cleanup, dict):
        errors.append(f"cleanup must be a JSON object (got {type(cleanup).__name__})")
        return

    keys = set()
    for key in cleanup.keys():
        if not isinstance(key, str):
            errors.append("cleanup contains a non-string key")
            return
        keys.add(key)

    missing = sorted(EXPECTED_CLEANUP_KEYS - keys)
    extra_count = len(keys - EXPECTED_CLEANUP_KEYS)
    for key in missing:
        errors.append(f"cleanup missing required key {key!r}")
    if extra_count:
        errors.append(f"cleanup contains {extra_count} unexpected key(s)")

    for key in CLEANUP_INT_ZERO_KEYS:
        if key not in cleanup:
            continue
        val = cleanup[key]
        if not _is_strict_int(val):
            errors.append(f"cleanup.{key} must be strict int 0 (got {type(val).__name__})")
        elif val != 0:
            errors.append(f"cleanup.{key} must be 0 (got {val})")

    for key in CLEANUP_BOOL_TRUE_KEYS:
        if key not in cleanup:
            continue
        val = cleanup[key]
        if not _is_strict_bool(val):
            errors.append(f"cleanup.{key} must be strict bool True (got {type(val).__name__})")
        elif val is not True:
            errors.append(f"cleanup.{key} must be True (got False)")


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

    passed = report.get("passed")
    if passed is not True:
        errors.append(f"top-level passed must be strict bool True (got {type(passed).__name__})")

    if report.get("error") is not None:
        errors.append(f"top-level error must be null (got {type(report.get('error')).__name__})")

    logs_clean = report.get("logs_are_clean")
    if logs_clean is not True:
        errors.append(
            f"logs_are_clean must be strict bool True (got {type(logs_clean).__name__})"
        )

    _validate_cleanup(report.get("cleanup"), errors)

    fee_percent = report.get("fee_percent")
    if not _is_strict_int(fee_percent):
        errors.append(f"fee_percent must be strict int {EXPECTED_FEE_PERCENT} (got {type(fee_percent).__name__})")
    elif fee_percent != EXPECTED_FEE_PERCENT:
        errors.append(f"fee_percent must be {EXPECTED_FEE_PERCENT} (got {fee_percent})")

    price = report.get("price")
    valid_price = _is_strict_int(price) and price > 0
    if not _is_strict_int(price):
        errors.append(f"price must be a positive strict int (got {type(price).__name__})")
    elif price <= 0:
        errors.append("price must be greater than 0")

    earlier_version = report.get("earlier_version")
    valid_earlier = isinstance(earlier_version, str) and earlier_version in SUPPORTED_REVISIONS
    if not isinstance(earlier_version, str):
        errors.append(f"earlier_version must be a string (got {type(earlier_version).__name__})")
    elif earlier_version not in SUPPORTED_REVISIONS:
        errors.append(f"unsupported earlier_version; expected one of {sorted(SUPPORTED_REVISIONS)}")
    elif expected_old is not None and earlier_version != expected_old:
        errors.append(f"earlier_version does not match expected revision {expected_old!r}")

    scenarios = report.get("scenarios")
    if not isinstance(scenarios, list):
        errors.append(f"scenarios must be a list (got {type(scenarios).__name__})")
        return False, errors, summary

    actual_names: list[str | None] = []
    for idx, sc in enumerate(scenarios):
        if not isinstance(sc, dict):
            errors.append(f"scenario[{idx}] must be a JSON object (got {type(sc).__name__})")
            actual_names.append(None)
            continue
        name = sc.get("name")
        if not isinstance(name, str):
            errors.append(f"scenario[{idx}].name must be a string (got {type(name).__name__})")
            actual_names.append(None)
            continue
        actual_names.append(name)

    if tuple(actual_names) != EXPECTED_SCENARIO_ORDER:
        errors.append(
            f"scenario list/order mismatch (got {len(scenarios)} item(s); expected {len(EXPECTED_SCENARIO_ORDER)} in fixed order)"
        )

    if not valid_price or not valid_earlier:
        return False, errors, summary

    reserves = SUPPORTED_REVISIONS[earlier_version]["reserves"]
    spec = _expected_spec(price, reserves)

    by_name: dict[str, dict[str, Any]] = {}
    for idx, sc in enumerate(scenarios):
        if not isinstance(sc, dict):
            continue
        name = sc.get("name")
        if not isinstance(name, str):
            continue
        if name in by_name:
            if name in spec:
                errors.append(f"duplicate scenario name: {name!r}")
            else:
                errors.append(f"duplicate unexpected scenario at index {idx}")
        else:
            by_name[name] = sc

    unexpected_count = sum(1 for k in by_name if k not in spec)
    if unexpected_count:
        errors.append(f"scenarios contains {unexpected_count} unexpected scenario name(s)")

    account_totals: dict[str, int] = {}
    total_payments = 0
    total_inferences = 0

    for name in EXPECTED_SCENARIO_ORDER:
        sc = by_name.get(name)
        if sc is None:
            errors.append(f"missing scenario: {name!r}")
            continue
        expected = spec[name]

        sc_passed = sc.get("passed")
        if sc_passed is not True:
            errors.append(
                f"scenario {name!r}: passed must be strict bool True (got {type(sc_passed).__name__})"
            )

        checks = sc.get("checks")
        if not isinstance(checks, dict):
            errors.append(
                f"scenario {name!r}: checks must be a JSON object (got {type(checks).__name__})"
            )
        else:
            expected_check_set = set(expected["checks"])
            for key in expected["checks"]:
                if key not in checks:
                    errors.append(f"scenario {name!r}: missing required check {key!r}")
                elif checks[key] is not True:
                    errors.append(
                        f"scenario {name!r}: check {key!r} must be strict bool True (got {type(checks[key]).__name__})"
                    )
            non_str_keys = 0
            extra_failed = 0
            for key, val in checks.items():
                if not isinstance(key, str):
                    non_str_keys += 1
                elif key not in expected_check_set and val is not True:
                    extra_failed += 1
            if non_str_keys:
                errors.append(f"scenario {name!r}: checks contains {non_str_keys} non-string key(s)")
            if extra_failed:
                errors.append(f"scenario {name!r}: checks contains {extra_failed} failing extra check(s)")

        payments = sc.get("payments")
        inferences = sc.get("inferences")
        if not _is_strict_int(payments):
            errors.append(
                f"scenario {name!r}: payments must be strict int (got {type(payments).__name__})"
            )
        elif payments != expected["payments"]:
            errors.append(
                f"scenario {name!r}: payments mismatch (got {payments}, expected {expected['payments']})"
            )
        else:
            total_payments += payments

        if not _is_strict_int(inferences):
            errors.append(
                f"scenario {name!r}: inferences must be strict int (got {type(inferences).__name__})"
            )
        elif inferences != expected["inferences"]:
            errors.append(
                f"scenario {name!r}: inferences mismatch (got {inferences}, expected {expected['inferences']})"
            )
        else:
            total_inferences += inferences

        if _is_strict_int(payments) and _is_strict_int(inferences) and payments != inferences:
            errors.append(
                f"scenario {name!r}: payments ({payments}) != inferences ({inferences})"
            )

        changes = sc.get("balance_changes")
        if not isinstance(changes, dict):
            errors.append(
                f"scenario {name!r}: balance_changes must be a JSON object (got {type(changes).__name__})"
            )
            continue

        bad_entry = False
        unknown_acct_count = 0
        for acct, delta in changes.items():
            if not isinstance(acct, str):
                errors.append(f"scenario {name!r}: balance_changes contains a non-string key")
                bad_entry = True
                continue
            if acct not in KNOWN_ACCOUNT_KEYS:
                unknown_acct_count += 1
                bad_entry = True
                continue
            if not _is_strict_int(delta):
                errors.append(
                    f"scenario {name!r}: balance_changes[{acct!r}] must be strict int (got {type(delta).__name__})"
                )
                bad_entry = True
                continue
            account_totals[acct] = account_totals.get(acct, 0) + delta

        if unknown_acct_count:
            errors.append(
                f"scenario {name!r}: balance_changes contains {unknown_acct_count} unexpected account key(s)"
            )

        if not bad_entry:
            if changes.get("contracts", 0) != 0:
                errors.append(
                    f"scenario {name!r}: non-zero locked contracts delta ({changes.get('contracts')})"
                )
            zero_sum = sum(changes.values())
            if zero_sum != 0:
                errors.append(f"scenario {name!r}: balance_changes do not sum to 0 (sum={zero_sum})")
            if changes != expected["balance_changes"]:
                errors.append(f"scenario {name!r}: balance_changes do not match expected values")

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

    if not errors:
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


def _read_report_json(report_path: Path) -> tuple[Any, str | None]:
    try:
        raw_text = report_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "report file not found"
    except IsADirectoryError:
        return None, "report path is a directory, not a file"
    except PermissionError:
        return None, "permission denied reading report file"
    except UnicodeDecodeError:
        return None, "report file is not valid UTF-8"
    except OSError:
        return None, "failed to read report file"

    try:
        data = json.loads(
            raw_text,
            parse_int=_parse_int,
            parse_constant=_reject_constant,
        )
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON syntax at line {exc.lineno}, column {exc.colno}"
    except ValueError:
        return None, "invalid JSON numeric value (overly long integer or non-finite constant)"
    except RecursionError:
        return None, "JSON nesting depth exceeded"

    return data, None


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

    data, load_error = _read_report_json(args.report)
    if load_error is not None:
        if args.json:
            print(json.dumps({"ok": False, "errors": [load_error], "summary": {}}, indent=2))
        else:
            print(f"FAIL: {load_error}", file=sys.stderr)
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
