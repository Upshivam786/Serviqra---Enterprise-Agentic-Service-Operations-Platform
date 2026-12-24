"""The background worker (Phase 3, slice 6).

Real commits on separate connections, as in test_refunds: what matters is what is
left in the database, whoever stops wherever.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import timedelta
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from app import worker as worker_module
from app.db import build_engine, is_database_away
from app.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
    Case,
    CaseCategory,
    CaseEvent,
    CaseStatus,
    Order,
    OrderStatus,
)
from app.repositories import cases as case_repository
from app.services import approvals as approval_service
from app.services import case_assignment, refunds
from app.services.approvals import ApprovalView
from app.services.errors import AlreadyDecidedError
from app.services.payment_provider import ProviderRefusedError
from app.worker import Worker, is_healthy
from tests.integration import test_approval_decisions as decisions
from tests.integration import test_approvals as base
from tests.integration import test_refunds as running
from tests.integration.test_approval_decisions import NOTE, approve, reject, withdraw
from tests.integration.test_approvals import APPROVALS, CASES, REASON, audited, committed
from tests.integration.test_case_assignment import run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_case_notes import do, run_in_order
from tests.integration.test_refunds import (
    CrashError,
    Provider,
    assert_refunded_once,
    assert_unresolved,
    in_session,
    make_due,
    state,
)
from tests.unit.test_approval_policy import RULES

A, S = ApprovalStatus, CaseStatus
MOMENT = timedelta(microseconds=1)
MINUTES = (1, 5, 15, 60)

# Fixtures shared with the earlier slices.
case, propose, read = base.case, base.propose, base.read
working, pending = base.working, base.pending
decide, second_manager = decisions.decide, decisions.second_manager
approved, break_writes = running.approved, running.break_writes


@pytest.fixture
def make_worker(engine, tmp_path):
    def make(provider=None, *, rules=RULES, engine=engine, poll_seconds=0.01):
        return Worker(
            sessionmaker(engine, expire_on_commit=False),
            rules,
            provider or Provider(engine),
            poll_seconds=poll_seconds,
            stop=threading.Event(),
            heartbeat=tmp_path / "heartbeat",
        )

    return make


@pytest.fixture
def at(monkeypatch):
    """Set the database clock as the services and the worker read it."""

    def set_clock(moment):
        monkeypatch.setattr(case_repository, "clock", lambda _: moment)

    return set_clock


def stored(engine, live):
    with Session(engine) as session:
        return session.get_one(ApprovalRequest, live.request.id)


def records(engine, action):
    with Session(engine) as session:
        return session.scalars(select(AuditEvent).where(AuditEvent.action == action)).all()


# --- Deadlines ------------------------------------------------------------------


@pytest.mark.parametrize("offset", [-MOMENT, timedelta(0), MOMENT])
def test_a_request_expires_exactly_on_time(engine, pending, make_worker, at, offset):
    version = pending.version
    at(pending.request.expires_at + offset)
    make_worker().run_once()
    now = state(engine, pending)
    if offset < timedelta(0):
        assert (now.status, now.case, now.version) == ("pending", S.WAITING_FOR_APPROVAL, version)
        return
    assert (now.status, now.finished) == ("expired", True)
    assert (now.case, now.version) == (S.IN_PROGRESS, version + 1)  # D25
    assert (now.refunded, now.payments) == (False, 0)
    (record,) = records(engine, "approval.expired")
    assert record.actor_user_id is None and record.details["status"] == "expired"
    with Session(engine) as session:
        events = session.scalars(
            select(CaseEvent).where(CaseEvent.case_id == pending.case.id).order_by(CaseEvent.seq)
        ).all()
        finished = [e for e in events if e.event_type == "approval_finished"]
        assert [(e.actor_user_id, e.visibility) for e in finished] == [(None, "internal")]
        moved = [e for e in events if e.to_status is S.IN_PROGRESS]
        assert moved[-1].actor_user_id is None
    # Only once.
    make_worker().run_once()
    assert state(engine, pending) == now and audited(engine, "approval.expired") == 1


def test_an_escalated_case_stays_escalated_when_its_request_expires(
    engine, pending, make_worker, at
):
    user, operation, args, kwargs = base.case_changes(pending)["escalate"]
    in_own_session(engine, user, operation, *args, **kwargs)()
    at(pending.request.expires_at)
    make_worker().run_once()
    now = state(engine, pending)
    assert (now.status, now.case) == ("expired", S.ESCALATED)


@pytest.mark.parametrize("offset", [-MOMENT, timedelta(0), MOMENT])
def test_a_request_becomes_overdue_exactly_on_time_and_once(
    engine, pending, make_worker, at, offset
):
    moment = pending.request.overdue_after + offset
    at(moment)
    make_worker().run_once()
    before = state(engine, pending)
    assert (before.status, before.case) == ("pending", S.WAITING_FOR_APPROVAL)
    assert before.version == pending.version
    if offset < timedelta(0):
        assert stored(engine, pending).overdue_recorded_at is None
        assert audited(engine, "approval.overdue") == 0
        return
    at(moment + timedelta(hours=1))
    make_worker().run_once()
    assert stored(engine, pending).overdue_recorded_at == moment
    (record,) = records(engine, "approval.overdue")
    assert (record.actor_user_id, record.details["status"]) == (None, "pending")


def test_a_request_found_late_only_expires(engine, pending, make_worker, at):
    """After a long outage nobody needs to be told that it was overdue as well."""
    at(pending.request.expires_at)
    make_worker().run_once()
    assert audited(engine, "approval.overdue") == 0


# --- Approved, but not started --------------------------------------------------


@pytest.mark.parametrize("offset", [-MOMENT, timedelta(0), MOMENT])
def test_an_approved_request_starts_until_its_deadline(engine, approved, make_worker, at, offset):
    at(stored(engine, approved).start_by + offset)
    provider = Provider(engine)
    make_worker(provider).run_once()
    if offset < timedelta(0):
        assert_refunded_once(engine, approved)
        return
    now = state(engine, approved)
    assert (now.status, now.case, now.payments) == ("expired", S.IN_PROGRESS, 0)
    assert provider.calls == []


def test_a_request_that_no_longer_holds_fails(engine, approved, make_worker):  # D28, D29
    with Session(engine) as session:
        decisions.demoted(session, session.get_one(type(approved.manager), approved.manager.id))
        session.commit()
    provider = Provider(engine)
    make_worker(provider).run_once()
    now = state(engine, approved)
    assert (now.status, now.failure_code) == ("failed", "approver_not_eligible")
    assert (now.case, now.payments, provider.calls) == (S.IN_PROGRESS, 0, [])


# --- Retries --------------------------------------------------------------------


def test_unknown_results_are_retried_until_no_attempts_are_left(
    engine, approved, make_worker, at, caplog
):
    provider = Provider(engine, before=TimeoutError("slow"))
    worker = make_worker(provider)
    moment = stored(engine, approved).decided_at
    at(moment)
    for attempt, minutes in enumerate(MINUTES, start=1):
        worker.run_once()
        request = stored(engine, approved)
        assert (request.attempts, len(provider.calls)) == (attempt, attempt)
        assert request.next_attempt_at == moment + timedelta(minutes=minutes)
        at(request.next_attempt_at - MOMENT)  # not yet
        worker.run_once()
        assert len(provider.calls) == attempt
        moment = request.next_attempt_at
        at(moment)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert audited(engine, "approval.needs_attention") == 0
    worker.run_once()

    # The fifth and last attempt: never failed, and nobody else can end it.
    now = assert_unresolved(engine, approved, attempts=5)
    assert len({call[0] for call in provider.calls}) == 1  # always the same key
    assert now.next_attempt_at == moment + timedelta(hours=1)
    (record,) = records(engine, "approval.needs_attention")
    assert (record.actor_user_id, record.details["attempt"]) == (None, 5)
    (error,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert "needs attention" in error.message
    assert error.approval_id == str(approved.request.id)
    assert [r.details["attempt"] for r in records(engine, "approval.execution_started")] == [
        1,
        2,
        3,
        4,
        5,
    ]

    # From now on the provider is only asked, once an hour, and never told to pay.
    provider.before = None
    at(now.next_attempt_at - MOMENT)
    worker.run_once()
    assert provider.lookups == []
    at(now.next_attempt_at)
    worker.run_once()
    assert (len(provider.lookups), len(provider.calls)) == (1, 5)
    assert state(engine, approved).status == "executing"
    assert audited(engine, "approval.needs_attention") == 1
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 2


def exhausted(engine, live, make_worker, *, after=None, before=None):
    """Use up every attempt; `after` means that the refund was in fact made."""
    worker = make_worker(Provider(engine, before=before, after=after))
    for _ in range(5):
        make_due(engine, live)
        worker.run_once()
    assert state(engine, live).attempts == 5


def test_a_refund_found_by_a_later_check_is_recorded(engine, approved, make_worker):
    exhausted(engine, approved, make_worker, after=TimeoutError())
    assert assert_unresolved(engine, approved, attempts=5).payments == 1
    make_due(engine, approved)
    provider = Provider(engine)
    make_worker(provider).run_once()
    assert_refunded_once(engine, approved)
    assert provider.calls == []


def test_a_check_that_fails_changes_nothing(engine, approved, make_worker, caplog):
    exhausted(engine, approved, make_worker, after=TimeoutError())
    make_due(engine, approved)
    provider = Provider(engine)

    def unavailable(_key):
        raise ConnectionError

    provider.find = unavailable
    caplog.clear()
    make_worker(provider).run_once()
    assert_unresolved(engine, approved, attempts=5)
    (error,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert error.error_type == "ConnectionError"


def test_more_attempts_can_be_allowed_later(engine, approved, make_worker):
    """The way out when the provider was away for longer than every retry."""
    exhausted(engine, approved, make_worker, before=TimeoutError())
    make_due(engine, approved)
    more = decisions.replace(
        RULES, max_attempts=6, retry_delays=(*RULES.retry_delays, timedelta(hours=2))
    )
    make_worker(rules=more).run_once()
    assert_refunded_once(engine, approved)


def test_a_refusal_after_unknown_results_is_final(engine, approved, make_worker):
    make_worker(Provider(engine, before=TimeoutError())).run_once()
    make_due(engine, approved)
    make_worker(Provider(engine, before=ProviderRefusedError())).run_once()
    now = state(engine, approved)
    assert (now.status, now.failure_code, now.attempts) == ("failed", "provider_refused", 2)
    assert (now.case, now.refunded) == (S.IN_PROGRESS, False)


class Refusing(Provider):
    """Refuses, and says so again when asked."""

    def find(self, key):
        super().find(key)
        raise ProviderRefusedError


def last_attempt(engine, live):
    with engine.begin() as connection:
        connection.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.id == live.request.id)
            .values(status=A.EXECUTING, attempts=4, next_attempt_at=func.now())
        )


def assert_refused(engine, live):
    now = state(engine, live)
    assert (now.status, now.failure_code) == ("failed", "provider_refused")
    assert (now.case, now.refunded, now.payments) == (S.IN_PROGRESS, False, 0)


def test_a_refusal_of_the_last_attempt_that_could_not_be_saved(
    engine, approved, make_worker, monkeypatch
):
    """The case is locked for too long. The next check hears of the refusal again."""
    last_attempt(engine, approved)
    provider = Refusing(engine)
    worker = make_worker(provider)
    with monkeypatch.context() as patch, engine.connect() as blocker:
        patch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)

        def refuse():
            blocker.execute(select(Case.id).where(Case.id == approved.case.id).with_for_update())
            raise ProviderRefusedError

        provider.before = refuse
        worker.run_once()
        blocker.rollback()
    assert_unresolved(engine, approved, attempts=5)
    make_due(engine, approved)
    make_worker(provider).run_once()
    assert_refused(engine, approved)


def test_a_refusal_of_the_last_attempt_after_its_claim_ended(engine, approved, make_worker):
    """Another worker has flagged the refund meanwhile, but started nothing newer."""
    last_attempt(engine, approved)

    def refuse_late():
        make_due(engine, approved)
        make_worker().run_once()
        assert_unresolved(engine, approved, attempts=5)
        raise ProviderRefusedError

    make_worker(Provider(engine, before=refuse_late)).run_once()
    assert_refused(engine, approved)


def test_lowering_the_maximum_flags_a_waiting_refund_once(engine, approved, make_worker):
    make_worker(Provider(engine, before=TimeoutError())).run_once()
    fewer = decisions.replace(RULES, max_attempts=1)
    for _ in range(2):
        make_due(engine, approved)
        make_worker(rules=fewer).run_once()
    assert state(engine, approved).status == "executing"
    assert audited(engine, "approval.needs_attention") == 1


# --- Crashes, and claims that ended ---------------------------------------------


@pytest.mark.parametrize("offset", [-MOMENT, timedelta(0), MOMENT])
@pytest.mark.parametrize("paid", [False, True])
def test_a_crashed_attempt_is_taken_over_when_its_claim_ends(
    engine, approved, make_worker, at, paid, offset
):
    crash = Provider(engine, **{"after" if paid else "before": CrashError()})
    with pytest.raises(CrashError):
        make_worker(crash).run_once()
    assert assert_unresolved(engine, approved).payments == int(paid)
    at(stored(engine, approved).claimed_until + offset)
    provider = Provider(engine)
    make_worker(provider).run_once()
    if offset < timedelta(0):
        assert provider.calls == [] and state(engine, approved).status == "executing"
    else:
        assert_refunded_once(engine, approved)


def test_a_crash_before_the_result_is_saved(engine, approved, make_worker, monkeypatch):
    def crash(*_args):
        raise CrashError

    with monkeypatch.context() as patch:
        patch.setattr(refunds, "_save_success", crash)
        with pytest.raises(CrashError):
            make_worker().run_once()
    assert assert_unresolved(engine, approved).payments == 1
    make_due(engine, approved)
    make_worker().run_once()
    assert_refunded_once(engine, approved)


def test_a_crash_in_the_last_attempt_is_checked_and_flagged(engine, approved, make_worker, caplog):
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE approval_requests SET status = 'executing', attempts = 5, "
                "claimed_until = now() WHERE id = :id"
            ),
            {"id": approved.request.id},
        )
    provider = Provider(engine)
    make_worker(provider).run_once()
    assert provider.calls == [] and len(provider.lookups) == 1
    assert_unresolved(engine, approved, attempts=5)
    assert audited(engine, "approval.needs_attention") == 1
    assert "needs attention" in caplog.text


def late(engine, live, outcome):
    """An attempt that was taken over reports `outcome` while the next one is running."""
    first = in_session(engine, refunds.start_refund, RULES, live.request.id)
    make_due(engine, live)

    def report():
        old = Provider(engine, before=outcome)
        in_session(engine, refunds.attempt_refund, RULES, old, first)
        report.state = state(engine, live)

    return report


@pytest.mark.parametrize("outcome", [ProviderRefusedError(), TimeoutError()])
def test_a_late_result_of_an_old_claim_changes_nothing(engine, approved, make_worker, outcome):
    report = late(engine, approved, outcome)
    make_worker(Provider(engine, before=report)).run_once()
    seen = report.state
    assert (seen.status, seen.attempts) == ("executing", 2)
    assert seen.claimed_until is not None and seen.next_attempt_at is None
    assert_refunded_once(engine, approved)


@pytest.mark.parametrize("outcome", [ProviderRefusedError(), TimeoutError(), None])
def test_a_result_after_the_request_was_finished_changes_nothing(
    engine, approved, make_worker, outcome
):
    report = late(engine, approved, outcome)
    make_worker().run_once()
    finished = state(engine, approved)
    report()
    assert state(engine, approved) == finished
    assert_refunded_once(engine, approved)


def test_a_late_success_is_the_truth_and_is_recorded_once(engine, approved, make_worker):
    """The key belongs to this refund, so the running attempt gets the same answer."""
    report = late(engine, approved, None)
    make_worker(Provider(engine, before=report)).run_once()
    assert report.state.status == "executed"
    assert_refunded_once(engine, approved)


def test_a_success_after_a_final_refusal_is_reported(engine, approved, make_worker, caplog):
    """It breaks the provider's word, so a person has to look."""
    report = late(engine, approved, None)
    make_worker(Provider(engine, before=ProviderRefusedError())).run_once()
    report()
    assert state(engine, approved).status == "failed"
    assert "refund made for a request that had ended" in caplog.text


