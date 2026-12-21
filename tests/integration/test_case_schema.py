"""Database-level rules for cases, notes, history and support teams (migration 0002).

Resolution content and history immutability (migration 0003) are tested in
test_case_event_content.py.
"""

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.models import (
    ApprovalRequest,
    Case,
    CaseCategory,
    CaseContentKind,
    CaseEvent,
    CaseEventContent,
    CaseEventType,
    CaseNote,
    CasePriority,
    CaseStatus,
    CaseVisibility,
    Customer,
    RoleName,
    SupportTeam,
    SupportTeamMember,
)
from tests.integration.test_database import rejects

NOW = datetime.now(UTC)


@pytest.fixture
def staff(make_user):
    return SimpleNamespace(
        agent=make_user(RoleName.SUPPORT_AGENT, email="agent@example.com"),
        manager=make_user(RoleName.MANAGER, email="manager@example.com"),
    )


@pytest.fixture
def team(session):
    team = SupportTeam(name="Deliveries")
    session.add(team)
    session.flush()
    return team


def make_case(account, creator, **overrides) -> Case:
    values = {
        "customer_id": account.customer.id,
        "created_by_user_id": creator.id,
        "subject": "Parcel has not arrived",
        "description": "Ordered two weeks ago and still not delivered.",
        "category": CaseCategory.ORDERS_DELIVERY,
    }
    return Case(**(values | overrides))


def raw_update_rejected(session, sql, params, constraint):
    with pytest.raises(IntegrityError) as error, session.begin_nested():
        session.execute(text(sql), params)
    assert error.value.orig.diag.constraint_name == constraint


# Stands in for a real resolution summary where only another rule is under test:
# its foreign key is deferred to commit, and these tests never commit.
UNCHECKED_POINTER = {
    "resolution_content_id": uuid4(),
    "resolution_content_kind": CaseContentKind.RESOLUTION_SUMMARY.value,
}


def resolve_with_summary(case, body="Replacement shipped") -> CaseEventContent:
    """Attach a real resolution event and summary, and point the case at it."""
    event = CaseEvent(
        case=case,
        event_type=CaseEventType.STATUS_CHANGED,
        visibility=CaseVisibility.CUSTOMER,
        to_status=CaseStatus.RESOLVED,
    )
    content = CaseEventContent(
        id=uuid4(),
        event=event,
        kind=CaseContentKind.RESOLUTION_SUMMARY,
        visibility=CaseVisibility.CUSTOMER,
        body=body,
    )
    case.resolution_content_id = content.id
    case.resolution_content_kind = CaseContentKind.RESOLUTION_SUMMARY.value
    return content


# --- Enumerations match the SRS -------------------------------------------------


def test_enumerations_match_the_srs():
    assert [s.value for s in CaseStatus] == [
        "open",
        "in_progress",
        "waiting_for_approval",
        "waiting_for_customer",
        "escalated",
        "resolved",
        "closed",
    ]
    assert len(CaseCategory) == 6
    assert [p.value for p in CasePriority] == ["low", "medium", "high", "critical"]


# --- Cases ----------------------------------------------------------------------


def test_new_case_gets_number_and_defaults(session, shop):
    first = make_case(shop.a, shop.a.user)
    second = make_case(shop.a, shop.a.user)
    session.add_all([first, second])
    session.flush()

    assert re.fullmatch(r"CASE-\d{6}", first.case_number)
    assert first.case_number != second.case_number
    assert first.status is CaseStatus.OPEN
    assert first.priority is CasePriority.MEDIUM
    assert first.version == 1
    assert first.intent is None
    assert first.team_id is None and first.assigned_to_user_id is None
    assert first.created_at is not None


def test_case_number_sequence_stops_instead_of_wrapping(session):
    max_value, cycles = session.execute(
        text("SELECT max_value, cycle FROM pg_sequences WHERE sequencename = 'case_number_seq'")
    ).one()
    assert (max_value, cycles) == (999_999, False)


