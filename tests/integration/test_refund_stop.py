"""Stopping a run, switching the AI off, and limits shared with drafts (Phase 6, slice 5).

A stopped run never still asks, and whoever is told "stopped" can rely on it. All
with real commits, and the races are repeated many times.
"""

import random
import threading
import time
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.models import (
    ApprovalStatus,
    AuditEvent,
    Case,
    CaseStatus,
    Draft,
    DraftRun,
    DraftRunStatus,
    ModelCall,
    Order,
    RunKind,
    SimulatedRefund,
)
from app.services import approvals, draft_limits, drafts, refund_runs, refunds
from app.services.draft_limits import DraftLimits
from app.services.draft_policy import CLAIM
from app.services.errors import (
    ApprovalNotFoundError,
    CaseNotFoundError,
    ConflictError,
    DraftLimitError,
    DraftNotFoundError,
    PermissionDeniedError,
    RefundApprovedError,
    RunFinishedError,
)
from app.services.refund_runs import AfterStop
from app.workflows import refunding
from tests.integration import test_refund_runs as base
from tests.integration.test_case_assignment import run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_draft_schema import make_run
from tests.integration.test_drafting import REFUSED, assert_failed, lose, only_run, rows
from tests.integration.test_refund_runs import STEP_NAMES
from tests.integration.test_refunds import CrashError, Provider, in_session
from tests.unit.test_approval_policy import RULES

desk, work, later, change = base.desk, base.work, base.later, base.change
library, qdrant, asker, start, go = base.library, base.qdrant, base.asker, base.start, base.go
Chat, dying, requests, assert_waiting = base.Chat, base.dying, base.requests, base.assert_waiting
A, R, S = ApprovalStatus, DraftRunStatus, CaseStatus
MANY = {"search_limit_per_minute": 1000}
WIDE = DraftLimits(per_hour=1000, per_day=1000, person_cost=Decimal(100), total_cost=Decimal(100))


@pytest.fixture
def stop(engine, asker):
    def stop(user=None, run_id=None, case_id=None):
        run_id = run_id or max(rows(engine, DraftRun), key=lambda run: run.created_at).id
        return in_own_session(
            engine, user or asker.agent, refund_runs.stop_run, case_id or asker.case.id, run_id
        )()

    return stop


def assert_stopped(engine, by, *, asked=False):
    run = only_run(engine)
    assert (run.status, run.stopped_by_user_id, run.failure_code) == (R.STOPPED, by.id, None)
    assert run.finished_at is not None and run.next_attempt_at is None
    assert rows(engine, Draft) == rows(engine, SimulatedRefund) == []
    assert not any(order.refunded for order in rows(engine, Order))
    if not asked:
        assert requests(engine) == []
    (case,) = rows(engine, Case)
    assert case.status is S.IN_PROGRESS


# --- Who may stop -----------------------------------------------------------------

MAY_STOP = {"agent", "manager", "agent_manager"}


@pytest.mark.parametrize("name", [*REFUSED, "agent"])
def test_every_role(session, world, name):
    case = world.cases["a_agent"]
    run = make_run(session, case, world.users["agent"], kind=RunKind.REFUND)

    def stop(run_id=run.id, case_id=case.id):
        return refund_runs.stop_run(session, world.callers[name], case_id, run_id)

    if name in MAY_STOP:
        with pytest.raises(DraftNotFoundError):
            stop(run_id=uuid4())
        assert stop().run.status is R.STOPPED
        return
    for run_id in (run.id, uuid4()):  # nor learn whether there is such a run
        with pytest.raises(REFUSED[name]):
            stop(run_id=run_id)
    if REFUSED[name] is CaseNotFoundError:
        with pytest.raises(CaseNotFoundError):
            stop(case_id=uuid4())
    session.refresh(run)
    assert run.status is R.QUEUED


def test_only_refund_runs_and_only_of_this_case(session, world):
    case, agent = world.cases["a_agent"], world.users["agent"]
    draft = make_run(session, case, agent)
    with pytest.raises(DraftNotFoundError):
        refund_runs.stop_run(session, world.callers["agent"], case.id, draft.id)
    elsewhere = next(c for c in world.cases.values() if c.id != case.id)
    run = make_run(session, elsewhere, agent, kind=RunKind.REFUND)
    for name in ("agent", "manager"):
        with pytest.raises(DraftNotFoundError):
            refund_runs.stop_run(session, world.callers[name], case.id, run.id)