# --- Several workers, and workers against people --------------------------------


def both(engine, make_worker, monkeypatch, first, second):
    """Both workers have found the same requests before either handles one."""
    found = threading.Barrier(2, timeout=10)
    handle = Worker._handle
    waited = threading.local()

    def wait_then_handle(self, job, request_id):
        if not getattr(waited, "done", False):
            waited.done = True
            found.wait()
        handle(self, job, request_id)

    monkeypatch.setattr(Worker, "_handle", wait_then_handle)
    assert run_together(make_worker(first).run_once, make_worker(second).run_once) == [False] * 2


def test_two_workers_expire_a_request_once(engine, pending, make_worker, at, monkeypatch):
    at(pending.request.expires_at)
    both(engine, make_worker, monkeypatch, None, None)
    row, requests, _ = committed(engine, pending.case.id)
    assert (row, requests) == ((S.IN_PROGRESS, pending.version + 1), ["expired"])
    assert audited(engine, "approval.expired") == 1


def test_two_workers_mark_a_request_overdue_once(engine, pending, make_worker, at, monkeypatch):
    at(pending.request.overdue_after)
    both(engine, make_worker, monkeypatch, None, None)
    assert audited(engine, "approval.overdue") == 1


@pytest.mark.parametrize("crashed", [False, True])
def test_two_workers_run_a_refund_once(engine, approved, make_worker, monkeypatch, crashed):
    if crashed:
        in_session(engine, refunds.start_refund, RULES, approved.request.id)
        make_due(engine, approved)
    first, second = Provider(engine), Provider(engine)
    both(engine, make_worker, monkeypatch, first, second)
    assert len(first.calls + second.calls) == 1
    assert_refunded_once(engine, approved)
    assert state(engine, approved).attempts == 1 + crashed


