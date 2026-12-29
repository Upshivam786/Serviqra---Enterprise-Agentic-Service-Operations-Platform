"""The pause, the decision of a manager, and what the AI drafts then (Phase 6, slice 4).

The request is the truth. Whatever happens to workers, keys or models during the
pause, there is one request, at most one refund and one draft. All with real commits.
"""

import json
import logging
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.core.logging import JsonFormatter
from app.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditEvent,
    Case,
    CaseEvent,
    CaseNote,
    CasePriority,
    CaseStatus,
    Customer,
    Draft,
    DraftRunStatus,
    DraftStatus,
    DraftStep,
    HandoverReason,
    ModelCall,
    Order,
    RefundReason,
    RoleName,
    SimulatedRefund,
)
from app.repositories.users import get_role
from app.services import approvals, drafts, refund_outcome, refund_runs, refunds
from app.services.case_assignment import assign_case
from app.services.case_edits import edit_case
from app.services.case_lifecycle import escalate_case
from app.services.case_notes import add_internal_note, add_reply
from app.services.draft_limits import DraftLimits
from app.services.draft_policy import CLAIM
from app.services.errors import OwnProposalError
from app.workflows import refunding
from tests.integration import test_draft_decisions as decisions
from tests.integration import test_refund_runs as base
from tests.integration.test_case_assignment import run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_drafting import lose, only_run, rows, saved_steps
from tests.integration.test_refunds import CrashError, Provider, in_session
from tests.unit.test_approval_policy import RULES

desk, work, later, change = base.desk, base.work, base.later, base.change
library, qdrant, asker, start, go = base.library, base.qdrant, base.asker, base.start, base.go
app_settings, http, auth_with = decisions.app_settings, decisions.http, decisions.auth_with
Chat, dying, requests, assert_waiting = base.Chat, base.dying, base.requests, base.assert_waiting
A, H, R, S = ApprovalStatus, HandoverReason, DraftRunStatus, CaseStatus
NOTE = "Manager remark 3K9: do not tell the customer"
MADE = (
    "Your refund of INR 1,299.00 for order ORD-1001 was made.\n"
    "If you have any questions, please reply to this message."
)
REFUSED = (
    "We checked your request and cannot refund order ORD-1001.\n"
    "If you have any questions, please reply to this message."
)


@pytest.fixture
def paused(engine, asker, start, go):
    """A run that asked, and waits for the manager."""
    start()
    go()
    assert_waiting(engine)
    return asker


@pytest.fixture
def as_user(engine, paused):
    def as_user(user, operation, *args, **kwargs):
        return in_own_session(engine, user, operation, *args, **kwargs)()

    return as_user


@pytest.fixture
def decide(engine, paused, http, auth_with):
    """Approve or reject through the API, as the manager."""

    def decide(verb, user=None, **body):
        (request,) = requests(engine)
        url = f"/api/v1/approvals/{request.id}/{verb}"
        return http.post(url, json={"note": NOTE} | body, headers=auth_with(user or paused.manager))

    return decide


@pytest.fixture
def shown(engine, paused, http, auth_with):
    """The request and the draft, as the API shows them."""

    def shown(what="approval", user=None):
        (request,) = requests(engine)
        run = only_run(engine)
        url = {
            "approval": f"/api/v1/approvals/{request.id}",
            "draft": f"/api/v1/cases/{run.case_id}/drafts/{run.id}",
        }[what]
        response = http.get(url, headers=auth_with(user or paused.agent))
        assert response.status_code == 200, response.text
        return response.json()

    return shown


def version_of(engine, case_id):
    with Session(engine) as session:
        return session.get_one(Case, case_id).version


def end_as(engine, decide, as_user, paused, change, later, status):
    """Bring the request to this end, as people and the workers do."""
    (request,) = requests(engine)
    if status is A.EXECUTED:
        assert decide("approve").json()["status"] == "executed"
    elif status is A.REJECTED:
        assert decide("reject").status_code == 200
    elif status is A.CANCELLED:
        as_user(paused.manager, approvals.cancel_request, request.id)
    elif status is A.EXPIRED:
        later(timedelta(hours=73))
        assert in_session(engine, approvals.expire_request, request.id)
    else:
        approve = (approvals.approve_request, RULES, request.id)
        as_user(paused.manager, *approve, note=NOTE)
        change(update(Order).values(amount=Order.amount + 1))  # so it certainly fails
        in_session(engine, refunds.run_refund, RULES, Provider(engine), request.id)
    (request,) = requests(engine)
    assert request.status is status


