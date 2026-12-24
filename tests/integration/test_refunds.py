"""Running an approved refund with the simulated provider (Phase 3, slice 5).

Most tests use real commits on separate connections, because what matters is
what is left in the database when something stops halfway.
"""

import threading
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
    Case,
    CaseEvent,
    CaseStatus,
    Order,
    OrderStatus,
    SimulatedRefund,
    User,
)
from app.repositories import cases as case_repository
from app.services import approvals as approval_service
from app.services import case_assignment, refunds
from app.services.approvals import ApprovalView, approve_request, cancel_request, reject_request
from app.services.case_lifecycle import change_status
from app.services.errors import (
    AlreadyDecidedError,
    ApprovalOpenError,
    ConcurrentUpdateError,
    InvalidTransitionError,
)
from app.services.payment_provider import ProviderRefusedError, SimulatedPaymentProvider
from tests.integration import test_approval_decisions as decisions
from tests.integration import test_approvals as base
from tests.integration.test_approval_decisions import NOTE
from tests.integration.test_approvals import (
    APPROVAL_FIELDS,
    APPROVALS,
    CASES,
    REASON,
    audited,
    case_changes,
    committed,
    history,
    proposal,
)
from tests.integration.test_case_api import CUSTOMER_CASE_FIELDS, CUSTOMER_EVENT_FIELDS
from tests.integration.test_case_assignment import run_together
from tests.integration.test_case_lifecycle import hold_until_all_have_read, in_own_session
from tests.unit.test_approval_policy import RULES

A, S = ApprovalStatus, CaseStatus
ORDER_FIELDS = {
    "id",
    "order_number",
    "customer_id",
    "status",
    "category",
    "amount",
    "currency",
    "delivered_at",
    "refunded",
}

# Fixtures shared with the earlier slices.
case, propose, cancel, read = base.case, base.propose, base.cancel, base.read
working, pending = base.working, base.pending
decide, second_manager = decisions.decide, decisions.second_manager


class CrashError(BaseException):
    """The process dies: not an Exception, so no code gets to handle it."""


class Provider:
    """The simulated provider, with something happening before or after it pays."""

    def __init__(self, engine, *, before=None, after=None):
        self.real = SimulatedPaymentProvider(sessionmaker(engine, expire_on_commit=False))
        self.before, self.after = before, after
        self.calls, self.lookups = [], []

    def refund(self, key, amount, currency):
        self.calls.append((key, amount, currency))
        self._happen(self.before)
        reference = self.real.refund(key, amount, currency)
        self._happen(self.after)
        return reference

    def find(self, key):
        self.lookups.append(key)
        return self.real.find(key)

    @staticmethod
    def _happen(step):
        if isinstance(step, BaseException):
            raise step
        if step:
            step()


def in_session(engine, operation, *args, **kwargs):
    with Session(engine, expire_on_commit=False) as session:
        return operation(session, *args, **kwargs)


def approve(engine, live, provider, manager=None):
    """Approve and refund as the route does."""
    return in_own_session(
        engine,
        manager or live.manager,
        refunds.approve_and_refund,
        RULES,
        provider,
        live.request.id,
        note=NOTE,
    )()


@pytest.fixture
def approved(engine, pending):
    """The live case with a request that is approved but has not started."""
    in_own_session(engine, pending.manager, approve_request, RULES, pending.request.id, note=NOTE)()
    return pending


def state(engine, live):
    """Everything about the live request that a crash could leave behind."""
    with Session(engine) as session:
        request = session.get_one(ApprovalRequest, live.request.id)
        case = session.get_one(Case, live.case.id)
        return SimpleNamespace(
            status=request.status.value,
            attempts=request.attempts,
            claimed_until=request.claimed_until,
            next_attempt_at=request.next_attempt_at,
            reference=request.provider_reference,
            failure_code=request.failure_code,
            finished=request.finished_at is not None,
            case=case.status,
            version=case.version,
            refunded=session.get_one(Order, live.order.id).refunded,
            payments=session.scalar(select(func.count()).select_from(SimulatedRefund)),
        )


def assert_refunded_once(engine, live):
    now = state(engine, live)
    assert (now.status, now.refunded, now.payments, now.finished) == ("executed", True, 1, True)
    assert now.claimed_until is now.next_attempt_at is now.failure_code is None
    assert now.reference
    assert now.case is S.IN_PROGRESS
    assert audited(engine, "approval.executed") == 1
    assert audited(engine, "approval.failed") == 0


# --- Success --------------------------------------------------------------------