def test_two_workers_check_an_exhausted_refund_once(engine, approved, make_worker, monkeypatch):
    exhausted(engine, approved, make_worker, before=TimeoutError())
    make_due(engine, approved)
    first, second = Provider(engine), Provider(engine)
    both(engine, make_worker, monkeypatch, first, second)
    assert len(first.lookups + second.lookups) == 1


@pytest.fixture
def timed(monkeypatch):
    """Give each of two operations a database clock of its own."""
    monkeypatch.setattr(case_repository, "clock", lambda session: session.info["now"])

    def wrap(moment, action):
        user, operation, args, kwargs = action

        def at_moment(session, *args, **kwargs):
            session.info["now"] = moment
            return operation(session, *args, **kwargs)

        return user, at_moment, args, kwargs

    return wrap


def expire(live):
    def run(session, _caller):
        return approval_service.expire_request(session, live.request.id)

    return do(live.manager, run)


@pytest.mark.parametrize("person", [approve, reject, withdraw])
def test_a_decision_loses_against_a_simultaneous_expiry(engine, pending, timed, person):
    """The person was in time and saw a pending request, but the worker held the lock."""
    deadline = pending.request.expires_at
    expired, refused = run_in_order(
        engine,
        timed(deadline, expire(pending)),
        timed(deadline - MOMENT, person(pending.manager, pending)),
    )
    assert expired is True and isinstance(refused, AlreadyDecidedError)
    row, requests, _ = committed(engine, pending.case.id)
    assert (row, requests) == ((S.IN_PROGRESS, pending.version + 1), ["expired"])


