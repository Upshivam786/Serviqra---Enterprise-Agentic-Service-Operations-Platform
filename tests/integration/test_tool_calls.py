"""Tool calls are applied exactly once: repeats, races, timeouts and failures (D36).

These tests commit for real, each call in a session of its own.
"""

import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import db
from app.db import TimeLimitExceededError
from app.models import (
    ApprovalRequest,
    AuditEvent,
    Case,
    CaseEvent,
    CaseNote,
    CaseStatus,
    ToolCall,
)
from app.services import case_assignment
from app.services.case_lifecycle import escalate_case
from app.tools import runner as runner_module
from app.tools.runner import ToolContext, ToolRunner
from tests.integration import test_approvals as base
from tests.integration import test_refunds as refunds_tests
from tests.integration.test_case_assignment import run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_tools import arguments_for, name_of
from tests.unit.test_approval_policy import RULES

working, break_writes = base.working, refunds_tests.break_writes
WRITES = [
    "note",
    "reply",
    "update_case_status",
    "assign_case",
    "escalate_case",
    "create_refund_request",
]
every_write = pytest.mark.parametrize("tool", WRITES)


@pytest.fixture
def make_runner(engine):
    def make(session_class=Session, timeout=15.0, key=b"k" * 32):
        return ToolRunner(
            lambda: session_class(engine, expire_on_commit=False),
            RULES,
            hash_key=key,
            timeout_seconds=timeout,
        )

    return make


@pytest.fixture
def subject(working):
    """The live case, in progress with the first agent, about an order never delivered."""
    return SimpleNamespace(
        id=working.case.id, order_id=working.order.id, version=working.version, live=working
    )


def call(runner, subject, tool, request_id, user=None, **changes):
    user = user or subject.live.manager
    arguments = arguments_for(tool, subject, **changes)
    return runner.call(ToolContext(user.id, request_id), name_of(tool), arguments)


def state(engine):
    """Everything a call may change, except the audit records of the calls themselves."""
    with Session(engine) as session:
        cases = session.execute(
            select(
                Case.id, Case.status, Case.version, Case.team_id, Case.assigned_to_user_id
            ).order_by(Case.id)
        ).all()
        numbers = {
            model.__tablename__: session.scalar(select(func.count()).select_from(model))
            for model in (CaseEvent, CaseNote, ApprovalRequest, ToolCall)
        }
        numbers["audit"] = session.scalar(
            select(func.count()).select_from(AuditEvent).where(AuditEvent.action != "tool.called")
        )
        return cases, numbers


def outcomes(engine, request_id):
    with Session(engine) as session:
        query = select(AuditEvent.details["outcome"].astext).where(
            AuditEvent.action == "tool.called", AuditEvent.entity_id == request_id
        )
        return sorted(session.scalars(query))


# --- Repeats --------------------------------------------------------------------


@every_write
def test_a_repeated_call_is_applied_once(engine, subject, make_runner, tool):
    runner, request_id = make_runner(), uuid4()
    before = state(engine)
    first = call(runner, subject, tool, request_id)
    once = state(engine)
    assert first.error is None
    assert once != before and once[1]["tool_calls"] == 1
    for _ in range(2):
        assert call(runner, subject, tool, request_id) == first
    assert state(engine) == once
    assert outcomes(engine, request_id) == ["repeated", "repeated", "succeeded"]


@every_write
def test_a_repeat_after_the_case_changed_returns_the_first_result(
    engine, subject, make_runner, tool
):
    runner, request_id = make_runner(), uuid4()
    first = call(runner, subject, tool, request_id)
    with Session(engine) as session:
        session.execute(
            update(Case)
            .where(Case.id == subject.id)
            .values(version=Case.version + 5, status=CaseStatus.ESCALATED)
        )
        session.commit()
    changed = state(engine)
    assert call(runner, subject, tool, request_id) == first
    assert state(engine) == changed
    # A new request for the same thing is judged by the case as it is now.
    if tool not in ("note", "reply"):
        assert call(runner, subject, tool, uuid4()).error.code in {"stale_version", "approval_open"}