def test_approving_refunds_the_order_and_releases_the_case(
    client, session, world, shop, auth, case, propose, decide
):
    request_id = propose("agent", case).json()["id"]
    version, manager = case.version, world.users["manager"]
    response = decide("manager", "approve", request_id)
    assert response.status_code == 200
    body = response.json()
    assert set(body) == APPROVAL_FIELDS
    assert (body["status"], body["attempts"], body["simulated"]) == ("executed", 1, True)
    assert body["provider_reference"].startswith("simulated-")
    assert body["failure_code"] is None and body["finished_at"] is not None
    assert body["decided_by_user_id"] == str(manager.id)

    payment = session.scalars(select(SimulatedRefund)).one()
    assert (str(payment.idempotency_key), payment.amount, payment.currency) == (
        request_id,
        Decimal("10.50"),
        "INR",
    )
    session.refresh(shop.a.order)
    assert shop.a.order.refunded is True
    session.refresh(case)
    assert (case.status, case.version) == (S.IN_PROGRESS, version + 1)
    assert history(session, case)[2:] == [
        ("approval_decided", "internal", None, None, manager.id),
        ("approval_finished", "internal", None, None, None),  # the system ran it
        ("status_changed", "customer", S.WAITING_FOR_APPROVAL, S.IN_PROGRESS, None),
    ]
    records = session.scalars(
        select(AuditEvent).where(
            AuditEvent.action.in_(["approval.execution_started", "approval.executed"])
        )
    ).all()
    common = {
        "case_id": str(case.id),
        "order_id": str(case.order_id),
        "action": "create_refund_request",
        "reason_code": "not_delivered",
        "amount": "10.50",
        "currency": "INR",
        "simulated": True,
        "attempt": 1,
    }
    assert {r.action: (r.actor_user_id, r.details) for r in records} == {
        "approval.execution_started": (None, common | {"status": "executing"}),
        "approval.executed": (None, common | {"status": "executed"}),
    }

    # The order can never be refunded again.
    refused = propose("manager", case)
    assert (refused.status_code, refused.json()["code"]) == (409, "already_refunded")

    # The customer sees that their order was refunded, and nothing about how.
    owner = auth(world.users["customer_a"])
    order = client.get(f"/api/v1/orders/{case.order_id}", headers=owner)
    assert set(order.json()) == ORDER_FIELDS and order.json()["refunded"] is True
    detail = client.get(f"{CASES}/{case.id}", headers=owner)
    assert set(detail.json()["case"]) == CUSTOMER_CASE_FIELDS
    assert all(set(event) == CUSTOMER_EVENT_FIELDS for event in detail.json()["events"])
    assert [e["to_status"] for e in detail.json()["events"]] == [
        "waiting_for_approval",
        "in_progress",
    ]
    for response in (order, detail):
        for secret in (request_id, str(manager.id), NOTE, REASON, body["provider_reference"]):
            assert secret not in response.text
    assert client.get(f"{APPROVALS}/{request_id}", headers=owner).status_code == 403


def test_the_provider_gets_the_request_id_and_the_order_values(engine, pending):
    provider = Provider(engine)
    view = approve(engine, pending, provider)
    assert view.request.status is A.EXECUTED
    assert provider.calls == [(pending.request.id, Decimal("10.50"), "INR")]
    assert_refunded_once(engine, pending)


def test_nothing_is_locked_while_the_provider_is_called(engine, approved):
    """No transaction is open, and others can lock and change every row involved."""
    session = Session(engine, expire_on_commit=False)
    seen = []

    def look():
        seen.append(session.in_transaction())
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

    with session:
        refunds.run_refund(session, RULES, Provider(engine, before=look), approved.request.id)
    assert seen == [False, True, True, True, 0]
    assert_refunded_once(engine, approved)


def test_a_case_escalated_during_the_call_stays_escalated(engine, pending):  # D6
    user, operation, args, kwargs = case_changes(pending)["escalate"]
    escalate = in_own_session(engine, user, operation, *args, **kwargs)
    approve(engine, pending, Provider(engine, before=escalate))
    now = state(engine, pending)
    assert (now.status, now.case, now.refunded) == ("executed", S.ESCALATED, True)


# --- A definite failure ---------------------------------------------------------