def test_case_numbers_are_unique_and_well_formed(session, shop):
    existing = make_case(shop.a, shop.a.user)
    session.add(existing)
    session.flush()
    duplicate = make_case(shop.a, shop.a.user, case_number=existing.case_number)
    rejects(session, "uq_cases_case_number", duplicate)
    rejects(session, "ck_cases_case_number_format", make_case(shop.a, shop.a.user, case_number="X"))


def test_order_must_belong_to_the_case_customer(session, shop):
    fk = "fk_cases_order_id_customer_id_orders"
    rejects(session, fk, make_case(shop.a, shop.a.user, order_id=shop.b.order.id))
    rejects(session, fk, make_case(shop.a, shop.a.user, order_id=uuid4()))

    own_order = make_case(shop.a, shop.a.user, order_id=shop.a.order.id)
    no_order = make_case(shop.a, shop.a.user)
    session.add_all([own_order, no_order])
    session.flush()
    assert own_order.order is shop.a.order


def test_orders_have_the_composite_key_target(session):
    columns = session.scalar(
        text(
            "SELECT array_agg(a.attname ORDER BY a.attname) FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey) "
            "WHERE c.conname = 'uq_orders_id_customer_id' AND c.contype = 'u'"
        )
    )
    assert columns == ["customer_id", "id"]


def test_case_references_must_exist(session, shop):
    rejects(
        session,
        "fk_cases_customer_id_customers",
        make_case(shop.a, shop.a.user, customer_id=uuid4()),
    )
    rejects(
        session,
        "fk_cases_created_by_user_id_users",
        make_case(shop.a, shop.a.user, created_by_user_id=uuid4()),
    )
    rejects(
        session, "fk_cases_team_id_support_teams", make_case(shop.a, shop.a.user, team_id=uuid4())
    )


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"subject": "   "}, "ck_cases_subject_not_blank"),
        ({"subject": "\t\n"}, "ck_cases_subject_not_blank"),
        ({"description": ""}, "ck_cases_description_length"),
        ({"description": "  \n\t "}, "ck_cases_description_length"),
        ({"description": "x" * 5001}, "ck_cases_description_length"),
        ({"resolved_at": NOW}, "ck_cases_resolved_at_matches_status"),
        ({"closed_at": NOW}, "ck_cases_closed_at_matches_status"),
        (
            {"status": CaseStatus.RESOLVED, **UNCHECKED_POINTER},
            "ck_cases_resolved_at_matches_status",
        ),
        (
            {"status": CaseStatus.CLOSED, "resolved_at": NOW, **UNCHECKED_POINTER},
            "ck_cases_closed_at_matches_status",
        ),
    ],
)
def test_case_check_constraints(session, shop, overrides, constraint):
    rejects(session, constraint, make_case(shop.a, shop.a.user, **overrides))


def test_assignee_requires_a_team(session, shop, staff, team):
    rejects(
        session,
        "ck_cases_assignee_requires_team",
        make_case(shop.a, shop.a.user, assigned_to_user_id=staff.agent.id),
    )
    assigned = make_case(shop.a, shop.a.user, team_id=team.id, assigned_to_user_id=staff.agent.id)
    session.add(assigned)
    session.flush()
    assert assigned.assignee is staff.agent and assigned.team is team


@pytest.mark.parametrize("status", list(CaseStatus))
def test_every_status_can_be_stored_in_a_consistent_state(session, shop, status):
    finished = status in (CaseStatus.RESOLVED, CaseStatus.CLOSED)
    case = make_case(
        shop.a,
        shop.a.user,
        status=status,
        resolved_at=NOW if finished else None,
        closed_at=NOW if status is CaseStatus.CLOSED else None,
    )
    if finished:
        resolve_with_summary(case)
    session.add(case)
    session.flush()
    session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))  # check the deferred pointer now
    assert session.scalar(select(Case.status).where(Case.id == case.id)) is status