def assert_outcome(engine, reply=None, handover=None):
    """One request, one draft, nothing sent, and a refund only if one was approved."""
    run = only_run(engine)
    assert run.status is (R.READY if reply else R.HANDED_OVER) and run.failure_code is None
    (draft,) = rows(engine, Draft)
    assert (draft.reply, draft.handover_reason) == (reply, handover)
    (request,) = requests(engine)
    made = request.status is A.EXECUTED
    assert len(rows(engine, SimulatedRefund)) == made
    assert [order.refunded for order in rows(engine, Order)] == [made]
    assert saved_steps(engine) == 0
    assert not any("refund of INR" in note.body for note in rows(engine, CaseNote))
    return draft


# --- Every result ---------------------------------------------------------------

RESULTS = {
    A.EXECUTED: (MADE, None),
    A.REJECTED: (REFUSED, None),
    A.EXPIRED: (None, H.APPROVAL_EXPIRED),
    A.CANCELLED: (None, H.APPROVAL_CANCELLED),
    A.FAILED: (None, H.REFUND_FAILED),
}


@pytest.mark.parametrize("status", RESULTS)
def test_every_result(engine, paused, go, decide, as_user, change, later, shown, status):
    calls = len(rows(engine, ModelCall))
    end_as(engine, decide, as_user, paused, change, later, status)
    assert go().requests == []  # no model after the pause
    assert_outcome(engine, *RESULTS[status])
    assert len(rows(engine, ModelCall)) == calls
    draft = shown("draft")
    assert "3K9" not in json.dumps(draft)  # the manager's note is not for the customer
    assert (draft["kind"], draft["state"], draft["outdated_reasons"]) == ("refund", "open", [])
    assert draft["approval_request_id"] == str(requests(engine)[0].id)
    assert draft["case_changes"] is None and draft["classification"] is None
    assert bool(draft["message"]) is (status not in (A.EXECUTED, A.REJECTED))
    go()
    assert_outcome(engine, *RESULTS[status])


def test_every_end_of_a_request_has_an_outcome():
    ends = set(A) - {A.PENDING, A.APPROVED, A.EXECUTING}
    said = {s for s in A if refund_outcome.message(s, order_number="1", amount=1, currency="INR")}
    assert said | set(refund_outcome.HANDOVERS) == ends and not said & set(refund_outcome.HANDOVERS)


def test_an_unknown_result_keeps_the_run_waiting(engine, paused, go, as_user, change):
    (request,) = requests(engine)
    as_user(paused.manager, approvals.approve_request, RULES, request.id, note=NOTE)
    lost = Provider(engine, after=TimeoutError())  # paid, but nobody heard the answer
    in_session(engine, refunds.run_refund, RULES, lost, request.id)
    assert requests(engine)[0].status is A.EXECUTING
    go()
    assert only_run(engine).status is R.WAITING_FOR_APPROVAL and rows(engine, Draft) == []
    for column in (ApprovalRequest.claimed_until, ApprovalRequest.next_attempt_at):
        change(update(ApprovalRequest).where(column.is_not(None)).values({column: func.now()}))
    in_session(engine, refunds.continue_refund, RULES, Provider(engine), request.id)
    go()
    assert_outcome(engine, MADE)


def test_the_agent_sends_it(engine, paused, go, decide, http, auth_with, shown):
    decide("approve")
    go()
    run = only_run(engine)
    before = len(rows(engine, CaseNote))
    body = {"text": MADE, "version": version_of(engine, run.case_id)}
    url = f"/api/v1/cases/{run.case_id}/drafts/{run.id}/reply/accept"
    for user in (paused.manager, paused.other, paused.customer):
        assert http.post(url, json=body, headers=auth_with(user)).status_code in (403, 404)
    assert len(rows(engine, CaseNote)) == before
    response = http.post(url, json=body, headers=auth_with(paused.agent))
    assert response.status_code == 200, response.text
    note = max(rows(engine, CaseNote), key=lambda note: note.seq)
    assert (note.body, note.author_user_id) == (MADE, paused.agent.id)
    assert rows(engine, Draft)[0].status is DraftStatus.DECIDED


