"""Deterministic regression tests for `Hall.order()` snapshot consistency.

All tests run against the local test chain and the built-in simulated wallet
with bounded `threading.Event` synchronization (no sleeps or retry loops).
"""

import threading
from contextlib import suppress

import pytest
from conftest import PRICE
from test_api import world as by_use  # noqa: F401
from test_cross_end_seller import count
from test_payment_states import ONE, TWO, mine, silent  # noqa: F401
from test_retry_wallet import purse  # noqa: F401
from test_streaming import until

from peercompute import hall as hall_mod
from peercompute import wallet
from peercompute.wallet import WalletAccount

TIMEOUT = 15.0
FIXED = pytest.mark.parametrize(("by_use", "kind"), [("staged", "fixed")], indirect=["by_use"], ids=["fixed price"])


class _WatchingJobs(dict):
    """Signals an event when a specific order transitions to a given phase."""

    def __init__(self, initial, order_id_box, target_phase, event):
        super().__init__(initial)
        self._order_id_box = order_id_box
        self._target_phase = target_phase
        self._event = event

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        if key == self._order_id_box[0] and value.phase == self._target_phase:
            self._event.set()


def _payment_tuple(view):
    p = view["payment"]
    return (p["state"], p["about"], p["allowance"], p["charged"])


def _run_reader(hall, order_id, result_box, error_box):
    try:
        result_box.append(hall.order(order_id))
    except BaseException as error:  # pragma: no cover - asserted absent
        error_box.append(error)


def _assert_converged_unpaid(one, sign_calls_before):
    after = one.said("GET", f"orders/{one.order}")
    assert after["phase"] == "failed"
    assert _payment_tuple(after) == ("authorised_unpaid", None, one.cap, "0")
    assert after["payment"]["code"] == "wallet_gone"
    assert after["payment"]["final"] is True
    assert after["payment"]["next"] == "order_again"
    assert one.funded() == 0
    assert count(one.chain, one.who) == 1
    return sign_calls_before


@FIXED
def test_wallet_gone_never_returns_failed_with_unknown_payment(purse, kind, monkeypatch):  # noqa: F811
    """When the simulated wallet exits before signing `fund`, a concurrent
    `Hall.order()` that read `payment_sent=True` before `_unpaid()` finished
    must never combine `phase == 'failed'` with `payment.state == 'unknown'`.
    """
    one = purse(kind)
    order_id_box = [None]
    fund_hit = threading.Event()
    read_stale = threading.Event()
    job_failed = threading.Event()
    sign_calls = {"total": 0, "fund": 0}
    sign_lock = threading.Lock()
    result_box, error_box = [], []

    real_sign = WalletAccount.sign_transaction
    real_record = one.hall._record
    real_saved_of = hall_mod.SavedAnswer.of
    real_jobs = one.hall.jobs
    reader_thread = None

    def sign_wrapped(self, tx):
        action = wallet.read(tx, one.w.deployment).action
        with sign_lock:
            sign_calls["total"] += 1
            if action == "fund":
                sign_calls["fund"] += 1
        if action == "fund":
            self._process.kill()
            self._process.wait(5)
            fund_hit.set()
            assert read_stale.wait(TIMEOUT), "reader did not observe stale payment_sent=True in time"
        return real_sign(self, tx)

    def record_wrapped(order_id):
        found = real_record(order_id)
        if threading.current_thread() is reader_thread and order_id == order_id_box[0]:
            if found[0].payment_sent is True:
                read_stale.set()
        return found

    def saved_of_wrapped(purchase):
        if threading.current_thread() is reader_thread and purchase.order_id == order_id_box[0]:
            assert read_stale.is_set(), "reader reached SavedAnswer.of without observing stale record"
            assert job_failed.wait(TIMEOUT), "writer did not transition job to failed in time"
        return real_saved_of(purchase)

    one.hall.jobs = _WatchingJobs(real_jobs, order_id_box, "failed", job_failed)
    try:
        with monkeypatch.context() as change:
            change.setattr(WalletAccount, "sign_transaction", sign_wrapped)
            change.setattr(one.hall, "_record", record_wrapped)
            change.setattr(hall_mod.SavedAnswer, "of", saved_of_wrapped)

            pending = one.begin(ONE)
            order_id_box[0] = pending["order"]
            one.said("POST", "wallet/decide", {"id": pending["id"], "mark": pending["mark"], "agreed": True})
            assert fund_hit.wait(TIMEOUT), "writer never reached fund signing"

            reader_thread = threading.Thread(
                target=_run_reader,
                args=(one.hall, order_id_box[0], result_box, error_box),
                name="order-snapshot-reader",
            )
            reader_thread.start()
            assert job_failed.wait(TIMEOUT), "writer did not finish transitioning job to failed"
            reader_thread.join(TIMEOUT)
            assert not reader_thread.is_alive(), "reader thread hung"
    finally:
        fund_hit.set()
        read_stale.set()
        job_failed.set()
        if reader_thread is not None and reader_thread.is_alive():
            reader_thread.join(5)
        real_jobs.update(one.hall.jobs)
        one.hall.jobs = real_jobs

    assert not error_box, f"reader raised unexpectedly: {error_box!r}"
    assert len(result_box) == 1
    concurrent = result_box[0]
    payment_info = concurrent["payment"]

    # The torn combination (terminal failed phase + unknown payment) is forbidden.
    assert not (concurrent["phase"] == "failed" and payment_info["state"] == "unknown"), (
        f"torn snapshot returned failed with unknown payment: {concurrent['phase']} {_payment_tuple(concurrent)}"
    )

    if concurrent["phase"] == "paying":
        assert payment_info["final"] is False
        assert payment_info["next"] == "wait"
    else:
        assert concurrent["phase"] == "failed"
        assert _payment_tuple(concurrent) == ("authorised_unpaid", None, one.cap, "0")
        assert payment_info["final"] is True

    calls_before_requery = dict(sign_calls)
    _assert_converged_unpaid(one, calls_before_requery)
    # Re-querying is strictly read-only: zero additional signing calls.
    with monkeypatch.context() as change:
        change.setattr(WalletAccount, "sign_transaction", sign_wrapped)
        second = one.said("GET", f"orders/{one.order}")
    assert second["phase"] == "failed"
    assert _payment_tuple(second) == ("authorised_unpaid", None, one.cap, "0")
    assert sign_calls == calls_before_requery
    assert sign_calls["fund"] == 1