@pytest.mark.parametrize("person", [approve, reject, withdraw])
def test_an_expiry_loses_against_a_simultaneous_decision(engine, pending, timed, person):
    deadline = pending.request.expires_at
    decided, expired = run_in_order(
        engine,
        timed(deadline - MOMENT, person(pending.manager, pending)),
        timed(deadline, expire(pending)),
    )
    assert isinstance(decided, ApprovalView) and expired is False
    row, requests, _ = committed(engine, pending.case.id)
    assert requests == [decisions.ENDINGS[person]]
    assert row[0] is (S.WAITING_FOR_APPROVAL if person is approve else S.IN_PROGRESS)
    assert audited(engine, "approval.expired") == 0


def test_a_worker_and_the_approving_request_refund_once(engine, pending, make_worker):
    """The worker finds the approved request before the approving request starts it."""
    worker_provider, own = Provider(engine), Provider(engine)
    start = refunds.start_refund

    def worker_first(session, rules, request_id):
        refunds.start_refund = start
        make_worker(worker_provider).run_once()
        return start(session, rules, request_id)

    refunds.start_refund = worker_first
    try:
        view = running.approve(engine, pending, own)
    finally:
        refunds.start_refund = start
    assert view.request.status is A.EXECUTED
    assert (len(worker_provider.calls), own.calls) == (1, [])
    assert_refunded_once(engine, pending)


