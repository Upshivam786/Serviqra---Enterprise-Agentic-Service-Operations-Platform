"""What the database itself refuses for drafts, whatever the code does (migration 0007)."""

import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    ApprovalRequest,
    CaseNote,
    CaseVisibility,
    Customer,
    DocumentChunk,
    Draft,
    DraftCitation,
    DraftDecision,
    DraftOutcome,
    DraftPart,
    DraftRun,
    DraftRunStatus,
    DraftStatus,
    DraftStep,
    HandoverReason,
    ModelCall,
    Order,
    RejectionReason,
    RoleName,
    RunKind,
)
from app.services.seed import seed
from tests.integration.test_knowledge_schema import V, make_document, make_version

R = DraftRunStatus
FINISHED = {R.READY, R.HANDED_OVER, R.FAILED, R.STOPPED}
ALLOWED = {
    R.QUEUED: {R.RUNNING, R.FAILED, R.STOPPED},
    R.RUNNING: {R.QUEUED, R.WAITING_FOR_APPROVAL, *FINISHED},
    R.WAITING_FOR_APPROVAL: {R.RUNNING, R.FAILED, R.STOPPED},
}


def move(session, run, status):
    """One step, with everything that this step also sets."""
    if status is R.RUNNING:
        run.attempts += 1
    run.status = status
    if status in FINISHED:
        run.finished_at = datetime.now(UTC)
    if status is R.FAILED:
        run.failure_code = "attempts_used"
    if status is R.STOPPED:
        run.stopped_by_user_id = run.requested_by_user_id
    session.flush()


def make_run(session, case, user, status=R.QUEUED, kind=RunKind.DRAFT):
    run = DraftRun(
        case_id=case.id,
        requested_by_user_id=user.id,
        provider="fake",
        model="fake-1",
        prompt_version=1,
        kind=kind,
    )
    session.add(run)
    session.flush()
    if status is not R.QUEUED:
        move(session, run, R.RUNNING)
    if status in FINISHED or status is R.WAITING_FOR_APPROVAL:
        move(session, run, status)
    return run


def make_draft(session, case, user, status=R.READY, **values):
    run = make_run(session, case, user, status)
    values = {
        "category": "general_inquiry",
        "priority": "low",
        "summary": "Text",
        "reply": "Hello",
        "case_version": 1,
    } | values
    draft = Draft(run_id=run.id, **values)
    session.add(draft)
    session.flush()
    return draft


def make_request(session, case, user):
    order = session.scalars(select(Order).where(Order.customer_id == case.customer_id)).first()
    now = datetime.now(UTC)
    request = ApprovalRequest(
        action_type="create_refund_request",
        action_payload={"reason_code": "return"},
        case_id=case.id,
        order_id=order.id,
        amount=order.amount,
        currency=order.currency,
        reason="Text",
        outside_window=False,
        requested_by_user_id=user.id,
        created_at=now,
        overdue_after=now + timedelta(hours=1),
        expires_at=now + timedelta(hours=2),
    )
    session.add(request)
    session.flush()
    return request


def refused(session, change, message):
    with pytest.raises(IntegrityError, match=message), session.begin_nested():
        change()
        session.flush()
    session.expire_all()


def refused_sql(session, sql, message, **values):
    refused(session, lambda: session.execute(text(sql), values), message)


@pytest.fixture
def case(world):
    return world.cases["a_agent"]


@pytest.fixture
def agent(world):
    return world.users["agent"]


# --- Runs -----------------------------------------------------------------------


@pytest.mark.parametrize("old", R)
@pytest.mark.parametrize("new", R)
def test_only_the_approved_state_changes(session, case, agent, old, new):
    run = make_run(session, case, agent, kind=RunKind.REFUND)
    if old is not R.QUEUED:
        move(session, run, R.RUNNING)
        run.approval_request_id = make_request(session, case, agent).id
    if old not in (R.QUEUED, R.RUNNING):
        move(session, run, old)
    if old is new:
        return
    if new in ALLOWED.get(old, set()):
        move(session, run, new)
        assert session.scalar(select(DraftRun.status)) is new
    else:
        refused(session, lambda: move(session, run, new), "draft_runs|draft run")