@FIXED
def test_no_record_branch_reuses_initial_job_snapshot(purse, kind, monkeypatch):  # noqa: F811
    """When the record is removed after `Hall.order()` starts but before
    `_record()` executes, the `no_record` branch must reuse the initial `job`
    snapshot instead of re-reading a newer `failed` job.
    """
    one = purse(kind)
    order_id_box = [None]
    fund_hit = threading.Event()
    entered_record = threading.Event()
    job_failed = threading.Event()
    sign_calls = {"total": 0, "fund": 0}
    sign_lock = threading.Lock()
    result_box, error_box = [], []

    real_sign = WalletAccount.sign_transaction
    real_record = one.hall._record
    real_jobs = one.hall.jobs
    reader_thread = None

    def sign_wrapped(self, tx):
        action = wallet.read(tx, one.w.deployment).action
        with sign_lock:
            sign_calls["total"] += 1
            if action == "fund":
                sign_calls["fund"] += 1
        if action == "fund":
            self._process.kill()
            self._process.wait(5)
            fund_hit.set()
            assert entered_record.wait(TIMEOUT), "reader did not enter _record while job was paying"
        return real_sign(self, tx)

    def record_wrapped(order_id):
        if threading.current_thread() is reader_thread and order_id == order_id_box[0]:
            entered_record.set()
            assert job_failed.wait(TIMEOUT), "writer did not unlink record and mark job failed in time"
        return real_record(order_id)

    one.hall.jobs = _WatchingJobs(real_jobs, order_id_box, "failed", job_failed)
    try:
        with monkeypatch.context() as change:
            change.setattr(WalletAccount, "sign_transaction", sign_wrapped)
            change.setattr(one.hall, "_record", record_wrapped)

            pending = one.begin(ONE)
            order_id_box[0] = pending["order"]
            one.said("POST", "wallet/decide", {"id": pending["id"], "mark": pending["mark"], "agreed": True})
            assert fund_hit.wait(TIMEOUT), "writer never reached fund signing"

            reader_thread = threading.Thread(
                target=_run_reader,
                args=(one.hall, order_id_box[0], result_box, error_box),
                name="order-norecord-reader",
            )
            reader_thread.start()
            assert job_failed.wait(TIMEOUT), "writer did not finish transitioning job to failed"
            reader_thread.join(TIMEOUT)
            assert not reader_thread.is_alive(), "reader thread hung"
    finally:
        fund_hit.set()
        entered_record.set()
        job_failed.set()
        if reader_thread is not None and reader_thread.is_alive():
            reader_thread.join(5)
        real_jobs.update(one.hall.jobs)
        one.hall.jobs = real_jobs

    assert not error_box, f"reader raised unexpectedly: {error_box!r}"
    assert len(result_box) == 1
    concurrent = result_box[0]
    assert concurrent["state"] == "unpaid"
    assert concurrent["phase"] == "paying", (
        f"no_record branch re-read newer job instead of initial snapshot: phase={concurrent['phase']!r}"
    )
    assert concurrent["payment"]["final"] is False
    assert concurrent["payment"]["next"] == "wait"

    calls_before_requery = dict(sign_calls)
    _assert_converged_unpaid(one, calls_before_requery)
    with monkeypatch.context() as change:
        change.setattr(WalletAccount, "sign_transaction", sign_wrapped)
        second = one.said("GET", f"orders/{one.order}")
    assert second["phase"] == "failed"
    assert _payment_tuple(second) == ("authorised_unpaid", None, one.cap, "0")
    assert sign_calls == calls_before_requery
    assert sign_calls["fund"] == 1