def test_a_refusal_is_recorded_and_releases_the_case(engine, pending):
    version = pending.version
    view = approve(engine, pending, Provider(engine, before=ProviderRefusedError("closed")))
    assert (view.request.status, view.request.failure_code) == (A.FAILED, "provider_refused")
    now = state(engine, pending)
    assert (now.status, now.refunded, now.payments, now.finished) == ("failed", False, 0, True)
    assert (now.case, now.version) == (S.IN_PROGRESS, version + 1)
    assert now.reference is now.claimed_until is now.next_attempt_at is None
    with Session(engine) as session:
        record = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "approval.failed")
        ).one()
        assert record.actor_user_id is None
        assert (record.details["failure_code"], record.details["attempt"]) == (
            "provider_refused",
            1,
        )

    # Certainly nothing was refunded, so a new request may be made, and can succeed.
    user, operation, args, kwargs = proposal(pending.agents[0], pending.case.id, now.version)
    pending.request = in_own_session(engine, user, operation, *args, **kwargs)().request
    approve(engine, pending, Provider(engine))
    assert state(engine, pending).status == "executed"


# --- An unknown outcome ---------------------------------------------------------


def assert_unresolved(engine, live, attempts=1):
    """Still `executing`: nobody can end it, replace it or finish its case."""
    now = state(engine, live)
    assert (now.status, now.attempts, now.finished) == ("executing", attempts, False)
    # Either an attempt may still be running, or the next one is planned.
    assert (now.claimed_until is None) != (now.next_attempt_at is None)
    assert now.failure_code is None
    assert (now.case, now.refunded) == (S.WAITING_FOR_APPROVAL, False)
    for user, operation, args, kwargs, error in (
        (*proposal(live.manager, live.second.id, 1), ApprovalOpenError),
        (*proposal(live.manager, live.case.id, now.version), ApprovalOpenError),
        (live.manager, cancel_request, (live.request.id,), {}, AlreadyDecidedError),
        (live.manager, approve_request, (RULES, live.request.id), {}, AlreadyDecidedError),
        (
            live.manager,
            reject_request,
            (RULES, live.request.id),
            {"note": NOTE},
            AlreadyDecidedError,
        ),
        (
            live.manager,
            change_status,
            (live.case.id,),
            {"version": now.version, "status": S.RESOLVED, "resolution_summary": "Done"},
            InvalidTransitionError,
        ),
    ):
        with pytest.raises(error):
            in_own_session(engine, user, operation, *args, **kwargs)()
    return now


def make_due(engine, live):
    """Let the claim end, or the delay pass, right now."""
    now = func.now()
    with engine.begin() as connection:
        for column in (ApprovalRequest.claimed_until, ApprovalRequest.next_attempt_at):
            connection.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == live.request.id, column.is_not(None))
                .values({column: now})
            )


def recover(engine, live):
    """What the worker does: send the same key again and save the answer."""
    make_due(engine, live)
    in_session(engine, refunds.continue_refund, RULES, Provider(engine), live.request.id)


@pytest.mark.parametrize("paid", [False, True])
@pytest.mark.parametrize("error", [TimeoutError("slow"), ConnectionError(), RuntimeError("bug")])
def test_a_timeout_is_never_a_failure(engine, pending, caplog, paid, error):
    provider = Provider(engine, **{"after" if paid else "before": error})
    view = approve(engine, pending, provider)  # the approval itself succeeded
    assert view.request.status is A.EXECUTING
    assert assert_unresolved(engine, pending).payments == int(paid)
    (record,) = [r for r in caplog.records if r.message == "refund outcome unknown"]
    assert record.approval_id == str(pending.request.id)
    assert record.error_type == type(error).__name__
    assert NOTE not in caplog.text and REASON not in caplog.text

    recover(engine, pending)
    assert_refunded_once(engine, pending)


@pytest.mark.parametrize("paid", [False, True])
def test_a_crash_around_the_provider_call(engine, pending, paid):
    provider = Provider(engine, **{"after" if paid else "before": CrashError()})
    with pytest.raises(CrashError):
        approve(engine, pending, provider)
    assert assert_unresolved(engine, pending).payments == int(paid)

    # Running it again does nothing by itself: only the claim's holder may.
    in_session(engine, refunds.run_refund, RULES, Provider(engine), pending.request.id)
    assert state(engine, pending).status == "executing"
    recover(engine, pending)
    assert_refunded_once(engine, pending)


def test_a_crash_before_the_refund_starts(engine, pending, monkeypatch):
    def crash(*_args):
        raise CrashError

    with monkeypatch.context() as patch:
        patch.setattr(refunds, "start_refund", crash)
        with pytest.raises(CrashError):
            approve(engine, pending, Provider(engine))
    now = state(engine, pending)
    assert (now.status, now.attempts, now.payments) == ("approved", 0, 0)
    in_session(engine, refunds.run_refund, RULES, Provider(engine), pending.request.id)
    assert_refunded_once(engine, pending)