@every_write
def test_one_id_with_different_inputs_or_another_tool(engine, subject, make_runner, tool):
    runner, request_id = make_runner(), uuid4()
    assert call(runner, subject, tool, request_id).error is None
    once = state(engine)
    changes = {
        "note": {"text": "Other"},
        "reply": {"text": "Other"},
        "update_case_status": {"status": "resolved", "summary": "Done"},
        "assign_case": {"team_id": str(subject.live.team.id)},
        "escalate_case": {"reason": "Other"},
        "create_refund_request": {"reason": "Other"},
    }[tool]
    other_tool = "escalate_case" if tool != "escalate_case" else "note"
    for answer in (
        call(runner, subject, tool, request_id, **changes),
        call(runner, subject, other_tool, request_id),
    ):
        assert (answer.error.code, answer.error.retry) == ("request_id_reused", "no")
    assert state(engine) == once


def test_the_same_id_from_two_users_is_two_calls(engine, subject, make_runner):
    runner, request_id = make_runner(), uuid4()
    first = call(runner, subject, "note", request_id)
    second = call(runner, subject, "note", request_id, user=subject.live.agents[0])
    assert first.error is second.error is None
    assert first.result["note_id"] != second.result["note_id"]
    assert state(engine)[1]["tool_calls"] == 2


def test_equal_inputs_in_another_spelling_are_the_same_call(engine, subject, make_runner):
    runner, context = make_runner(), ToolContext(subject.live.manager.id, uuid4())
    arguments = arguments_for("update_case_status", subject)
    first = runner.call(context, "update_case_status", arguments)
    spelled = dict(reversed(arguments.items())) | {
        "case_id": str(subject.id).upper(),
        "summary": None,
    }
    assert first.error is None
    assert runner.call(context, "update_case_status", spelled) == first


def test_the_saved_hash_is_keyed_and_the_result_holds_no_text(engine, subject, make_runner):
    call(make_runner(), subject, "note", uuid4())
    call(make_runner(key=b"x" * 32), subject, "note", uuid4())
    with Session(engine) as session:
        calls = session.scalars(select(ToolCall)).all()
    assert len({saved.input_hash for saved in calls}) == 2
    assert all(set(c.result) == {"case_id", "status", "version", "note_id"} for c in calls)
    assert "Synthetic" not in json.dumps([c.result for c in calls])


def test_reads_are_not_saved(engine, subject, make_runner):
    runner, request_id = make_runner(), uuid4()
    for tool in ("get_case_details", "get_order_status", "get_customer_profile"):
        assert call(runner, subject, tool, request_id).error is None
    assert state(engine)[1]["tool_calls"] == 0


def test_a_failed_call_can_be_tried_again_with_its_id(engine, subject, make_runner):
    runner, request_id = make_runner(), uuid4()
    refused = call(runner, subject, "escalate_case", request_id, version=subject.version + 1)
    assert refused.error.code == "stale_version"
    assert state(engine)[1]["tool_calls"] == 0
    assert call(runner, subject, "escalate_case", request_id).error is None


def test_the_database_itself_refuses_a_second_row(engine, subject):
    with Session(engine) as session:
        for _ in range(2):
            session.add(
                ToolCall(
                    user_id=subject.live.manager.id,
                    request_id=subject.id,
                    input_hash="0" * 64,
                    result={},
                )
            )
        with pytest.raises(IntegrityError, match="uq_tool_calls_user_id_request_id"):
            session.commit()


# --- Two calls at the same time -------------------------------------------------


def wait_for_a_lock(engine):
    with engine.connect() as observer:
        for _ in range(500):
            if observer.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                    "AND datname = current_database()"
                )
            ):
                return
            observer.rollback()
            time.sleep(0.01)
    raise AssertionError("the second call never waited")


@every_write
def test_two_simultaneous_calls_with_one_id(engine, subject, make_runner, tool):
    """The second starts before the first commits, and waits for it."""

    class Held(Session):
        def commit(self):
            self.flush()
            wait_for_a_lock(engine)
            super().commit()

    request_id = uuid4()

    def second():
        with engine.connect() as observer:
            for _ in range(500):
                if observer.scalar(
                    text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND granted")
                ):
                    break
                observer.rollback()
                time.sleep(0.01)
        return call(make_runner(), subject, tool, request_id)

    first, repeat = run_together(lambda: call(make_runner(Held), subject, tool, request_id), second)
    assert first.error is None
    assert repeat == first
    assert state(engine)[1]["tool_calls"] == 1
    assert outcomes(engine, request_id) == ["repeated", "succeeded"]