def test_a_run_asks_for_one_approval_of_its_own(session, world, case, agent):
    def link(run, request):
        def change():
            run.approval_request_id = request.id

        return change

    draft = make_run(session, case, agent)
    own = make_request(session, case, agent)
    refused(session, link(draft, own), "approval_only_for_refunds")
    move(session, draft, R.FAILED)

    run = make_run(session, case, agent, R.RUNNING, RunKind.REFUND)
    refused(session, lambda: move(session, run, R.WAITING_FOR_APPROVAL), "waits_for_its_approval")
    colleague = make_request(session, world.cases["b_teammate"], world.users["teammate"])
    refused(session, link(run, colleague), "of its own case and person")
    link(run, own)()
    session.flush()
    for other in (None, colleague.id):
        refused(session, lambda other=other: setattr(run, "approval_request_id", other), "one appr")
    refused(session, lambda: setattr(run, "kind", RunKind.DRAFT), "cannot change")


def test_a_waiting_run_is_unfinished(session, case, agent):
    run = make_run(session, case, agent, R.RUNNING, RunKind.REFUND)
    run.approval_request_id = make_request(session, case, agent).id
    move(session, run, R.WAITING_FOR_APPROVAL)
    refused(session, lambda: make_run(session, case, agent), "uq_draft_runs_case_id_unfinished")


def test_a_case_has_one_unfinished_run(session, case, agent):
    run = make_run(session, case, agent)
    refused(session, lambda: make_run(session, case, agent), "uq_draft_runs_case_id_unfinished")
    move(session, run, R.RUNNING)
    refused(session, lambda: make_run(session, case, agent), "uq_draft_runs_case_id_unfinished")
    move(session, run, R.READY)
    make_run(session, case, agent)


@pytest.mark.parametrize(
    "change",
    ["requested_by_user_id = :other", "model = 'x'", "provider = 'x'", "prompt_version = 2"],
)
def test_what_was_asked_for_never_changes(session, world, case, agent, change):
    make_run(session, case, agent)
    other = world.users["manager"].id
    sql = f"UPDATE draft_runs SET {change}"  # noqa: S608 (fixed text)
    refused_sql(session, sql, "cannot change", **({"other": other} if ":other" in sql else {}))


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE draft_runs SET failure_code = 'x'",
        "UPDATE draft_runs SET worked_ms = -1",
        "UPDATE draft_runs SET finished_at = now()",
        "UPDATE draft_runs SET status = 'running'",  # without an attempt
        "UPDATE draft_runs SET step = 'x'",
        "DELETE FROM draft_runs",
    ],
)
def test_impossible_runs(session, case, agent, sql):
    make_run(session, case, agent)
    refused_sql(session, sql, "draft_runs|draft runs")


# --- Drafts ---------------------------------------------------------------------


def test_a_draft_needs_a_finished_run_and_each_run_has_one(session, case, agent):
    run = make_run(session, case, agent, R.RUNNING)
    refused(
        session,
        lambda: session.add(Draft(run_id=run.id, case_version=1)),
        "saved when its run ends",
    )
    draft = make_draft_of(session, run)
    refused(session, lambda: session.add(Draft(run_id=draft.run_id, case_version=1)), "uq_drafts")


def make_draft_of(session, run):
    move(session, run, R.READY)
    draft = Draft(run_id=run.id, case_version=1)
    session.add(draft)
    session.flush()
    return draft


def test_nothing_handed_over_holds_a_reply(session, case, agent):
    refused(
        session,
        lambda: make_draft(
            session, case, agent, R.HANDED_OVER, handover_reason=HandoverReason.NOT_ANSWERED
        ),
        "no_reply_when_handed_over",
    )


