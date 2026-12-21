"""Database rules for case event content and immutable history (migration 0003)."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.models import (
    Case,
    CaseContentKind,
    CaseEvent,
    CaseEventContent,
    CaseEventType,
    CaseNote,
    CaseStatus,
    CaseVisibility,
)
from tests.integration.test_case_schema import UNCHECKED_POINTER, make_case, resolve_with_summary
from tests.integration.test_database import rejects

NOW = datetime.now(UTC)
SUMMARY = CaseContentKind.RESOLUTION_SUMMARY
ESCALATION = CaseContentKind.ESCALATION_REASON
REOPEN = CaseContentKind.REOPEN_REASON
VISIBILITY_OF = {
    SUMMARY: CaseVisibility.CUSTOMER,
    ESCALATION: CaseVisibility.INTERNAL,
    REOPEN: CaseVisibility.INTERNAL,
}
# The one event each kind of content belongs to.
EVENT_OF = {
    SUMMARY: (CaseEventType.STATUS_CHANGED, CaseStatus.RESOLVED),
    ESCALATION: (CaseEventType.STATUS_CHANGED, CaseStatus.ESCALATED),
    REOPEN: (CaseEventType.REOPENED, CaseStatus.IN_PROGRESS),
}


@pytest.fixture
def case(session, shop):
    case = make_case(shop.a, shop.a.user, status=CaseStatus.IN_PROGRESS)
    session.add(case)
    session.flush()
    return case


def make_event(case, event_type, to_status, visibility=CaseVisibility.CUSTOMER) -> CaseEvent:
    """An event of an already flushed case; add it (or its content) to the session."""
    return CaseEvent(
        case_id=case.id, event_type=event_type, to_status=to_status, visibility=visibility
    )


def make_content(event, kind, body="Customer was double charged", **overrides):
    values = {"id": uuid4(), "event": event, "kind": kind, "visibility": VISIBILITY_OF[kind]}
    return CaseEventContent(**(values | {"body": body} | overrides))


def content_for(case, kind, body="Customer was double charged", **overrides):
    return make_content(make_event(case, *EVENT_OF[kind]), kind, body, **overrides)


def detached_content(event, kind, **columns) -> CaseEventContent:
    """Content written column by column, bypassing the event relationship."""
    values = {
        "event_id": event.id,
        "case_id": event.case_id,
        "event_type": event.event_type,
        "to_status": event.to_status,
        "kind": kind,
        "visibility": VISIBILITY_OF[kind],
        "body": "Some text",
    }
    return CaseEventContent(**(values | columns))


def check_now(session):
    """Run the deferred resolution-pointer check as a commit would."""
    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def rejected_at_commit(session, constraint, sql, params):
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.execute(text(sql), params)
        check_now(session)
    assert error.value.orig.diag.constraint_name == constraint


# --- Content belongs to one event of the same case ----------------------------------


@pytest.mark.parametrize("kind", list(CaseContentKind))
def test_each_kind_is_stored_on_its_own_event(session, case, kind):
    content = content_for(case, kind)
    session.add(content)
    session.flush()
    assert (content.case_id, content.event.case_id) == (case.id, case.id)
    assert (content.event_type, content.to_status) == EVENT_OF[kind]


@pytest.mark.parametrize(
    ("kind", "event_type", "to_status"),
    [
        (ESCALATION, CaseEventType.STATUS_CHANGED, CaseStatus.RESOLVED),
        (ESCALATION, CaseEventType.REOPENED, CaseStatus.IN_PROGRESS),
        (REOPEN, CaseEventType.STATUS_CHANGED, CaseStatus.IN_PROGRESS),
        (SUMMARY, CaseEventType.STATUS_CHANGED, CaseStatus.ESCALATED),
        (SUMMARY, CaseEventType.STATUS_CHANGED, CaseStatus.CLOSED),
    ],
)
def test_kind_must_match_its_event(session, case, kind, event_type, to_status):
    event = make_event(case, event_type, to_status)
    rejects(session, "ck_case_event_content_kind_matches_event", make_content(event, kind))


def test_content_cannot_misdescribe_its_event(session, case):
    reopened = make_event(case, CaseEventType.REOPENED, CaseStatus.IN_PROGRESS)
    session.add(reopened)
    session.flush()
    # Claims to be an escalation reason on an escalation, but the event is a reopening.
    lying = detached_content(
        reopened,
        ESCALATION,
        event_type=CaseEventType.STATUS_CHANGED,
        to_status=CaseStatus.ESCALATED,
    )
    rejects(session, "fk_case_event_content_event", lying)


def test_content_must_belong_to_an_event_of_the_same_case(session, shop, case):
    other = make_case(shop.a, shop.a.user)
    escalated = make_event(case, *EVENT_OF[ESCALATION])
    session.add_all([other, escalated])
    session.flush()
    fk = "fk_case_event_content_event"
    rejects(session, fk, detached_content(escalated, ESCALATION, case_id=other.id))
    rejects(session, fk, detached_content(escalated, ESCALATION, event_id=uuid4()))


def test_content_cannot_attach_to_an_event_without_a_target_status(session, case):
    created = make_event(case, CaseEventType.CREATED, None)
    session.add(created)
    session.flush()
    rejects(
        session,
        "fk_case_event_content_event",
        detached_content(
            created,
            ESCALATION,
            event_type=CaseEventType.STATUS_CHANGED,
            to_status=CaseStatus.ESCALATED,
        ),
    )


@pytest.mark.parametrize(
    ("kind", "visibility"),
    [
        (SUMMARY, CaseVisibility.INTERNAL),
        (ESCALATION, CaseVisibility.CUSTOMER),
        (REOPEN, "customer"),
    ],
)
def test_reasons_are_internal_and_summaries_customer_visible(session, case, kind, visibility):
    rejects(
        session,
        "ck_case_event_content_kind_matches_visibility",
        content_for(case, kind, visibility=visibility),
    )


def test_one_item_of_each_kind_per_event(session, case):
    event = make_event(case, *EVENT_OF[ESCALATION])
    session.add(make_content(event, ESCALATION))
    session.flush()
    duplicate = detached_content(event, ESCALATION)
    rejects(session, "uq_case_event_content_event_id_kind", duplicate)


@pytest.mark.parametrize(
    ("kind", "body", "accepted"),
    [
        (ESCALATION, "x" * 1000, True),
        (ESCALATION, "x" * 1001, False),
        (REOPEN, "x" * 1000, True),
        (REOPEN, "x" * 1001, False),
        (SUMMARY, "x" * 5000, True),
        (SUMMARY, "x" * 5001, False),
        (ESCALATION, "", False),
        (REOPEN, " \n\t ", False),
        (SUMMARY, "\n", False),
    ],
)
def test_body_is_present_and_bounded_by_kind(session, case, kind, body, accepted):
    content = content_for(case, kind, body)
    if accepted:
        session.add(content)
        session.flush()
    else:
        rejects(session, "ck_case_event_content_body_length", content)


def test_content_takes_its_time_from_its_event(session, case):
    columns = set(
        session.scalars(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'case_event_content'"
            )
        )
    )
    assert columns == {
        "id",
        "event_id",
        "case_id",
        "event_type",
        "to_status",
        "kind",
        "visibility",
        "body",
    }
    content = content_for(case, ESCALATION)
    session.add(content)
    session.flush()
    session.refresh(content.event)
    assert content.event.occurred_at is not None


# --- The resolution pointer ---------------------------------------------------------


def test_resolving_in_one_flush_satisfies_the_pointer(session, case):
    case.status = CaseStatus.RESOLVED
    case.resolved_at = NOW
    summary = resolve_with_summary(case, "Refund issued")
    session.add(summary)  # brings its event along
    session.flush()
    check_now(session)
    session.expire(case)
    assert case.resolution_content.id == summary.id
    assert case.resolution_content.body == "Refund issued"


def test_pointer_must_name_a_resolution_summary_of_the_same_case(session, shop, case):
    reason = content_for(case, ESCALATION)
    other = make_case(shop.a, shop.a.user, status=CaseStatus.RESOLVED, resolved_at=NOW)
    others_summary = resolve_with_summary(other)
    session.add_all([reason, other])
    session.flush()
    check_now(session)

    resolve = (
        "UPDATE cases SET status = 'resolved', resolved_at = now(), "
        "resolution_content_id = :content_id, resolution_content_kind = :kind WHERE id = :id"
    )
    fk = "fk_cases_resolution_content"
    for content_id, kind, constraint in [
        (reason.id, "resolution_summary", fk),  # an escalation reason of this case
        (others_summary.id, "resolution_summary", fk),  # another case's summary
        (uuid4(), "resolution_summary", fk),  # nothing at all
        (reason.id, "escalation_reason", "ck_cases_resolution_content_kind"),
        (reason.id, None, "ck_cases_resolution_content_kind"),
    ]:
        rejected_at_commit(
            session, constraint, resolve, {"id": case.id, "content_id": content_id, "kind": kind}
        )


def test_pointer_is_set_exactly_while_resolved_or_closed(session, shop):
    rule = "ck_cases_resolution_content_matches_status"
    rejects(session, rule, make_case(shop.a, shop.a.user, **UNCHECKED_POINTER))
    rejects(
        session,
        rule,
        make_case(shop.a, shop.a.user, status=CaseStatus.RESOLVED, resolved_at=NOW),
    )
    rejects(
        session,
        rule,
        make_case(shop.a, shop.a.user, status=CaseStatus.CLOSED, resolved_at=NOW, closed_at=NOW),
    )
    rejects(
        session,
        "ck_cases_resolution_content_kind",
        make_case(shop.a, shop.a.user, resolution_content_kind=SUMMARY.value),
    )


def test_reopening_keeps_every_earlier_summary(session, case):
    def resolve(body):
        case.status = CaseStatus.RESOLVED
        case.resolved_at = NOW
        summary = resolve_with_summary(case, body)
        session.add(summary)
        return summary

    def back_to_in_progress(event_type, reason=None):
        event = make_event(case, event_type, CaseStatus.IN_PROGRESS)
        session.add(make_content(event, REOPEN, reason) if reason else event)
        case.status = CaseStatus.IN_PROGRESS
        case.resolved_at = case.closed_at = None
        case.resolution_content_id = case.resolution_content_kind = None

    resolve("First answer")
    session.flush()
    back_to_in_progress(CaseEventType.STATUS_CHANGED)  # D7: resolved -> in_progress
    session.flush()
    resolve("Second answer")
    session.flush()
    case.status, case.closed_at = CaseStatus.CLOSED, NOW
    session.flush()
    back_to_in_progress(CaseEventType.REOPENED, reason="Customer reported it again")  # reopen
    session.flush()
    latest = resolve("Third answer")
    session.flush()
    check_now(session)

    summaries = session.scalars(
        select(CaseEventContent.body)
        .join(CaseEvent, CaseEvent.id == CaseEventContent.event_id)
        .where(CaseEventContent.case_id == case.id, CaseEventContent.kind == SUMMARY)
        .order_by(CaseEvent.occurred_at, CaseEvent.seq)
    ).all()
    assert summaries == ["First answer", "Second answer", "Third answer"]
    session.expire(case)
    assert case.resolution_content_id == latest.id
    assert case.version == 7


# --- History is immutable -----------------------------------------------------------


@pytest.fixture
def history(session, case, shop):
    note = CaseNote(
        case=case, author_user_id=shop.a.user.id, visibility=CaseVisibility.CUSTOMER, body="Hi"
    )
    content = content_for(case, ESCALATION)
    session.add_all([note, content])
    session.flush()
    return {
        "case_notes": note.id,
        "case_events": content.event.id,
        "case_event_content": content.id,
    }


def history_change_refused(session, sql, params):
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.execute(text(sql), params)
    assert error.value.orig.sqlstate == "23001"  # restrict_violation
    assert "case history is immutable" in str(error.value.orig)


@pytest.mark.parametrize("table", ["case_notes", "case_events", "case_event_content"])
def test_history_rows_cannot_be_updated_or_deleted(session, history, table):
    params = {"id": history[table]}
    history_change_refused(session, f"UPDATE {table} SET id = id WHERE id = :id", params)  # noqa: S608 - fixed names
    history_change_refused(session, f"DELETE FROM {table} WHERE id = :id", params)  # noqa: S608 - fixed names


def test_the_orm_cannot_delete_history(session, history):
    note = session.get(CaseNote, history["case_notes"])
    with pytest.raises(IntegrityError), session.begin_nested():
        session.delete(note)
        session.flush()


def test_cases_stay_updatable_and_audit_events_are_untouched(session, case):
    case.subject = "Still editable"
    session.flush()

    def triggers(table):
        return set(
            session.scalars(
                text(
                    "SELECT tgname FROM pg_trigger "
                    "WHERE tgrelid = CAST(:table AS regclass) AND NOT tgisinternal"
                ),
                {"table": table},
            )
        )

    assert triggers("audit_events") == set()
    assert triggers("cases") == set()
    for table in ("case_notes", "case_events", "case_event_content"):
        assert triggers(table) == {f"{table}_immutable"}


def test_case_model_has_no_free_text_summary_column():
    assert "resolution_summary" not in Case.__table__.columns