def test_a_call_that_waits_too_long_can_be_retried(engine, subject, make_runner, monkeypatch):
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    before, request_id = state(engine), uuid4()
    with engine.connect() as blocker:
        blocker.execute(select(Case.id).where(Case.id == subject.id).with_for_update())
        answer = call(make_runner(), subject, "note", request_id)
        blocker.rollback()
    assert (answer.error.code, answer.error.retry) == ("concurrent_update", "same_request")
    assert state(engine) == before
    assert call(make_runner(), subject, "note", request_id).error is None


# --- Timeouts -------------------------------------------------------------------


@every_write
def test_a_timeout_before_the_save_changes_nothing(engine, subject, make_runner, tool):
    class Slow(Session):
        def commit(self):
            self.flush()  # everything is written, but not yet committed
            time.sleep(0.6)
            super().commit()

    before, request_id = state(engine), uuid4()
    answer = call(make_runner(Slow, timeout=0.5), subject, tool, request_id)
    assert (answer.error.code, answer.error.retry) == ("timeout", "same_request")
    assert state(engine) == before
    # The repeat is the first to be applied.
    assert call(make_runner(), subject, tool, request_id).error is None
    assert state(engine)[1]["tool_calls"] == 1


@every_write
def test_a_timeout_after_the_save_is_answered_by_a_repeat(engine, subject, make_runner, tool):
    class AnswerLost(Session):
        def commit(self):
            super().commit()
            if self.scalar(select(func.count()).select_from(ToolCall)):
                raise TimeLimitExceededError

    request_id = uuid4()
    answer = call(make_runner(AnswerLost), subject, tool, request_id)
    assert (answer.error.code, answer.error.retry) == ("timeout", "same_request")
    saved = state(engine)
    assert saved[1]["tool_calls"] == 1
    repeat = call(make_runner(), subject, tool, request_id)
    assert repeat.error is None and repeat.result["case_id"] == str(subject.id)
    assert state(engine) == saved


def test_the_database_cancels_a_statement_that_takes_too_long(engine, subject, make_runner):
    """Waiting for a lock counts too, although the lock timeout is longer."""
    before, started = state(engine), time.monotonic()
    with engine.connect() as blocker:
        blocker.execute(select(Case.id).where(Case.id == subject.id).with_for_update())
        answer = call(make_runner(timeout=0.5), subject, "note", uuid4())
        blocker.rollback()
    assert answer.error.code == "timeout"
    assert time.monotonic() - started < 2
    assert state(engine) == before


def test_many_short_statements_share_one_limit(engine, subject, make_runner, monkeypatch):
    """Each statement alone would fit in the limit."""

    def slow_change(session, *_args, **_kwargs):
        for _ in range(20):
            session.execute(text("SELECT pg_sleep(0.3)"))

    monkeypatch.setattr("app.services.case_notes.add_internal_note", slow_change)
    started = time.monotonic()
    answer = call(make_runner(timeout=0.7), subject, "note", uuid4())
    assert answer.error.code == "timeout"
    assert time.monotonic() - started < 1.5


def test_waiting_for_a_connection_is_limited_too(settings, subject, monkeypatch):
    monkeypatch.setattr(db, "POOL_TIMEOUT_SECONDS", 0.3)
    engine = db.build_engine(settings)
    held = [engine.connect() for _ in range(15)]  # all that the pool gives out
    try:
        runner = ToolRunner.of(settings, db.build_session_factory(engine))
        started = time.monotonic()
        answer = call(runner, subject, "note", uuid4())
        assert time.monotonic() - started < 2
        assert (answer.error.code, answer.error.retry) == ("unavailable", "same_request")
    finally:
        for connection in held:
            connection.close()
        engine.dispose()