def test_a_result_that_cannot_be_saved(engine, pending, monkeypatch, caplog):
    """Paid, but the case stays locked for longer than we wait."""
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    with engine.connect() as blocker:
        block = select(Case.id).where(Case.id == pending.case.id).with_for_update()
        view = approve(engine, pending, Provider(engine, after=lambda: blocker.execute(block)))
        blocker.rollback()
    assert view.request.status is A.EXECUTING
    assert assert_unresolved(engine, pending).payments == 1
    (record,) = [r for r in caplog.records if r.message == "refund interrupted"]
    assert record.error_type == "ConcurrentUpdateError"
    recover(engine, pending)
    assert_refunded_once(engine, pending)


# --- Starting: the deadline and the second check --------------------------------


@pytest.mark.parametrize("late", [False, True])
def test_the_deadline_to_start(engine, approved, monkeypatch, late):  # D21
    with Session(engine) as session:
        start_by = session.get_one(ApprovalRequest, approved.request.id).start_by
    moment = start_by if late else start_by - timedelta(microseconds=1)
    monkeypatch.setattr(case_repository, "clock", lambda _: moment)
    provider = Provider(engine)
    in_session(engine, refunds.run_refund, RULES, provider, approved.request.id)
    if not late:
        assert_refunded_once(engine, approved)
        return
    now = state(engine, approved)
    assert (now.status, now.refunded, now.payments, now.attempts) == ("expired", False, 0, 0)
    assert now.case is S.IN_PROGRESS and provider.calls == []  # D25
    assert audited(engine, "approval.expired") == 1
    assert audited(engine, "approval.execution_started") == 0


def order_values(**values):
    def change(session, live):
        session.execute(update(Order).where(Order.id == live.order.id).values(**values))

    return change


def user_change(person, change):
    def apply(session, live):
        user = live.manager if person == "approver" else live.agents[0]
        change(session, session.get_one(User, user.id))

    return apply


def lower_limits(session, live):
    """Nothing in the database changes: the test uses other rules."""


LOWERED = replace(RULES, agent_limit=Decimal(1), manager_limit=Decimal(10))


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (order_values(refunded=True), "already_refunded"),
        (order_values(amount=Decimal("10.51")), "order_changed"),
        (order_values(currency="USD"), "order_changed"),
        (
            order_values(status=OrderStatus.DELIVERED, delivered_at=func.now()),
            "order_changed",
        ),
        (user_change("proposer", decisions.deactivated), "proposer_not_eligible"),
        (user_change("proposer", decisions.demoted), "proposer_not_eligible"),
        (user_change("approver", decisions.deactivated), "approver_not_eligible"),
        (user_change("approver", decisions.demoted), "approver_not_eligible"),
        (user_change("approver", decisions.made_customer), "approver_not_eligible"),
        (lower_limits, "amount_over_limit"),
    ],
)
def test_everything_is_checked_again_before_starting(engine, approved, change, code):
    with Session(engine) as session:
        change(session, approved)
        session.commit()
    refunded_before = state(engine, approved).refunded
    provider = Provider(engine)
    rules = LOWERED if change is lower_limits else RULES
    in_session(engine, refunds.run_refund, rules, provider, approved.request.id)
    now = state(engine, approved)
    assert (now.status, now.failure_code, now.attempts) == ("failed", code, 0)
    assert (now.case, now.refunded, now.payments) == (S.IN_PROGRESS, refunded_before, 0)
    assert provider.calls == []


@pytest.mark.parametrize("ending", ["pending", "rejected", "cancelled"])
def test_only_an_approved_request_can_run(engine, pending, ending):  # FR-037
    if ending == "rejected":
        in_own_session(
            engine, pending.manager, reject_request, RULES, pending.request.id, note=NOTE
        )()
    if ending == "cancelled":
        in_own_session(engine, pending.manager, cancel_request, pending.request.id)()
    before, provider = state(engine, pending), Provider(engine)
    in_session(engine, refunds.run_refund, RULES, provider, pending.request.id)
    assert state(engine, pending) == before
    assert provider.calls == []


# --- Simultaneous runs ----------------------------------------------------------


def test_two_managers_approving_together_refund_once(engine, pending, second_manager, monkeypatch):
    hold_until_all_have_read(monkeypatch, approval_service)
    provider = Provider(engine)
    results = run_together(
        lambda: approve(engine, pending, provider),
        lambda: approve(engine, pending, provider, second_manager),
    )
    (won,) = [r for r in results if isinstance(r, ApprovalView)]
    (lost,) = [r for r in results if not isinstance(r, ApprovalView)]
    assert won.request.status is A.EXECUTED and isinstance(lost, AlreadyDecidedError)
    assert len(provider.calls) == 1
    assert_refunded_once(engine, pending)