@pytest.mark.parametrize(
    "change",
    [
        "reply = 'Other'",
        "reply = NULL",
        "summary = 'Other'",
        "category = 'account_access'",
        "priority = 'high'",
        "questions = '[1]'",
        "case_version = 2",
        "priority_reason = 'Other'",
        "status = 'open', closed_at = now()",
    ],
)
def test_a_saved_draft_never_changes(session, case, agent, change):
    make_draft(session, case, agent)
    refused_sql(session, f"UPDATE drafts SET {change}", "cannot|closed_at")  # noqa: S608
    refused_sql(session, "DELETE FROM drafts", "cannot be deleted")


@pytest.mark.parametrize("status", set(DraftStatus) - {DraftStatus.OPEN})
def test_a_closed_draft_only_loses_its_texts(session, case, agent, status):
    draft = make_draft(session, case, agent)
    draft.status, draft.closed_at = status, datetime.now(UTC)
    session.flush()
    refused_sql(session, "UPDATE drafts SET status = 'open', closed_at = NULL", "cannot change")
    refused_sql(session, "UPDATE drafts SET reply = 'Other'", "cannot change")
    session.execute(text("UPDATE drafts SET reply = NULL, summary = NULL, questions = '[]'"))
    refused_sql(session, "UPDATE drafts SET reply = 'Back again'", "cannot change")


# --- Citations ------------------------------------------------------------------


def test_citations_name_a_passage_of_their_version(session, case, agent, make_user):
    admin = make_user(RoleName.ADMINISTRATOR, email="uploader@example.com")
    versions = [
        make_version(session, make_document(session, admin, title), admin) for title in ("A", "B")
    ]
    chunk = DocumentChunk(
        version_id=versions[0].id,
        position=0,
        section="A",
        start_offset=0,
        end_offset=9,
        text="Some text",
    )
    session.add(chunk)
    session.flush()
    assert versions[0].status is V.UPLOADED
    draft = make_draft(session, case, agent)

    def cite(version=versions[0], quotation="x" * 20):
        session.add(
            DraftCitation(
                draft_id=draft.id,
                question=0,
                chunk_id=chunk.id,
                version_id=version.id,
                quotation=quotation,
            )
        )
        session.flush()

    refused(session, lambda: cite(versions[1]), "passage of its version")
    refused(session, lambda: cite(quotation="x" * 19), "quotation_length")
    refused(session, lambda: cite(quotation="x" * 401), "quotation_length")
    cite()
    cite(quotation="x" * 400)
    refused_sql(session, "UPDATE draft_citations SET quotation = repeat('y', 30)", "cannot change")
    refused_sql(session, "DELETE FROM draft_citations", "cannot change")


# --- Decisions ------------------------------------------------------------------


def decide(session, draft, user, outcome=DraftOutcome.ACCEPTED, part=DraftPart.CLASSIFICATION, **v):
    if outcome is DraftOutcome.REJECTED:
        v = {"reason": RejectionReason.WRONG_FACTS} | v
    if outcome is DraftOutcome.EDITED:
        v = {"changed_share": "0.5"} | v
    session.add(
        DraftDecision(
            draft_id=draft.id, part=part, outcome=outcome, decided_by_user_id=user.id, **v
        )
    )
    session.flush()


def test_an_accepted_reply_is_always_a_note(session, case, agent):
    draft = make_draft(session, case, agent)
    note = CaseNote(
        case_id=case.id,
        author_user_id=agent.id,
        visibility=CaseVisibility.CUSTOMER,
        body="Hello",
    )
    session.add(note)
    session.flush()
    reply = {"part": DraftPart.REPLY}
    for outcome in (DraftOutcome.ACCEPTED, DraftOutcome.EDITED):
        refused(session, lambda o=outcome: decide(session, draft, agent, o, **reply), "note_match")
    for bad in (
        {"outcome": DraftOutcome.REJECTED, "note_id": note.id},
        {"outcome": DraftOutcome.REJECTED, "reason": None},
        {"outcome": DraftOutcome.EDITED, "note_id": note.id, "changed_share": None},
        {"outcome": DraftOutcome.EDITED, "note_id": note.id, "changed_share": "1.001"},
    ):
        refused(session, lambda b=bad: decide(session, draft, agent, **reply, **b), "draft_dec")
    decide(session, draft, agent, **reply, note_id=note.id)
    refused_sql(session, "UPDATE draft_decisions SET outcome = 'rejected'", "cannot change")
    refused_sql(session, "DELETE FROM draft_decisions", "cannot change")