def test_the_limit_does_not_outlive_the_call(engine, subject, make_runner):
    assert call(make_runner(timeout=5), subject, "note", uuid4()).error is None
    with engine.connect() as connection:
        assert connection.scalar(text("SHOW statement_timeout")) == "0"


# --- Failures -------------------------------------------------------------------


@every_write
@pytest.mark.parametrize("table", ["tool_calls", "case_events", "audit_events"])
def test_a_failure_while_saving_rolls_back_everything(
    engine, subject, make_runner, break_writes, tool, table
):
    before, request_id = state(engine), uuid4()
    break_writes.table(table)
    answer = call(make_runner(), subject, tool, request_id)
    break_writes.repair()
    assert (answer.error.code, answer.error.retry) == ("internal_error", "no")
    assert "disk full" not in answer.model_dump_json()
    assert state(engine) == before
    assert call(make_runner(), subject, tool, request_id).error is None
    assert state(engine)[1]["tool_calls"] == 1


def test_a_service_cannot_commit_on_its_own(engine, subject, make_runner, monkeypatch):
    """Otherwise a change could be saved without the row that prevents its repeat."""

    def commits(session, caller, case_id, *, body):
        session.execute(update(Case).where(Case.id == case_id).values(subject="Changed"))
        session.commit()

    monkeypatch.setattr("app.services.case_notes.add_internal_note", commits)
    assert call(make_runner(), subject, "note", uuid4()).error.code == "internal_error"
    with Session(engine) as session:
        assert session.get_one(Case, subject.id).subject == "Parcel"


def test_services_still_commit_on_their_own_afterwards(engine, subject, make_runner):
    """Joining the outer transaction must end with the call, also when it failed."""
    call(make_runner(), subject, "note", uuid4(), text=" ")
    in_own_session(
        engine,
        subject.live.manager,
        escalate_case,
        subject.id,
        version=subject.version,
        reason="Angry",
    )()
    assert state(engine)[0] != [] and state(engine)[1]["tool_calls"] == 0
    with Session(engine) as session:
        assert session.get_one(Case, subject.id).status is CaseStatus.ESCALATED


def test_a_database_that_is_away(subject, caplog):
    away = create_engine("postgresql+psycopg://nobody@127.0.0.1:1/none")
    runner = ToolRunner(lambda: Session(away), RULES, hash_key=b"k" * 32, timeout_seconds=5)
    answer = call(runner, subject, "note", uuid4())
    assert (answer.error.code, answer.error.retry) == ("unavailable", "same_request")
    assert "127.0.0.1" not in answer.model_dump_json()
    # The audit record could not be written either: say so, without details.
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        "tool call not audited"
    ]


def test_an_unexpected_error_reveals_nothing(engine, subject, make_runner, monkeypatch, caplog):
    def explode(*_args, **_kwargs):
        raise ValueError("SELECT secret FROM users")

    monkeypatch.setattr("app.services.case_notes.add_internal_note", explode)
    before = state(engine)
    answer = call(make_runner(), subject, "note", uuid4())
    assert answer.error.model_dump() == {
        "code": "internal_error",
        "message": "The call could not be completed.",
        "retry": "no",
        "fields": [],
        "retry_after_seconds": None,
    }
    assert "secret" not in caplog.text + "".join(str(vars(r)) for r in caplog.records)
    assert state(engine) == before


@pytest.mark.parametrize("repeated", [False, True])
def test_a_user_who_loses_their_role_while_waiting(
    engine, subject, make_runner, monkeypatch, repeated
):
    """The caller is read again after waiting for their other call with the same ID."""
    repository, request_id = runner_module.tool_calls.tool_call_repository, uuid4()
    if repeated:
        assert call(make_runner(), subject, "note", request_id).error is None
    real_lock = repository.lock

    def lock_then_lose_the_role(session, user_id, request_id):
        real_lock(session, user_id, request_id)
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM user_roles WHERE user_id = :id"), {"id": user_id})

    monkeypatch.setattr(repository, "lock", lock_then_lose_the_role)
    before = state(engine)
    assert call(make_runner(), subject, "note", request_id).error.code == "case_not_found"
    assert state(engine) == before