# --- Restarts ---------------------------------------------------------------------


def test_waiting_holds_nothing(engine, paused, go, later):
    later(timedelta(hours=70))
    for _ in range(3):
        assert go().requests == []
    run = only_run(engine)
    assert (run.status, run.attempts, run.step) == (R.WAITING_FOR_APPROVAL, 0, DraftStep.WAIT)
    with Session(engine) as session:
        assert in_session(engine, drafts.claim, run.id, DraftLimits()) is None
        locks = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
        assert session.scalar(text(locks)) == 0


@pytest.mark.parametrize("broken", ["key", "steps gone", "model off", "model changed", "limits"])
def test_only_the_request_is_needed_to_go_on(engine, paused, go, decide, change, broken):
    decide("approve")
    chat, settings = Chat(), {}
    if broken == "key":
        settings = {"jwt_secret_key": "another-synthetic-secret-0123456789-abcdef"}
    elif broken == "steps gone":
        for table in base.base.STEP_TABLES:
            change(text(f"TRUNCATE {table.name}"))
    elif broken == "model changed":
        chat.model = "another-model"
    elif broken == "limits":
        settings = {"draft_max_calls": 1, "draft_max_seconds": 1}
    go(None if broken == "model off" else chat, **settings)
    assert chat.requests == []
    assert_outcome(engine, MADE)


def test_switched_off_during_the_pause(engine, paused, go, decide, shown):
    """The request stays with the managers. The run ends before its next step."""
    go(agent_actions="off")
    assert_waiting(engine)
    assert decide("approve").json()["status"] == "executed"
    go(agent_actions="off")
    base.assert_failed(engine, "agent_actions_off")
    assert "The case history shows what was decided" in shown("draft")["message"]


PLACES = [
    (drafts, "claim", 1),
    (drafts, "finish", 1),
    (refund_runs, "its_request", 1),
    (refund_runs, "its_request", 2),
    (refunding.RefundAttempt, "_resume", 1),
    (refunding.RefundAttempt, "_wait", 1),
    (refunding.RefundAttempt, "_outcome", 1),
]


@pytest.mark.parametrize("status", [A.EXECUTED, A.REJECTED, A.CANCELLED])
@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize(("place", "name", "nth"), PLACES)
def test_a_crash_after_the_pause(
    engine,
    paused,
    go,
    decide,
    as_user,
    change,
    later,
    monkeypatch,
    place,
    name,
    nth,
    moment,
    status,
):
    end_as(engine, decide, as_user, paused, change, later, status)
    with monkeypatch.context() as patch:
        patch.setattr(place, name, dying(getattr(place, name), moment, nth))
        with pytest.raises(CrashError):
            go()
    later(CLAIM)
    go()
    assert_outcome(engine, *RESULTS[status])


def test_it_died_before_the_pause_and_was_decided_meanwhile(
    engine, asker, start, go, later, monkeypatch
):
    start()
    with monkeypatch.context() as patch:
        real = refunding.RefundAttempt._ask_approval
        patch.setattr(refunding.RefundAttempt, "_ask_approval", dying(real, "after"))
        with pytest.raises(CrashError):
            go()
    (request,) = requests(engine)
    decided = (approvals.reject_request, RULES, request.id)
    in_own_session(engine, asker.manager, *decided, note=NOTE)()
    later(CLAIM)
    go()
    assert_outcome(engine, REFUSED)


def test_several_workers_resume_at_once(engine, paused, go, decide):
    decide("approve")
    run_together(*[go] * 4)
    assert_outcome(engine, MADE)
    finished = [a for a in rows(engine, AuditEvent) if a.action == "refund_run.finished"]
    assert len(finished) == 1