def test_the_starter_without_the_case_and_the_new_agent(engine, asker, start, stop, change):
    start()
    change(update(Case).values(assigned_to_user_id=asker.other.id))
    assert stop(asker.agent).request is AfterStop.NOT_ASKED
    assert_stopped(engine, asker.agent)


@pytest.mark.parametrize("how", ["role", "account"])
def test_a_starter_who_lost_everything(engine, asker, start, stop, change, how):
    start()
    change(lose(asker, how))
    with pytest.raises((CaseNotFoundError, PermissionDeniedError)):
        stop(asker.agent)
    assert only_run(engine).status is R.QUEUED


def test_rights_lost_while_waiting_for_the_lock(engine, asker, start, stop, change, monkeypatch):
    start()
    real = refund_runs.case_repository.lock

    def lost_first(session, case_id):
        change(lose(asker, "role"))
        return real(session, case_id)

    monkeypatch.setattr(refund_runs.case_repository, "lock", lost_first)
    with pytest.raises(CaseNotFoundError):
        stop()
    assert only_run(engine).status is R.QUEUED


# --- When it counts -----------------------------------------------------------------


def test_before_any_work(engine, asker, start, stop, go):
    start()
    assert stop(asker.manager).request is AfterStop.NOT_ASKED
    assert go().requests == []
    assert_stopped(engine, asker.manager)
    (audit,) = [a for a in rows(engine, AuditEvent) if a.action == "refund_run.finished"]
    assert audit.actor_user_id == asker.manager.id
    assert audit.details["status"] == "stopped"


@pytest.mark.parametrize("step", STEP_NAMES[:-1])
@pytest.mark.parametrize("moment", ["during", "after"])
def test_while_it_works(engine, asker, start, stop, go, monkeypatch, step, moment):
    real = getattr(refunding.RefundAttempt, step)

    def then_stopped(self, state):
        if moment == "during":
            stop()
        found = real(self, state)
        if moment == "after":
            stop()
        return found

    monkeypatch.setattr(refunding.RefundAttempt, step, then_stopped)
    start()
    go()
    assert_stopped(engine, asker.agent)
    assert go().requests == []  # also removes what the slower worker saved after the end
    assert base.base.saved_steps(engine) == 0
    assert_stopped(engine, asker.agent)


def test_while_the_model_answers(engine, asker, start, stop, go):
    start()
    chat = go(Chat({1: lambda: stop()}))
    assert len(chat.requests) == 1  # was already on its way, and its cost is saved
    (call,) = rows(engine, ModelCall)
    assert call.finished_at is not None
    assert_stopped(engine, asker.agent)


def test_right_before_the_request(engine, asker, start, stop, go, monkeypatch):
    """After the last check of the workflow. The transaction of the request refuses."""
    real = approvals.propose_refund

    def stopped_first(*args, **kwargs):
        stop()
        return real(*args, **kwargs)

    monkeypatch.setattr(approvals, "propose_refund", stopped_first)
    start()
    go()
    assert_stopped(engine, asker.agent)


def test_right_after_the_request(engine, asker, start, stop, go, later, monkeypatch):
    """Asked, but not paused yet."""
    real, found = refund_runs.pause, []

    def stopped_first(session, claim):
        found.append(stop())
        return real(session, claim)

    monkeypatch.setattr(refund_runs, "pause", stopped_first)
    start()
    go()
    assert found[0].request is AfterStop.WITHDRAWN
    later(CLAIM)
    go()
    assert_stopped(engine, asker.agent, asked=True)
    assert [r.status for r in requests(engine)] == [A.CANCELLED]


@pytest.mark.parametrize("who", ["agent", "manager"])
def test_during_the_pause(engine, asker, start, stop, go, who):
    start()
    go()
    assert_waiting(engine)
    user = getattr(asker, who)
    assert stop(user).request is AfterStop.WITHDRAWN
    assert_stopped(engine, user, asked=True)
    (request,) = requests(engine)
    assert (request.status, request.cancelled_by_user_id) == (A.CANCELLED, user.id)
    assert go().requests == []
    assert_stopped(engine, user, asked=True)
    assert stop(user).request is AfterStop.WITHDRAWN  # a double click changes nothing
    assert len([a for a in rows(engine, AuditEvent) if a.action == "refund_run.finished"]) == 1
    assert start().status is R.QUEUED  # and the case is free again