@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("status", "ck_cases_status"),
        ("category", "ck_cases_category"),
        ("priority", "ck_cases_priority"),
    ],
)
def test_unknown_enum_values_are_rejected_by_the_database(session, shop, column, constraint):
    case = make_case(shop.a, shop.a.user)
    session.add(case)
    session.flush()
    raw_update_rejected(
        session,
        f"UPDATE cases SET {column} = 'teleported' WHERE id = :id",  # noqa: S608 - fixed names
        {"id": case.id},
        constraint,
    )


def test_version_must_stay_positive(session, shop):
    case = make_case(shop.a, shop.a.user)
    session.add(case)
    session.flush()
    raw_update_rejected(
        session,
        "UPDATE cases SET version = 0 WHERE id = :id",
        {"id": case.id},
        "ck_cases_version_positive",
    )


# --- Optimistic locking -----------------------------------------------------------


def test_every_update_increments_the_version(session, shop):
    case = make_case(shop.a, shop.a.user)
    session.add(case)
    session.flush()
    case.priority = CasePriority.HIGH
    session.flush()
    assert case.version == 2
    assert session.scalar(text("SELECT version FROM cases WHERE id = :id"), {"id": case.id}) == 2


def test_stale_update_is_refused(session, shop):
    case = make_case(shop.a, shop.a.user)
    session.add(case)
    session.flush()
    # Another transaction changes the case after this one loaded it.
    session.execute(text("UPDATE cases SET version = version + 1 WHERE id = :id"), {"id": case.id})

    with pytest.raises(StaleDataError), session.begin_nested():
        case.priority = CasePriority.CRITICAL
        session.flush()


# --- Notes ------------------------------------------------------------------------


def make_note(case, author, **overrides) -> CaseNote:
    values = {
        "case_id": case.id,
        "author_user_id": author.id,
        "visibility": CaseVisibility.CUSTOMER,
        "body": "Any update on this?",
    }
    return CaseNote(**(values | overrides))


@pytest.fixture
def case(session, shop):
    case = make_case(shop.a, shop.a.user, order_id=shop.a.order.id)
    session.add(case)
    session.flush()
    return case


BASE_TIME = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)


def insert_one_by_one(session, rows):
    """One INSERT per row, all in the current transaction."""
    for row in rows:
        session.add(row)
        session.flush()


def test_notes_written_in_one_transaction_keep_insertion_order(session, case, shop, staff):
    notes = [
        make_note(case, shop.a.user, body="First"),
        make_note(case, staff.agent, visibility=CaseVisibility.INTERNAL, body="Second"),
        make_note(case, shop.a.user, body="Third"),
    ]
    insert_one_by_one(session, notes)

    # now() is per transaction, so the timestamps tie and seq decides.
    assert len({note.created_at for note in notes}) == 1
    assert notes[0].seq < notes[1].seq < notes[2].seq
    session.refresh(case)
    assert [note.body for note in case.notes] == ["First", "Second", "Third"]


def test_notes_are_ordered_by_timestamp_then_seq(session, case, shop):
    tie = BASE_TIME + timedelta(minutes=10)
    # Inserted out of chronological order on purpose.
    insert_one_by_one(
        session,
        [
            make_note(case, shop.a.user, body="Later", created_at=BASE_TIME + timedelta(minutes=5)),
            make_note(case, shop.a.user, body="Earliest", created_at=BASE_TIME),
            make_note(case, shop.a.user, body="Tie, written first", created_at=tie),
            make_note(case, shop.a.user, body="Tie, written second", created_at=tie),
        ],
    )
    session.refresh(case)
    assert [note.body for note in case.notes] == [
        "Earliest",
        "Later",
        "Tie, written first",
        "Tie, written second",
    ]


@pytest.mark.parametrize("body", ["", "   ", "\n\t", "x" * 5001])
def test_note_body_must_be_present_and_bounded(session, case, shop, body):
    rejects(session, "ck_case_notes_body_length", make_note(case, shop.a.user, body=body))