def test_a_slow_worker_after_the_pause(engine, paused, go, decide, later, monkeypatch):
    decide("approve")
    real = refunding.RefundAttempt._outcome
    calls = []

    def overtaken(self, state):
        found = real(self, state)
        calls.append(1)
        if len(calls) == 1:
            later(CLAIM)
            go()
        return found

    monkeypatch.setattr(refunding.RefundAttempt, "_outcome", overtaken)
    go()
    assert len(calls) == 2
    go()
    assert_outcome(engine, MADE)


# --- Rights -----------------------------------------------------------------------


@pytest.mark.parametrize("how", ["assignee", "role", "account", "sample"])
def test_rights_lost_during_the_pause(engine, paused, go, decide, change, how):
    """The refund is the manager's decision and stays. No draft is made for the person."""
    assert decide("reject").status_code == 200
    change(lose(paused, how))
    go()
    code = "sample_data_only" if how == "sample" else "access_lost"
    base.assert_failed(engine, code)


@pytest.mark.parametrize("how", ["assignee", "role", "account"])
def test_rights_lost_before_the_draft_is_saved(
    engine, paused, go, decide, change, monkeypatch, how
):
    decide("reject")
    real = refunding.RefundAttempt._outcome

    def then_lost(self, state):
        found = real(self, state)
        change(lose(paused, how))
        return found

    monkeypatch.setattr(refunding.RefundAttempt, "_outcome", then_lost)
    go()
    base.assert_failed(engine, "access_lost")


def test_a_starter_who_becomes_a_manager(engine, paused, go, decide, as_user):
    with Session(engine) as session:
        agent = session.get_one(type(paused.agent), paused.agent.id)
        agent.roles.append(get_role(session, RoleName.MANAGER))
        session.commit()
    for verb in ("approve", "reject"):
        response = decide(verb, paused.agent)
        assert (response.status_code, response.json()["code"]) == (403, "own_proposal")
    (request,) = requests(engine)
    for operation in (approvals.approve_request, approvals.reject_request):
        with pytest.raises(OwnProposalError):
            as_user(paused.agent, operation, RULES, request.id, note=NOTE)
    go()
    assert_waiting(engine)


def test_who_may_read_the_run(engine, paused, http, auth_with, go, decide):
    decide("approve")
    go()
    run = only_run(engine)
    for path in ("", f"/{run.id}"):
        url = f"/api/v1/cases/{run.case_id}/drafts{path}"
        for user, code in (
            (paused.agent, 200),
            (paused.manager, 200),
            (paused.other, 404),
            (paused.customer, 404),
        ):
            assert http.get(url, headers=auth_with(user)).status_code == code


# --- The case changes during the pause (D111) -----------------------------------------


def customer_writes(as_user, paused, body="Wait, I found the parcel."):
    as_user(paused.customer, add_reply, paused.case.id, body=body)


def problem(response):
    return response.status_code, response.json()["code"]


WROTE = "The customer wrote again after this was requested. Read the case before you decide."


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_the_customer_writes_again(engine, paused, go, decide, shown, as_user, verb):
    assert shown()["case_changes"] is None
    customer_writes(as_user, paused)
    go()
    assert_waiting(engine)  # the AI never withdraws it
    changes = shown(user=paused.manager)["case_changes"]
    assert (changes["warning"], changes["changes"]) == (WROTE, ["customer_wrote"])

    for body in ({}, {"seen_changes": None}, {"seen_changes": str(uuid4())}):
        assert problem(decide(verb, **body)) == (409, "case_changed")
        assert_waiting(engine)
    customer_writes(as_user, paused, "And one more thing")
    assert problem(decide(verb, seen_changes=changes["marker"])) == (409, "case_changed")
    assert_waiting(engine)

    newest = shown(user=paused.manager)["case_changes"]
    assert newest["marker"] != changes["marker"]
    answer = decide(verb, seen_changes=newest["marker"])
    assert answer.status_code == 200 and answer.json()["case_changes"] == newest
    go()
    assert_outcome(engine, MADE if verb == "approve" else REFUSED)
    draft = shown("draft")
    assert draft["case_changes"]["changes"] == ["customer_wrote"]
    assert draft["case_changes"]["warning"].endswith("Read the case before you send anything.")
    assert (draft["state"], draft["outdated_reasons"]) == ("open", [])