# --- One bad request, batches ---------------------------------------------------


@pytest.fixture
def many(engine, pending):
    """The live request and two more, all pending, in the order they are picked up."""
    with Session(engine, expire_on_commit=False) as session:
        requests = [session.get_one(ApprovalRequest, pending.request.id)]
        for number in (1, 2):
            order = Order(
                order_number=f"ORD-MANY-{number}",
                customer_id=pending.case.customer_id,
                status=OrderStatus.DELAYED,
                category="Books",
                amount=requests[0].amount,
                currency="INR",
            )
            session.add(order)
            session.flush()
            case = Case(
                customer_id=pending.case.customer_id,
                order_id=order.id,
                created_by_user_id=pending.customer.id,
                team_id=pending.team.id,
                subject="Parcel",
                description="Late",
                category=CaseCategory.ORDERS_DELIVERY,
                status=S.WAITING_FOR_APPROVAL,
            )
            session.add(case)
            session.flush()
            later = timedelta(seconds=number)
            first = requests[0]
            request = ApprovalRequest(
                action_type=first.action_type,
                action_payload=first.action_payload,
                case_id=case.id,
                order_id=order.id,
                amount=order.amount,
                currency="INR",
                reason=REASON,
                outside_window=False,
                requested_by_user_id=first.requested_by_user_id,
                created_at=first.created_at + later,
                overdue_after=first.overdue_after + later,
                expires_at=first.expires_at + later,
            )
            session.add(request)
            requests.append(request)
        session.commit()
    return requests