def test_note_references_and_visibility(session, case, shop):
    rejects(session, "fk_case_notes_case_id_cases", make_note(case, shop.a.user, case_id=uuid4()))
    rejects(
        session,
        "fk_case_notes_author_user_id_users",
        make_note(case, shop.a.user, author_user_id=uuid4()),
    )
    # Inserted rather than updated: notes cannot be updated (migration 0003).
    raw_update_rejected(
        session,
        "INSERT INTO case_notes (case_id, author_user_id, visibility, body) "
        "VALUES (:case_id, :user_id, 'public', 'x')",
        {"case_id": case.id, "user_id": shop.a.user.id},
        "ck_case_notes_visibility",
    )


# --- History (case_events) ----------------------------------------------------------


def test_events_record_system_and_user_actions(session, case, shop):
    created = CaseEvent(
        case_id=case.id,
        actor_user_id=shop.a.user.id,
        event_type=CaseEventType.CREATED,
        visibility=CaseVisibility.CUSTOMER,
        to_status=CaseStatus.OPEN,
    )
    session.add(created)
    session.flush()
    system = CaseEvent(
        case_id=case.id,
        event_type=CaseEventType.STATUS_CHANGED,
        visibility=CaseVisibility.CUSTOMER,
        from_status=CaseStatus.OPEN,
        to_status=CaseStatus.IN_PROGRESS,
    )
    session.add(system)
    session.flush()
    session.refresh(case)

    assert [event.event_type for event in case.events] == [
        CaseEventType.CREATED,
        CaseEventType.STATUS_CHANGED,
    ]
    assert system.actor_user_id is None
    assert created.details == {}
    assert session.scalar(text("SELECT count(*) FROM audit_events")) == 0


@pytest.mark.parametrize(
    ("column", "constraint"),
    [
        ("event_type", "ck_case_events_event_type"),
        ("visibility", "ck_case_events_visibility"),
        ("from_status", "ck_case_events_from_status"),
        ("to_status", "ck_case_events_to_status"),
    ],
)
def test_event_values_are_checked(session, case, column, constraint):
    # Inserted rather than updated: events cannot be updated (migration 0003).
    values = {"event_type": "created", "visibility": "customer"} | {column: "bogus"}
    names = ", ".join(values)
    placeholders = ", ".join(f":{name}" for name in values)
    raw_update_rejected(
        session,
        f"INSERT INTO case_events (case_id, {names}) VALUES (:case_id, {placeholders})",  # noqa: S608 - fixed names
        {"case_id": case.id} | values,
        constraint,
    )


def make_event(case, event_type, **overrides) -> CaseEvent:
    values = {"case_id": case.id, "event_type": event_type, "visibility": CaseVisibility.CUSTOMER}
    return CaseEvent(**(values | overrides))


def test_events_are_ordered_by_timestamp_then_seq(session, case):
    tie = BASE_TIME + timedelta(minutes=10)
    insert_one_by_one(
        session,
        [
            make_event(case, CaseEventType.ASSIGNED, occurred_at=BASE_TIME + timedelta(minutes=5)),
            make_event(case, CaseEventType.CREATED, occurred_at=BASE_TIME),
            make_event(case, CaseEventType.STATUS_CHANGED, occurred_at=tie),
            make_event(case, CaseEventType.PRIORITY_CHANGED, occurred_at=tie),
        ],
    )
    session.refresh(case)
    assert [event.event_type for event in case.events] == [
        CaseEventType.CREATED,
        CaseEventType.ASSIGNED,
        CaseEventType.STATUS_CHANGED,
        CaseEventType.PRIORITY_CHANGED,
    ]