def test_a_message_between_the_decision_and_the_outcome(engine, paused, go, decide, shown, as_user):
    decide("approve")
    customer_writes(as_user, paused)
    go()
    assert shown()["case_changes"] is None  # the manager decided before
    assert shown("draft")["case_changes"]["changes"] == ["customer_wrote"]
    assert_outcome(engine, MADE)


def test_a_message_after_the_outcome_ends_the_draft_as_always(
    engine, paused, go, decide, shown, as_user
):
    decide("approve")
    go()
    customer_writes(as_user, paused)
    draft = shown("draft")
    assert draft["case_changes"] is None
    assert (draft["state"], draft["outdated_reasons"]) == ("outdated", ["new_message"])


def test_what_counts_as_a_change(engine, paused, decide, shown, as_user):
    case_id = paused.case.id

    def kinds():
        return (shown(user=paused.manager)["case_changes"] or {"changes": []})["changes"]

    def version():
        return version_of(engine, case_id)

    as_user(paused.agent, add_internal_note, case_id, body="Between us")
    assert kinds() == []
    as_user(paused.agent, add_reply, case_id, body="We are on it")
    assert kinds() == ["staff_wrote"]
    as_user(paused.agent, edit_case, case_id, version=version(), priority=CasePriority.CRITICAL)
    assert kinds() == ["staff_wrote", "classification_changed"]
    as_user(
        paused.manager,
        assign_case,
        case_id,
        version=version(),
        team_id=paused.case.team_id,
        assignee_id=paused.other.id,
    )
    assert kinds() == ["staff_wrote", "assignment_changed", "classification_changed"]
    as_user(paused.manager, escalate_case, case_id, version=version(), reason="Look")
    assert kinds() == [
        "staff_wrote",
        "status_changed",
        "assignment_changed",
        "classification_changed",
    ]
    assert shown(user=paused.manager)["case_changes"]["warning"] == (
        "Staff wrote to the customer, the status of the case changed, the case was assigned anew "
        "and the category or priority changed after this was requested. "
        "Read the case before you decide."
    )
    assert problem(decide("reject")) == (409, "case_changed")


def test_other_refusals_come_first(engine, paused, decide, as_user):
    """Whoever may not decide learns nothing about the case from this answer."""
    customer_writes(as_user, paused)
    assert problem(decide("approve", paused.agent))[0] == 403
    assert decide("approve", paused.customer).status_code in (403, 404)


def test_a_change_right_before_the_decision_is_saved(engine, paused, decide, as_user, monkeypatch):
    """After the first check, but before the case is locked."""
    real, done = approvals.case_change, []

    def write_first(session):
        if not done:
            done.append(1)
            customer_writes(as_user, paused)
        return real(session)

    monkeypatch.setattr(approvals, "case_change", write_first)
    assert problem(decide("approve")) == (409, "case_changed")
    assert_waiting(engine)


def test_requests_of_people_keep_their_rules(engine, asker, http, auth_with):
    def as_(user, operation, *args, **kwargs):
        return in_own_session(engine, user, operation, *args, **kwargs)()

    version = version_of(engine, asker.case.id)
    as_(
        asker.agent,
        approvals.propose_refund,
        RULES,
        asker.case.id,
        version=version,
        reason_code=RefundReason.DAMAGED_OR_INCORRECT,
        reason="By hand",
    )
    as_(asker.customer, add_reply, asker.case.id, body="Hello?")
    (request,) = requests(engine)
    headers, url = auth_with(asker.manager), f"/api/v1/approvals/{request.id}"
    seen = http.get(url, headers=headers).json()
    assert seen["asked_by_ai"] is False and seen["case_changes"]["warning"] == WROTE
    (listed,) = http.get("/api/v1/approvals", headers=headers).json()["items"]
    assert listed == seen
    answer = http.post(f"{url}/approve", json={"note": NOTE}, headers=headers)
    assert answer.json()["status"] == "executed"


def test_a_marker_for_an_unchanged_case(engine, paused, decide):
    assert problem(decide("approve", seen_changes=str(uuid4()))) == (409, "case_changed")
    assert decide("approve").status_code == 200