@pytest.mark.parametrize(
    ("values", "part"),
    [
        ({"reply": None}, DraftPart.REPLY),
        ({"category": None, "priority": None}, DraftPart.CLASSIFICATION),
    ],
)
def test_what_a_draft_does_not_hold_cannot_be_decided(session, case, agent, values, part):
    draft = make_draft(session, case, agent, **values)
    refused(
        session, lambda: decide(session, draft, agent, DraftOutcome.REJECTED, part), "open draft"
    )


@pytest.mark.parametrize("status", set(DraftStatus) - {DraftStatus.OPEN})
def test_only_an_open_draft_can_be_decided(session, case, agent, status):
    draft = make_draft(session, case, agent)
    draft.status, draft.closed_at = status, datetime.now(UTC)
    session.flush()
    refused(session, lambda: decide(session, draft, agent), "open draft")


@pytest.mark.parametrize("second", [DraftOutcome.ACCEPTED, DraftOutcome.REJECTED])
def test_of_two_decisions_at_once_exactly_one_is_saved(engine, live, second):
    """Two people accept, or one accepts and one rejects, in transactions of their own."""
    with Session(engine, expire_on_commit=False) as session:
        draft = make_draft(session, live.case, live.agents[0])
        session.commit()
    both_wrote, saved, failed = threading.Barrier(2, timeout=10), [], []

    def run(user, outcome):
        with Session(engine) as session:
            both_wrote.wait()
            try:
                decide(session, draft, user, outcome)
                session.commit()
                saved.append(outcome)
            except IntegrityError as exc:
                failed.append(exc.orig.diag.constraint_name)

    threads = [
        threading.Thread(target=run, args=args)
        for args in ((live.agents[0], DraftOutcome.ACCEPTED), (live.agents[1], second))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert failed == ["uq_draft_decisions_draft_id_part"] and len(saved) == 1
    with Session(engine) as session:
        assert session.scalars(select(DraftDecision.outcome)).all() == saved


# --- Calls ----------------------------------------------------------------------


def test_a_finished_call_never_changes(session, case, agent):
    run = make_run(session, case, agent, R.RUNNING)
    now = datetime.now(UTC)
    call = ModelCall(
        run_id=run.id,
        step=DraftStep.CLASSIFY,
        provider="fake",
        model="m",
        cost="0.002",
        started_at=now,
    )
    session.add(call)
    session.flush()
    for sql in (
        "UPDATE model_calls SET cost = -1",
        "UPDATE model_calls SET outcome = 'answered'",  # without the time
        "UPDATE model_calls SET run_id = gen_random_uuid()",
        "UPDATE model_calls SET step = 'summarize'",
        "DELETE FROM model_calls",
    ):
        refused_sql(session, sql, "model_calls|model call")
    call.cost, call.outcome, call.finished_at = "0.001", "answered", now
    session.flush()
    refused_sql(session, "UPDATE model_calls SET cost = 0", "finished model call cannot change")


# --- Sample customers -----------------------------------------------------------


def test_only_seeded_customers_are_samples(session, shop):
    """Also those loaded before the mark existed, and nobody else's record."""
    seed(session)
    session.execute(text("UPDATE customers SET is_sample = false"))
    taken = session.scalars(select(Customer).where(Customer.name == "Customer 3")).one()
    taken.email = "someone.else@example.com"  # no longer the record that `seed` made
    session.add(Customer(id=uuid4(), name="Customer 1", email="real@example.com"))
    session.commit()
    assert seed(session) == (0, 0)
    session.expire_all()
    marked = session.scalars(select(Customer.email).where(Customer.is_sample)).all()
    assert len(marked) == 9 and all(email != taken.email for email in marked)
    assert not shop.a.customer.is_sample
