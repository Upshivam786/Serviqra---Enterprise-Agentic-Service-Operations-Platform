"""Deleting old data once a day (Phase 6, slice 7), with a changed clock and real commits.

What is old is gone, what is new stays, and nothing else changes at all.
"""

import json
import threading
from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import func, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    AuditEvent,
    Case,
    CaseCategory,
    CaseMemory,
    CaseStatus,
    Draft,
    DraftRun,
    DraftRunStatus,
    ToolCall,
)
from app.repositories import cases as case_repository
from app.repositories import tool_calls as tool_call_repository
from app.services import approvals, refund_runs, retention
from app.services.draft_policy import CLAIM
from app.services.retention import DEFAULT_PERIODS, DELETED, KeepPeriods
from app.worker import Worker
from tests.conftest import make_settings
from tests.integration import test_refund_runs as base
from tests.integration.test_case_assignment import run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_drafting import only_run, rows
from tests.integration.test_refunds import CrashError, Provider
from tests.unit.test_approval_policy import RULES

desk, work, later, change = base.desk, base.work, base.later, base.change
library, qdrant, asker, start, go = base.library, base.qdrant, base.asker, base.start, base.go
dying, requests, assert_waiting = base.dying, base.requests, base.assert_waiting
R, S = DraftRunStatus, CaseStatus
MINUTE = timedelta(minutes=1)
MAY_CHANGE = {"case_memory", "tool_calls", "drafts", "audit_events"}


@pytest.fixture
def delete_old(engine):
    def delete_old(periods=DEFAULT_PERIODS):
        with Session(engine) as session:
            return retention.delete_old(session, periods)

    return delete_old


@pytest.fixture
def worker(engine, tmp_path):
    def worker(**options):
        return Worker(
            sessionmaker(engine, expire_on_commit=False),
            RULES,
            Provider(engine),
            poll_seconds=0.01,
            stop=threading.Event(),
            heartbeat=tmp_path / "heartbeat",
            **options,
        )

    return worker


@pytest.fixture
def remembered(engine, asker):
    """An entry of a closed case, closed so long ago."""

    def remembered(solution, age):
        with Session(engine) as session:
            case = session.get_one(Case, asker.case.id)
            old = Case(
                customer_id=case.customer_id,
                created_by_user_id=asker.customer.id,
                subject="Earlier",
                description="Earlier",
                category=CaseCategory.ORDERS_DELIVERY,
            )
            session.add(old)
            session.flush()
            entry = CaseMemory(
                case_id=old.id,
                customer_id=case.customer_id,
                category=old.category,
                solution=solution,
                closed_at=func.now() - age,
            )
            session.add(entry)
            session.commit()

    return remembered


@pytest.fixture
def called(engine, asker):
    def called(age, request_id=None):
        with Session(engine) as session:
            call = ToolCall(
                user_id=asker.agent.id,
                request_id=request_id or uuid4(),
                input_hash="0" * 64,
                result={},
                created_at=func.now() - age,
            )
            session.add(call)
            session.commit()
            return call.request_id

    return called


def deletions(engine):
    return [a for a in rows(engine, AuditEvent) if a.action == DELETED]


def everything(engine):
    """Every row of every table that must never change here."""
    with Session(engine) as session:
        return {
            table: session.scalar(
                text(f"SELECT json_agg(t ORDER BY t::text)::text FROM {table} t")  # noqa: S608
            )
            for table in inspect(engine).get_table_names()
            if table not in MAY_CHANGE
        }


# --- What goes and what stays -------------------------------------------------------


def test_memory_and_tool_calls(engine, remembered, called, delete_old):
    remembered("old", timedelta(days=365, minutes=1))
    remembered("new", timedelta(days=365) - MINUTE)
    called(timedelta(days=90, minutes=1))
    new = called(timedelta(days=90) - MINUTE)
    assert delete_old()
    assert [entry.solution for entry in rows(engine, CaseMemory)] == ["new"]
    assert [call.request_id for call in rows(engine, ToolCall)] == [new]
    (audit,) = deletions(engine)
    assert audit.details == {"memory_entries": 1, "draft_texts": 0, "tool_calls": 1}
    assert (audit.entity_type, audit.entity_id, audit.actor_user_id) == ("retention", None, None)