def statuses(engine, requests):
    with Session(engine) as session:
        return [session.get_one(ApprovalRequest, r.id).status.value for r in requests]


@pytest.mark.parametrize("batch_size", [1, 20])
def test_one_bad_request_does_not_stop_the_others(
    engine, many, make_worker, at, monkeypatch, caplog, batch_size
):
    """Even if a batch holds only the bad one: it is skipped for a while."""
    monkeypatch.setattr(worker_module, "BATCH_SIZE", batch_size)
    at(many[-1].expires_at)
    bad, finish = many[0].id, approval_service.finish

    def broken(session, request, *args, **kwargs):
        if request.id == bad:
            raise ValueError(NOTE)
        finish(session, request, *args, **kwargs)

    monkeypatch.setattr(approval_service, "finish", broken)
    worker = make_worker()
    for _ in range(3):
        worker.run_once()
    assert statuses(engine, many) == ["pending", "expired", "expired"]
    (error,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert (error.message, error.approval_id) == ("worker job failed", str(bad))
    assert (error.job, error.error_type) == ("expire", "ValueError")
    assert NOTE not in caplog.text  # the type only

    # It is tried again later.
    monkeypatch.setattr(approval_service, "finish", finish)
    worker.run_once()
    assert statuses(engine, many)[0] == "pending"
    later = time.monotonic() + worker_module.SKIP_SECONDS + 1
    monkeypatch.setattr(worker_module.time, "monotonic", lambda: later)
    worker.run_once()
    assert statuses(engine, many) == ["expired"] * 3


def test_batches_are_small_and_a_full_one_is_followed_at_once(
    engine, many, make_worker, at, monkeypatch
):
    monkeypatch.setattr(worker_module, "BATCH_SIZE", 2)
    at(many[-1].expires_at)
    worker = make_worker()
    assert worker.run_once() is True
    assert statuses(engine, many) == ["expired", "expired", "pending"]
    assert worker.run_once() is False
    assert statuses(engine, many) == ["expired"] * 3


def test_a_locked_case_does_not_stop_the_others(engine, many, make_worker, at, monkeypatch):
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    at(many[-1].expires_at)
    with engine.connect() as blocker:
        blocker.execute(select(Case.id).where(Case.id == many[0].case_id).with_for_update())
        make_worker().run_once()
        blocker.rollback()
    assert statuses(engine, many) == ["pending", "expired", "expired"]


@pytest.mark.parametrize("table", ["approval_requests", "cases", "case_events", "audit_events"])
def test_expiring_saves_everything_or_nothing(
    engine, pending, make_worker, at, break_writes, table
):
    at(pending.request.expires_at)
    before = committed(engine, pending.case.id)
    break_writes.table(table)
    make_worker().run_once()
    assert committed(engine, pending.case.id) == before
    assert audited(engine, "approval.expired") == 0
    break_writes.repair()
    make_worker().run_once()
    assert state(engine, pending).status == "expired"


def test_nothing_is_locked_while_the_provider_is_called(engine, approved, make_worker):
    in_session(engine, refunds.start_refund, RULES, approved.request.id)
    make_due(engine, approved)
    seen = []

    def look():
        with engine.connect() as other:
            for model, row_id in (
                (Case, approved.case.id),
                (ApprovalRequest, approved.request.id),
                (Order, approved.order.id),
            ):
                query = select(model.id).where(model.id == row_id).with_for_update(nowait=True)
                seen.append(other.scalar(query) == row_id)
            idle = "SELECT count(*) FROM pg_stat_activity WHERE state LIKE 'idle in transaction%'"
            seen.append(other.scalar(text(idle)))
            other.rollback()

    make_worker(Provider(engine, before=look)).run_once()
    assert seen == [True, True, True, 0]
    assert_refunded_once(engine, approved)


# --- Stopping, restarts and health ----------------------------------------------


def until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it never happened"
        time.sleep(0.02)


def test_stopping_finishes_the_current_request_and_takes_no_other(engine, many, make_worker, at):
    at(many[-1].expires_at)
    worker = make_worker()
    handle = worker._handle

    def stop_then_handle(job, request_id):
        worker._stop.set()
        handle(job, request_id)

    worker._handle = stop_then_handle
    worker.run()  # returns
    assert statuses(engine, many) == ["expired", "pending", "pending"]


def test_a_worker_survives_a_database_restart(settings, engine, approved, make_worker, caplog):
    """Every connection is cut, and new ones are refused for a while."""
    own_engine = build_engine(settings)
    worker = make_worker(engine=own_engine, provider=Provider(engine))
    refused = threading.Event()
    refused.set()

    @event.listens_for(own_engine, "do_connect")
    def refuse(*_args):
        if refused.is_set():
            raise psycopg.OperationalError("connection refused")

    thread = threading.Thread(target=worker.run)
    thread.start()
    try:
        until(lambda: "worker cycle failed" in caplog.text)
        assert not worker._heartbeat.exists()  # unhealthy while the database is away
        assert worker._skip_until == {}  # and no request is blamed for it
        refused.clear()
        until(lambda: state(engine, approved).status == "executed")
        with engine.begin() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()"
                )
            )
        beat = worker._heartbeat.stat().st_mtime_ns
        until(lambda: worker._heartbeat.stat().st_mtime_ns > beat)
        assert thread.is_alive()
    finally:
        worker._stop.set()
        thread.join(timeout=10)
        own_engine.dispose()
    assert not thread.is_alive()
    assert_refunded_once(engine, approved)