@pytest.mark.parametrize(
    ("relationship", "expected"),
    [
        (Case.notes, ["case_notes.created_at", "case_notes.seq"]),
        (Case.events, ["case_events.occurred_at", "case_events.seq"]),
    ],
)
def test_history_order_never_depends_on_row_order(relationship, expected):
    order_by = relationship.property.order_by
    assert [f"{column.table.name}.{column.name}" for column in order_by] == expected


@pytest.mark.parametrize("table", ["case_notes", "case_events"])
def test_seq_is_generated_by_the_database_only(session, case, shop, table):
    columns = {
        "case_notes": "(case_id, author_user_id, visibility, body, seq) "
        "VALUES (:case_id, :user_id, 'customer', 'x', 1)",
        "case_events": "(case_id, event_type, visibility, seq) "
        "VALUES (:case_id, 'created', 'customer', 1)",
    }[table]
    with pytest.raises(DBAPIError) as error, session.begin_nested():
        session.execute(
            text(f"INSERT INTO {table} {columns}"),  # noqa: S608 - fixed names
            {"case_id": case.id, "user_id": shop.a.user.id},
        )
    assert error.value.orig.sqlstate == "428C9"  # generated_always


# --- Nothing that history or governance depends on can be deleted -----------------


def test_case_history_blocks_deletes(session, case, shop):
    session.add(make_note(case, shop.a.user))
    session.flush()

    def delete_rejected(sql, params, constraint):
        raw_update_rejected(session, sql, params, constraint)

    delete_rejected(
        "DELETE FROM cases WHERE id = :id", {"id": case.id}, "fk_case_notes_case_id_cases"
    )
    delete_rejected(
        "DELETE FROM orders WHERE id = :id",
        {"id": shop.a.order.id},
        "fk_cases_order_id_customer_id_orders",
    )

    orderless = Customer(name="No Orders", email="no-orders@example.com")
    session.add(orderless)
    session.flush()
    session.add(make_case(shop.a, shop.a.user, customer_id=orderless.id))
    session.flush()
    delete_rejected(
        "DELETE FROM customers WHERE id = :id",
        {"id": orderless.id},
        "fk_cases_customer_id_customers",
    )


# --- Support teams ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["", " Deliveries", "Deliveries ", "Deliveries\n", "Two\tTeams"])
def test_team_names_are_trimmed_and_present(session, name):
    rejects(session, "ck_support_teams_name_trimmed", SupportTeam(name=name))


def test_team_names_are_unique(session, team):
    rejects(session, "uq_support_teams_name", SupportTeam(name="Deliveries"))


def test_team_membership(session, team, staff):
    member = SupportTeamMember(team_id=team.id, user_id=staff.agent.id)
    session.add(member)
    session.flush()
    assert member.added_at is not None and member.added_by_user_id is None

    raw_update_rejected(
        session,
        "INSERT INTO support_team_members (team_id, user_id) VALUES (:team_id, :user_id)",
        {"team_id": team.id, "user_id": staff.agent.id},
        "pk_support_team_members",
    )
    rejects(
        session,
        "fk_support_team_members_team_id_support_teams",
        SupportTeamMember(team_id=uuid4(), user_id=staff.agent.id),
    )
    rejects(
        session,
        "fk_support_team_members_user_id_users",
        SupportTeamMember(team_id=team.id, user_id=uuid4()),
    )
    raw_update_rejected(
        session,
        "DELETE FROM support_teams WHERE id = :id",
        {"id": team.id},
        "fk_support_team_members_team_id_support_teams",
    )


# --- Approval requests can point at a case -----------------------------------------


def test_approval_request_links_to_a_case(session, case, staff):
    def approval(case_id):
        return ApprovalRequest(
            case_id=case_id,
            action_type="refund",
            action_payload={},
            requested_by_user_id=staff.agent.id,
        )

    rejects(session, "fk_approval_requests_case_id_cases", approval(uuid4()))
    linked, unlinked = approval(case.id), approval(None)
    session.add_all([linked, unlinked])
    session.flush()
    assert linked.case_id == case.id and unlinked.case_id is None