def test_a_year_later_only_texts_are_gone(engine, asker, start, go, later, delete_old):
    """A whole run with its request, its refund and its outcome, and a changed clock."""
    start()
    go()
    (request,) = requests(engine)
    in_own_session(engine, asker.manager, approvals.reject_request, RULES, request.id, note="No")()
    go()
    later(timedelta(days=8))
    go()  # nobody decided about the draft, so it expires
    before = everything(engine)
    audits = {a.id for a in rows(engine, AuditEvent)}
    later(timedelta(days=90) - MINUTE)
    assert delete_old()
    assert rows(engine, Draft)[0].reply is not None
    change = base.change.__wrapped__(engine)
    change(text("DELETE FROM audit_events WHERE action = 'retention.deleted'"))
    later(2 * MINUTE)
    assert delete_old()
    (draft,) = rows(engine, Draft)
    assert (draft.reply, draft.summary, draft.questions) == (None, None, [])
    assert (draft.run_id, draft.status) == (only_run(engine).id, "expired")
    assert rows(engine, ToolCall) == []
    assert everything(engine) == before
    assert audits <= {a.id for a in rows(engine, AuditEvent)}
    assert "refund" not in json.dumps(deletions(engine)[0].details)


def test_the_texts_of_an_open_draft_stay(engine, asker, start, go, later, delete_old):
    start()
    go()
    (request,) = requests(engine)
    in_own_session(engine, asker.manager, approvals.reject_request, RULES, request.id, note="No")()
    go()
    later(timedelta(days=400))  # and no draft worker has run since
    assert delete_old()
    assert rows(engine, Draft)[0].reply is not None


# --- An unfinished run ------------------------------------------------------------------


def test_an_unfinished_run_keeps_what_it_needs(
    engine, asker, start, go, change, later, called, delete_old, monkeypatch
):
    """It died right after asking, and nobody worked for a year."""
    start()
    with monkeypatch.context() as patch:
        real = base.refunding.RefundAttempt._ask_approval
        patch.setattr(base.refunding.RefundAttempt, "_ask_approval", dying(real, "after"))
        with pytest.raises(CrashError):
            go()
    steps, before = base.base.saved_steps(engine), everything(engine)
    assert steps > 0
    called(timedelta(days=100))
    later(timedelta(days=400))
    assert delete_old(KeepPeriods(tool_calls=timedelta(days=7)))
    (call,) = rows(engine, ToolCall)
    assert call.request_id == refund_runs.request_key(only_run(engine).id)
    assert base.base.saved_steps(engine) == steps and everything(engine) == before
    # Even if the run did not know that it has asked, the same call finds its first result.
    with Session(engine) as session:
        assert tool_call_repository.get(session, asker.agent.id, call.request_id)
    later(CLAIM)
    go()
    assert_waiting(engine)


def test_a_paused_run_is_untouched_and_goes_on(engine, asker, start, go, later, delete_old):
    start()
    go()
    before, steps = everything(engine), base.base.saved_steps(engine)
    later(timedelta(days=400))
    assert delete_old()
    assert everything(engine) == before and base.base.saved_steps(engine) == steps > 0
    assert len(rows(engine, ToolCall)) == 1
    (request,) = requests(engine)
    in_own_session(engine, asker.manager, approvals.cancel_request, request.id)()
    go()
    assert only_run(engine).status is R.HANDED_OVER
    with Session(engine) as session:
        session.execute(text("DELETE FROM audit_events WHERE action = 'retention.deleted'"))
        session.commit()
    assert delete_old()
    assert rows(engine, ToolCall) == []  # now nobody needs it


# --- The worker ----------------------------------------------------------------------------