def test_a_connection_lost_while_handling_a_request(settings, engine, pending, make_worker, at):
    """The cycle ends, and the request is not skipped afterwards."""
    at(pending.request.expires_at)
    own_engine = build_engine(settings)
    worker = make_worker(engine=own_engine)
    lock = approval_service.approval_repository.lock

    def cut(session, request_id):
        approval_service.approval_repository.lock = lock
        pid = session.scalar(select(func.pg_backend_pid()))
        with engine.begin() as other:
            other.execute(select(func.pg_terminate_backend(pid)))
        return lock(session, request_id)

    approval_service.approval_repository.lock = cut
    try:
        with pytest.raises(Exception) as error:
            worker.run_once()
        assert is_database_away(error.value)
        assert worker._skip_until == {}
        assert state(engine, pending).status == "pending"
        worker.run_once()
        assert state(engine, pending).status == "expired"
    finally:
        approval_service.approval_repository.lock = lock
        own_engine.dispose()


def test_health(tmp_path):
    heartbeat = tmp_path / "heartbeat"
    assert not is_healthy(10, heartbeat)
    heartbeat.touch()
    assert is_healthy(10, heartbeat)
    for age, healthy in ((60, True), (75, False)):
        os.utime(heartbeat, (time.time() - age,) * 2)
        assert is_healthy(10, heartbeat) is healthy