@pytest.mark.parametrize("who", ["agent", "other"])
def test_who_may_not_withdraw_leaves_it_with_the_managers(
    engine, asker, start, stop, go, change, who
):
    start()
    go()
    change(update(Case).values(assigned_to_user_id=asker.other.id, version=Case.version + 1))
    user = getattr(asker, who)
    (request,) = requests(engine)
    with pytest.raises((ApprovalNotFoundError, PermissionDeniedError)):
        in_own_session(engine, user, approvals.cancel_request, request.id)()
    assert stop(user).request is AfterStop.WITH_MANAGERS
    (request,) = requests(engine)
    assert request.status is A.PENDING and only_run(engine).status is R.STOPPED
    in_own_session(engine, asker.manager, approvals.reject_request, RULES, request.id, note="No")()
    go()
    assert rows(engine, Draft) == [] and only_run(engine).status is R.STOPPED


@pytest.mark.parametrize("status", [A.PENDING, A.APPROVED, A.EXECUTED, A.REJECTED])
def test_a_starter_without_the_case_learns_nothing_of_the_decision(
    engine, asker, start, stop, go, change, status
):
    start()
    go()
    (request,) = requests(engine)
    decide = {A.REJECTED: approvals.reject_request}.get(status, approvals.approve_request)
    if status is not A.PENDING:
        in_own_session(engine, asker.manager, decide, RULES, request.id, note="Reason 6K6")()
    if status is A.EXECUTED:
        in_session(engine, refunds.run_refund, RULES, Provider(engine), request.id)
    change(update(Case).values(assigned_to_user_id=asker.other.id, version=Case.version + 1))
    assert stop(asker.agent).request is AfterStop.WITH_MANAGERS
    assert stop(asker.agent).request is AfterStop.WITH_MANAGERS
    assert requests(engine)[0].status is status  # and nothing about the request changed
    assert only_run(engine).status is R.STOPPED


def test_an_escalated_case_stays_escalated(engine, asker, start, stop, go, change):
    start()
    go()
    change(update(Case).values(status=S.ESCALATED, version=Case.version + 1))
    assert stop(asker.manager).request is AfterStop.WITHDRAWN
    assert rows(engine, Case)[0].status is S.ESCALATED


@pytest.mark.parametrize("status", [A.APPROVED, A.EXECUTING, A.EXECUTED])
def test_too_late(engine, asker, start, stop, go, status):
    start()
    go()
    (request,) = requests(engine)
    in_own_session(
        engine, asker.manager, approvals.approve_request, RULES, request.id, note="Fine"
    )()
    if status is not A.APPROVED:
        answer = Provider(engine, after=TimeoutError() if status is A.EXECUTING else None)
        in_session(engine, refunds.run_refund, RULES, answer, request.id)
    assert requests(engine)[0].status is status
    for user in (asker.agent, asker.manager):
        with pytest.raises(RefundApprovedError):
            stop(user)
    assert only_run(engine).status is R.WAITING_FOR_APPROVAL
    assert requests(engine)[0].status is status
    if status is A.EXECUTED:
        go()  # the agent still gets the outcome, because the money was sent
        assert only_run(engine).status is R.READY
        with pytest.raises(RunFinishedError):
            stop()


def test_after_a_rejection_that_no_worker_has_seen(engine, asker, start, stop, go):
    start()
    go()
    (request,) = requests(engine)
    in_own_session(engine, asker.manager, approvals.reject_request, RULES, request.id, note="No")()
    assert stop().request is AfterStop.ENDED
    go()
    assert_stopped(engine, asker.agent, asked=True)


def test_a_crash_while_stopping_changes_nothing(engine, asker, start, stop, go, monkeypatch):
    """Withdrawing and stopping are one transaction."""
    start()
    go()
    with monkeypatch.context() as patch:
        patch.setattr(drafts, "end", dying(drafts.end, "after"))
        with pytest.raises(CrashError):
            stop()
    assert_waiting(engine)
    assert stop().request is AfterStop.WITHDRAWN


# --- At the same moment ---------------------------------------------------------------


@pytest.fixture
def start_again(engine, asker):
    return in_own_session(
        engine,
        asker.agent,
        refund_runs.request_refund_run,
        asker.case.id,
        base.MODEL,
        WIDE,
        RULES,
    )