@FIXED
def test_possibly_sent_payment_stays_unknown_and_blocks_repay(purse, kind, silent):  # noqa: F811
    """Counter-example: when `fund` has been sent to an unmined mempool, the
    record keeps `payment_sent=True`, `Hall.order()` must keep reporting
    `('unknown', 'payment', cap, None)` even across the `paying -> failed`
    transition, and new orders must remain blocked with no auto-repayment.
    """
    one = purse(kind)
    sent = lambda: count(one.chain, one.who, "pending")
    order_id_box = [None]
    entered_record = threading.Event()
    job_failed = threading.Event()
    result_box, error_box = [], []

    real_record = one.hall._record
    real_jobs = one.hall.jobs
    reader_thread = None

    def record_wrapped(order_id):
        found = real_record(order_id)
        if threading.current_thread() is reader_thread and order_id == order_id_box[0]:
            if found[0].payment_sent is True:
                entered_record.set()
                assert job_failed.wait(TIMEOUT), "writer did not transition job to failed while fund unmined"
        return found

    with silent(one.chain):
        one.hall.jobs = _WatchingJobs(real_jobs, order_id_box, "failed", job_failed)
        try:
            one.hall._record = record_wrapped
            one.yes(ONE)
            order_id_box[0] = one.order
            until(lambda: sent() == 1)
            mine(one.chain)
            until(lambda: sent() == 2)

            reader_thread = threading.Thread(
                target=_run_reader,
                args=(one.hall, order_id_box[0], result_box, error_box),
                name="order-unknown-reader",
            )
            reader_thread.start()
            assert entered_record.wait(TIMEOUT), "reader did not read payment_sent=True while fund pending"
            assert job_failed.wait(TIMEOUT), "writer did not transition job to failed"
            reader_thread.join(TIMEOUT)
            assert not reader_thread.is_alive(), "reader thread hung"
        finally:
            entered_record.set()
            job_failed.set()
            if reader_thread is not None and reader_thread.is_alive():
                reader_thread.join(5)
            one.hall._record = real_record
            real_jobs.update(one.hall.jobs)
            one.hall.jobs = real_jobs

        assert not error_box, f"reader raised unexpectedly: {error_box!r}"
        assert len(result_box) == 1
        concurrent = result_box[0]
        assert _payment_tuple(concurrent) == ("unknown", "payment", one.cap, None)
        assert concurrent["payment"]["final"] is False
        assert concurrent["payment"]["next"] in ("wait", "look")

        # After the writer finishes, repeated reads stay unknown (never unpaid).
        for _ in range(2):
            after = one.said("GET", f"orders/{one.order}")
            assert _payment_tuple(after) == ("unknown", "payment", one.cap, None)
            assert after["payment"]["final"] is False
            assert after["payment"]["next"] == "look"

        # New order attempts are blocked; no second payment is sent.
        assert one.press(TWO, 409, prompt="another question")["order"] == one.order
        refused = one.said("POST", "quotes", {"listing": one.row["node"], "revision": 1, "budget": str(PRICE)}, 409)
        assert refused["order"] == one.order
        assert sent() == 2 and one.funded() == 0

    with suppress(OSError, ValueError):
        one.said("POST", f"orders/{one.order}/fetch", {})
    until(lambda: one.chain.order(one.order).state == "Delivered")
    assert one.funded() == 1 and count(one.chain, one.who) == 2