def test_the_command_runs_reports_its_health_and_stops_cleanly(
    settings, engine, approved, tmp_path
):
    """The real process, as Compose starts and stops it."""
    environment = {
        "PATH": os.environ["PATH"],
        "TMPDIR": str(tmp_path),
        "WORKER_POLL_SECONDS": "1",
        "POSTGRES_HOST": settings.postgres_host,
        "POSTGRES_PORT": str(settings.postgres_port),
        "POSTGRES_DB": settings.postgres_db,
        "POSTGRES_USER": settings.postgres_user,
        "POSTGRES_PASSWORD": settings.postgres_password.get_secret_value(),
        "JWT_SECRET_KEY": settings.jwt_secret_key.get_secret_value(),
    }

    def command(name):
        return [sys.executable, "-m", "app.cli", name]

    def health():
        run = subprocess.run(command("worker-health"), env=environment, capture_output=True)  # noqa: S603
        return run.returncode

    assert health() == 1
    process = subprocess.Popen(  # noqa: S603
        command("worker"), env=environment, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    try:
        until(lambda: state(engine, approved).status == "executed", seconds=20)
        until((tmp_path / "serviqra-worker-heartbeat").exists)
        assert health() == 0
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
    finally:
        process.kill()
    assert process.returncode == 0
    lines = [json.loads(line) for line in output.decode().splitlines()]
    assert lines[0]["message"] == "worker started" and lines[-1]["message"] == "worker stopped"
    assert_refunded_once(engine, approved)
    for private in (NOTE, REASON, "@example.com"):
        assert private not in output.decode()


# --- What staff and customers see -----------------------------------------------


@pytest.fixture
def flagged(session, world, case, propose, decide, client):
    """A refund with no attempts left, in the rolled-back test database."""

    class Unknown:
        def refund(self, *_args):
            raise TimeoutError

        def find(self, _key):
            return None

    client.app.state.payment_provider = Unknown()
    request_id = propose("agent", case).json()["id"]
    answer = decide("manager", "approve", request_id).json()
    assert (answer["status"], answer["attempts"]) == ("executing", 1)
    assert answer["needs_attention"] is False
    for _ in range(4):
        session.execute(text("UPDATE approval_requests SET next_attempt_at = now()"))
        session.commit()
        session.expire_all()
        refunds.continue_refund(session, RULES, Unknown(), UUID(request_id))
    return request_id


def test_staff_see_a_refund_that_needs_attention_first(session, world, shop, flagged, read):
    # An overdue request on another case, and newer, comes second.
    other = world.cases["b_teammate"]
    other.order_id = shop.b.order.id
    overdue = base.old_request(session, other, world.users["agent"], age=timedelta(hours=30))
    session.commit()
    for name in ("manager", "administrator", "auditor", "agent"):
        body = read(name, f"/{flagged}").json()
        assert (body["status"], body["attempts"], body["needs_attention"]) == ("executing", 5, True)
        assert read(name).json()["items"][0]["id"] == flagged
    ids = [item["id"] for item in read("manager").json()["items"]]
    assert ids == [flagged, str(overdue.id)]


def test_customers_only_see_that_their_case_is_waiting(client, world, auth, case, flagged):
    owner = auth(world.users["customer_a"])
    for path in (f"{CASES}/{case.id}", CASES, f"/api/v1/orders/{case.order_id}"):
        response = client.get(path, headers=owner)
        assert response.status_code == 200
        for hidden in (flagged, "attention", "attempt", "executing", "simulated"):
            assert hidden not in response.text
    assert client.get(f"{APPROVALS}/{flagged}", headers=owner).status_code == 403