def test_stopping_at_the_moment_of_the_request(
    engine, asker, start_again, stop, go, change, monkeypatch
):
    """Never both: a run that was stopped, and a request that still waits for a manager."""
    real, orders = approvals.propose_refund, set()
    for _ in range(40):
        run = start_again()
        now = threading.Event()

        def at_once(*args, now=now, **kwargs):
            now.set()
            time.sleep(random.uniform(0, 0.012))  # noqa: S311
            return real(*args, **kwargs)

        def stop_then(now=now, run_id=run.id):
            assert now.wait(20)
            time.sleep(random.uniform(0, 0.012))  # noqa: S311
            return stop(run_id=run_id)

        monkeypatch.setattr(approvals, "propose_refund", at_once)
        stopped, _ = run_together(stop_then, lambda: go(**MANY))
        assert stopped.request in (AfterStop.NOT_ASKED, AfterStop.WITHDRAWN)
        orders.add(stopped.request)
        with Session(engine) as session:
            run = session.get_one(DraftRun, run.id)
            assert run.status is R.STOPPED
            assert (run.approval_request_id is None) == (stopped.request is AfterStop.NOT_ASKED)
            assert session.get_one(Case, asker.case.id).status is S.IN_PROGRESS
        assert all(r.status is A.CANCELLED for r in requests(engine))
    assert orders == {AfterStop.NOT_ASKED, AfterStop.WITHDRAWN}  # both orders were tried
    assert rows(engine, SimulatedRefund) == []


def test_stopping_at_the_moment_of_the_approval(engine, asker, start_again, stop, go):
    """Either stopped and withdrawn, or approved and not stopped."""
    for _ in range(20):
        run = start_again()
        go(**MANY)
        waiting = next(r for r in requests(engine) if r.status is A.PENDING)
        approve = in_own_session(
            engine, asker.manager, approvals.approve_request, RULES, waiting.id, note="Fine"
        )

        def soon(action):
            time.sleep(random.uniform(0, 0.01))  # noqa: S311
            return action()

        stopped, approved = run_together(
            lambda run_id=run.id: soon(lambda: stop(run_id=run_id)),
            lambda approve=approve: soon(approve),
        )
        with Session(engine) as session:
            status = session.get_one(DraftRun, run.id).status
            request = session.get_one(type(waiting), waiting.id)
        if isinstance(stopped, RefundApprovedError):
            assert (status, request.status) == (R.WAITING_FOR_APPROVAL, A.APPROVED)
            assert not isinstance(approved, Exception)
            # For the next round: the refund fails, because nothing here is about it.
            refuse = Provider(engine, before=None)
            with engine.begin() as connection:
                connection.execute(update(Order).values(amount=Order.amount + 1))
            in_session(engine, refunds.run_refund, RULES, refuse, waiting.id)
            go()
        else:
            assert (status, request.status) == (R.STOPPED, A.CANCELLED)
            assert isinstance(approved, ConflictError)
    assert rows(engine, SimulatedRefund) == []


def test_two_people_stop_at_once(engine, asker, start, stop, go):
    start()
    go()
    first, second = run_together(stop, lambda: stop(asker.manager))
    assert first.run.stopped_by_user_id == second.run.stopped_by_user_id
    assert {first.request, second.request} == {AfterStop.WITHDRAWN}
    assert len([a for a in rows(engine, AuditEvent) if a.action == "refund_run.finished"]) == 1


# --- Switching off ----------------------------------------------------------------------


@pytest.mark.parametrize("step", STEP_NAMES)
def test_switched_off_while_it_works(engine, asker, start, go, later, monkeypatch, step):
    """The worker is replaced by one with the new setting, whatever the old one was doing."""
    start()
    with monkeypatch.context() as patch:
        real = getattr(refunding.RefundAttempt, step)
        patch.setattr(refunding.RefundAttempt, step, dying(real, "after"))
        with pytest.raises(CrashError):
            go()
    later(CLAIM)
    calls = len(rows(engine, ModelCall))
    assert go(agent_actions="off").requests == []
    run = only_run(engine)
    assert (run.status, run.failure_code) == (R.FAILED, "agent_actions_off")
    assert len(rows(engine, ModelCall)) == calls and rows(engine, SimulatedRefund) == []
    # One that was made already stays for the managers, like every pending request.
    expected = [A.PENDING] if step == "_ask_approval" else []
    assert [request.status for request in requests(engine)] == expected


def test_switched_off_while_it_waits(engine, asker, start, stop, go):
    start()
    go()
    go(agent_actions="off")
    assert_waiting(engine)
    assert stop().request is AfterStop.WITHDRAWN  # stopping never needs the setting
    go(agent_actions="off")
    assert_stopped(engine, asker.agent, asked=True)


def test_switched_off_does_not_touch_drafts(engine, asker, go):
    in_own_session(
        engine, asker.agent, drafts.request_draft, asker.case.id, base.base.ON, DraftLimits()
    )()
    go(agent_actions="off")
    assert only_run(engine).status is R.HANDED_OVER
    assert only_run(engine).failure_code is None


# --- Limits, together with drafts ------------------------------------------------------------