# --- Other customers and the customer --------------------------------------------------

STRANGER = "Zebulon Quartz"


def test_a_similar_case_of_another_customer(engine, asker, start, go, http, auth_with):
    """Same words, same agent, both waiting at once. Nothing of one appears for the other."""
    with Session(engine, expire_on_commit=False) as session:
        customer = Customer(name=STRANGER, email="zq@example.com", is_sample=True)
        session.add(customer)
        session.flush()
        order = Order(
            customer_id=customer.id,
            order_number="ORD-7777",
            status="delivered",
            category="kitchen",
            amount="55.55",
            currency="INR",
            delivered_at=func.now() - timedelta(days=1),
        )
        session.add(order)
        session.flush()
        other = Case(
            customer_id=customer.id,
            order_id=order.id,
            created_by_user_id=asker.agent.id,
            team_id=asker.case.team_id,
            assigned_to_user_id=asker.agent.id,
            subject="Parcel",
            description="Broken. I want a refund for my order ORD-7777.",
            category=asker.case.category,
            status=S.IN_PROGRESS,
        )
        session.add(other)
        session.commit()
    start()
    in_own_session(
        engine,
        asker.agent,
        refund_runs.request_refund_run,
        other.id,
        base.MODEL,
        DraftLimits(),
        RULES,
    )()
    chat = go()
    assert len(requests(engine)) == 2
    sent = json.dumps([request.messages for request in chat.requests])
    assert "Zebulon" not in sent and "7777" not in sent
    marks = {asker.case.id: ("ORD-1001", "1,299"), other.id: ("ORD-7777", "55.55")}
    for request in requests(engine):
        response = http.post(
            f"/api/v1/approvals/{request.id}/approve",
            json={"note": NOTE},
            headers=auth_with(asker.manager),
        )
        assert response.json()["status"] == "executed"
    go()
    for case_id, own in marks.items():
        (foreign,) = [mark for id_, mark in marks.items() if id_ != case_id]
        items = http.get(f"/api/v1/cases/{case_id}/drafts", headers=auth_with(asker.agent)).json()
        (item,) = items["items"]
        url = f"/api/v1/cases/{case_id}/drafts/{item['id']}"
        body = http.get(url, headers=auth_with(asker.agent)).text
        requested = http.get(
            f"/api/v1/approvals?case_id={case_id}", headers=auth_with(asker.manager)
        ).text
        assert all(mark in body for mark in own)
        assert not any(mark in body + requested for mark in foreign)
        assert (STRANGER in body + requested) is False
    wrong = http.get(
        f"/api/v1/cases/{asker.case.id}/drafts/{item['id']}", headers=auth_with(asker.agent)
    )
    assert wrong.status_code == 404


def test_the_customer_sees_nothing_of_it(engine, paused, http, auth_with, go, decide):
    decide("approve")
    go()
    headers, url = auth_with(paused.customer), f"/api/v1/cases/{paused.case.id}"
    seen = "".join(
        http.get(url + path, headers=headers).text for path in ("", "/history", "/notes")
    )
    for secret in ("3K9", "Your refund of", "run_id", "approval_", '"ai"', "Asked by the AI"):
        assert secret not in seen
    with Session(engine) as session:
        events = session.scalars(select(CaseEvent.details)).all()
    assert "3K9" not in json.dumps(events)


def test_nothing_readable_is_saved_or_logged(engine, asker, start, go, http, auth_with, caplog):
    with caplog.at_level(logging.INFO):
        start()
        go()
        with engine.connect() as connection:
            saved = "".join(
                str([bytes(v) if isinstance(v, memoryview) else v for v in row])
                for table in base.base.STEP_TABLES
                for row in connection.execute(select(table))
            )
        (request,) = requests(engine)
        url = f"/api/v1/approvals/{request.id}/approve"
        http.post(url, json={"note": NOTE}, headers=auth_with(asker.manager))
        go()
    assert_outcome(engine, MADE)
    logged = "".join(JsonFormatter().format(record) for record in caplog.records)
    assert saved and "refund run" not in logged
    for secret in ("I want a refund", "ORD-1001", "1299", "3K9", "Asha"):
        assert secret not in saved and secret not in logged