def test_the_worker_deletes_once_a_day(engine, remembered, worker, monkeypatch):
    remembered("old", timedelta(days=400))
    worker().run_once()
    assert rows(engine, CaseMemory) == [] and len(deletions(engine)) == 1
    remembered("also old", timedelta(days=400))
    for _ in range(3):
        worker().run_once()
    assert len(rows(engine, CaseMemory)) == 1 and len(deletions(engine)) == 1
    real = case_repository.clock
    monkeypatch.setattr(
        case_repository, "clock", lambda session: real(session) + timedelta(days=1, minutes=1)
    )
    worker().run_once()
    assert rows(engine, CaseMemory) == [] and len(deletions(engine)) == 2


def test_the_worker_uses_the_settings(engine, remembered, called, worker):
    remembered("ten days old", timedelta(days=10))
    called(timedelta(days=10))
    settings = make_settings(memory_keep_days=9, tool_call_keep_days=11)
    worker(periods=KeepPeriods.of(settings)).run_once()
    assert rows(engine, CaseMemory) == [] and len(rows(engine, ToolCall)) == 1


def test_two_workers_at_once(engine, remembered, called, worker, delete_old, caplog):
    for round_ in range(10):
        for _ in range(5):
            remembered("old", timedelta(days=400))
            called(timedelta(days=100))
        remembered("new", timedelta(days=round_))
        results = run_together(*[delete_old] * 4)
        assert sorted(results) == [False, False, False, True]
        assert {entry.solution for entry in rows(engine, CaseMemory)} == {"new"}
        assert rows(engine, ToolCall) == []
        assert [a.details["memory_entries"] for a in deletions(engine)] == [5]
        base.change.__wrapped__(engine)(text("TRUNCATE audit_events"))
    run_together(*[lambda: worker().run_once()] * 4)
    assert len(deletions(engine)) == 1
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


def test_while_a_case_is_reopened(engine, asker, remembered, delete_old):
    """Both delete the same entry. Neither fails."""
    for _ in range(10):
        remembered("old", timedelta(days=400))
        (entry,) = rows(engine, CaseMemory)

        def forget(case_id=entry.case_id):
            with Session(engine) as session:
                retention.memory_repository.forget(session, case_id)
                session.commit()

        assert run_together(forget, delete_old)[1] is True
        assert rows(engine, CaseMemory) == []
        base.change.__wrapped__(engine)(text("TRUNCATE audit_events"))


def test_a_failure_deletes_nothing_and_is_tried_again(
    engine, remembered, called, worker, monkeypatch
):
    remembered("old", timedelta(days=400))
    called(timedelta(days=100))
    broken = worker()

    def fail(*_args):
        raise RuntimeError("the database refused")

    with monkeypatch.context() as patch:
        patch.setattr(tool_call_repository, "delete_old", fail)
        broken.run_once()
    assert len(rows(engine, CaseMemory)) == len(rows(engine, ToolCall)) == 1
    assert deletions(engine) == []
    worker().run_once()
    assert rows(engine, CaseMemory) == rows(engine, ToolCall) == []


def test_tool_calls_are_never_kept_shorter_than_a_week():
    with pytest.raises(ValidationError, match="tool_call_keep_days"):
        make_settings(tool_call_keep_days=6)
    assert KeepPeriods.of(make_settings()) == DEFAULT_PERIODS
    assert DEFAULT_PERIODS == KeepPeriods(
        timedelta(days=365), timedelta(days=90), timedelta(days=90)
    )


def test_other_runs_do_not_keep_a_call(engine, asker, called, delete_old, change):
    """Only the call of this very run and person counts, not a similar one."""
    with Session(engine) as session:
        run = DraftRun(
            case_id=asker.case.id,
            requested_by_user_id=asker.other.id,
            kind="refund",
            provider="fake",
            model="m",
            prompt_version=1,
        )
        session.add(run)
        session.commit()
        key = refund_runs.request_key(run.id)
    called(timedelta(days=100), key)  # of another person
    assert delete_old()
    assert rows(engine, ToolCall) == []