@pytest.fixture
def cases(engine, asker):
    """The case of `asker` and seven like it, each with its own order."""
    ids = [asker.case.id]
    with Session(engine) as session:
        case = session.get_one(Case, asker.case.id)
        for n in range(7):
            order = Order(
                customer_id=case.customer_id,
                order_number=f"ORD-200{n}",
                status="delivered",
                category="kitchen",
                amount="99.00",
                currency="INR",
                delivered_at=func.now() - timedelta(days=1),
            )
            session.add(order)
            session.flush()
            other = Case(
                customer_id=case.customer_id,
                order_id=order.id,
                created_by_user_id=asker.agent.id,
                team_id=case.team_id,
                assigned_to_user_id=asker.agent.id,
                subject="Broken again",
                description=f"It is broken. I want a refund for my order ORD-200{n}.",
                category=case.category,
                status=S.IN_PROGRESS,
            )
            session.add(other)
            session.flush()
            ids.append(other.id)
        session.commit()
    return ids


@pytest.fixture
def ask_for(engine, asker):
    def ask_for(case_id, kind, limits=WIDE):
        if kind is RunKind.DRAFT:
            return in_own_session(
                engine, asker.agent, drafts.request_draft, case_id, base.base.ON, limits
            )
        request = refund_runs.request_refund_run
        return in_own_session(engine, asker.agent, request, case_id, base.MODEL, limits, RULES)

    return ask_for


def kinds():
    return [RunKind.DRAFT, RunKind.REFUND] * 4


@pytest.mark.parametrize("limit", [{"per_hour": 3}, {"per_day": 3}])
def test_the_number_of_runs_counts_both_kinds(engine, cases, ask_for, limit):
    limits = DraftLimits(**{"per_hour": 100, "per_day": 100} | limit)

    jobs = [ask_for(id_, kind, limits) for id_, kind in zip(cases, kinds(), strict=True)]
    found = run_together(*jobs)
    assert sum(isinstance(one, DraftLimitError) for one in found) == 5
    assert len(rows(engine, DraftRun)) == 3


@pytest.mark.parametrize(
    ("setting", "code"),
    [
        ("draft_total_cost_per_day", "draft_budget_reached"),
        ("draft_person_cost_per_day", "draft_limit_reached"),
    ],
)
def test_money_with_several_workers(engine, cases, ask_for, go, setting, code):
    """Four workers at once, runs of both kinds, and one budget for all of them."""
    for id_, kind in zip(cases, kinds(), strict=True):
        ask_for(id_, kind)()
    allowed = Decimal("0.012")
    run_together(*[lambda: go(Chat(cost=Decimal("0.001")), **{setting: allowed})] * 4)
    calls = rows(engine, ModelCall)
    assert 0 < sum(call.cost for call in calls) <= allowed
    runs = rows(engine, DraftRun)
    assert {run.kind for run in runs if run.failure_code == code} <= set(RunKind)
    assert any(run.failure_code == code for run in runs)
    assert all(run.failure_code in (None, code) for run in runs)
    # Nobody asked a manager without having paid for both of its answers.
    of_run = {run.id: sum(call.run_id == run.id for call in calls) for run in runs}
    assert all(of_run[run.id] >= 2 for run in runs if run.approval_request_id)


def test_a_refund_run_that_drafts_left_no_money_for(engine, asker, start, go, change):
    start()
    run = only_run(engine)
    with Session(engine) as session:
        spent = draft_limits.reserve(
            session,
            run.id,
            asker.agent.id,
            WIDE,
            step=base.DraftStep.CLASSIFY,
            provider="fake",
            model="m",
            input_bytes=10,
        )
    change(update(ModelCall).where(ModelCall.id == spent).values(cost=Decimal("0.2495")))
    assert go(draft_max_cost="1").requests == []
    assert_failed(engine, "draft_limit_reached", drafts=0)
    assert requests(engine) == []


def test_no_call_after_the_pause_so_no_limit_can_end_it(engine, asker, start, go, change):
    start()
    go()
    (request,) = requests(engine)
    in_own_session(engine, asker.manager, approvals.reject_request, RULES, request.id, note="No")()
    chat = go(draft_max_calls=1, draft_total_cost_per_day="0.001", draft_max_seconds=1)
    assert chat.requests == [] and only_run(engine).status is R.READY


def test_steps_and_changes_are_fixed_in_code(engine, asker, start, go):
    assert (refunding.MAX_STEPS, refunding.MAX_CALLS) == (12, 8)
    start()
    go(draft_max_calls=50)
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(text("tool_calls"))) == 1