def test_two_simultaneous_runs_start_once(engine, approved, monkeypatch):
    hold_until_all_have_read(monkeypatch, refunds)
    # The winner needs a second transaction to save the result, on its own.
    provider = Provider(engine, before=monkeypatch.undo)

    def run():
        in_session(engine, refunds.run_refund, RULES, provider, approved.request.id)

    assert run_together(run, run) == [None, None]
    assert len(provider.calls) == 1
    assert audited(engine, "approval.execution_started") == 1
    assert_refunded_once(engine, approved)


def test_two_simultaneous_attempts_pay_and_save_once(engine, approved):
    """Even if a slow attempt is taken over: both call with the same key, at the same time."""
    started = in_session(engine, refunds.start_refund, RULES, approved.request.id)
    together, paid = threading.Barrier(2, timeout=10), threading.Barrier(2, timeout=10)
    provider = Provider(engine, before=together.wait, after=paid.wait)

    def attempt():
        in_session(engine, refunds.attempt_refund, RULES, provider, started)

    # The slower one finds the result saved: that is not an error.
    assert run_together(attempt, attempt) == [None, None]
    assert len(provider.calls) == 2
    assert_refunded_once(engine, approved)
    assert committed(engine, approved.case.id)[2][-2:] == [S.WAITING_FOR_APPROVAL, S.IN_PROGRESS]


# --- All or nothing -------------------------------------------------------------


@pytest.fixture
def break_writes(engine):
    """Make every write to a table fail, for real, until told otherwise."""
    tables = []

    def run(*statements):
        with engine.begin() as connection:
            for statement in statements:
                connection.execute(text(statement))

    def break_table(table):
        tables.append(table)
        run(
            "CREATE FUNCTION fail_write() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'disk full' USING ERRCODE = '53100'; END $$",
            f"CREATE TRIGGER fail_write AFTER INSERT OR UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION fail_write()",
        )

    def repair():
        while tables:
            run(f"DROP TRIGGER fail_write ON {tables.pop()}", "DROP FUNCTION fail_write()")

    yield SimpleNamespace(table=break_table, repair=repair)
    repair()


@pytest.mark.parametrize("table", ["approval_requests", "audit_events"])
def test_starting_saves_everything_or_nothing(engine, approved, break_writes, table):
    before = state(engine, approved), committed(engine, approved.case.id)
    break_writes.table(table)
    provider = Provider(engine)
    with pytest.raises(DBAPIError):
        in_session(engine, refunds.run_refund, RULES, provider, approved.request.id)
    assert (state(engine, approved), committed(engine, approved.case.id)) == before
    assert provider.calls == []  # never called unless the start is saved


TABLES = ["approval_requests", "orders", "cases", "case_events", "audit_events"]


@pytest.mark.parametrize("table", TABLES)
def test_saving_the_result_saves_everything_or_nothing(engine, approved, break_writes, table):
    provider = Provider(engine, after=lambda: break_writes.table(table))
    with pytest.raises(DBAPIError):
        in_session(engine, refunds.run_refund, RULES, provider, approved.request.id)
    break_writes.repair()
    assert assert_unresolved(engine, approved).payments == 1
    with Session(engine) as session:
        finished = CaseEvent.event_type == "approval_finished"
        assert session.scalar(select(func.count()).select_from(CaseEvent).where(finished)) == 0
    recover(engine, approved)
    assert_refunded_once(engine, approved)


def test_a_lock_timeout_leaves_the_request_ready_to_start(engine, approved, monkeypatch):
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    provider = Provider(engine)
    with engine.connect() as blocker:
        blocker.execute(select(Case.id).where(Case.id == approved.case.id).with_for_update())
        with pytest.raises(ConcurrentUpdateError):
            in_session(engine, refunds.run_refund, RULES, provider, approved.request.id)
        blocker.rollback()
    assert state(engine, approved).status == "approved" and provider.calls == []
    in_session(engine, refunds.run_refund, RULES, provider, approved.request.id)
    assert_refunded_once(engine, approved)


# --- The simulated provider itself ----------------------------------------------


def test_the_simulated_provider_pays_each_key_once(engine, live):
    provider, key = Provider(engine).real, uuid4()
    first = provider.refund(key, Decimal("5.00"), "INR")
    assert provider.refund(key, Decimal("5.00"), "INR") == first
    assert provider.refund(uuid4(), Decimal("5.00"), "INR") != first
    for amount, currency in ((Decimal("6.00"), "INR"), (Decimal("5.00"), "USD")):
        with pytest.raises(ProviderRefusedError):
            provider.refund(key, amount, currency)
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(SimulatedRefund)) == 2
