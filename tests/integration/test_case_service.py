"""Creating, listing and viewing cases through the service layer."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.models import (
    AuditEvent,
    Case,
    CaseCategory,
    CaseEvent,
    CaseEventType,
    CasePriority,
    CaseStatus,
    CaseVisibility,
    RoleName,
    SupportTeam,
    SupportTeamMember,
)
from app.services import audit, case_policy
from app.services.caller import build_caller_context
from app.services.case_policy import CaseFacts
from app.services.cases import create_case, get_case, list_cases
from app.services.errors import (
    CaseNotFoundError,
    CasePermissionError,
    InvalidCaseTextError,
    OrderNotAvailableError,
)

TEXT = {"subject": "Parcel has not arrived", "description": "Ordered two weeks ago."}
NOW = datetime.now(UTC)


def committed(session, model):
    # Discard anything uncommitted, so only durable rows are returned.
    session.rollback()
    return session.scalars(select(model)).all()


@pytest.fixture
def world(session, shop, make_user):
    """Callers of every kind, and one case for each way of relating to them."""
    active, inactive, other = (
        SupportTeam(name="Deliveries"),
        SupportTeam(name="Legacy", is_active=False),
        SupportTeam(name="Billing"),
    )
    session.add_all([active, inactive, other])
    session.flush()

    def staff(name, *roles, teams=()):
        user = make_user(*roles, email=f"{name}@example.com")
        session.add_all(SupportTeamMember(team_id=team.id, user_id=user.id) for team in teams)
        session.flush()
        return user

    agent = staff("agent", RoleName.SUPPORT_AGENT, teams=[active, inactive])
    teammate = staff("teammate", RoleName.SUPPORT_AGENT, teams=[active])
    users = {
        "customer_a": shop.a.user,
        "customer_b": shop.b.user,
        "unlinked_customer": make_user(RoleName.CUSTOMER, email="unlinked@example.com"),
        "agent": agent,
        "teammate": teammate,
        "teamless_agent": staff("teamless", RoleName.SUPPORT_AGENT),
        "manager": staff("manager", RoleName.MANAGER),
        "administrator": staff("admin", RoleName.ADMINISTRATOR),
        "auditor": staff("auditor", RoleName.AUDITOR),
        "agent_manager": staff("lead", RoleName.SUPPORT_AGENT, RoleName.MANAGER),
        "roleless": staff("nobody"),
    }
    # Name: (owner, team, assignee). Created in this order, one minute apart.
    layout = {
        "a_triage": (shop.a, None, None),
        "b_triage": (shop.b, None, None),
        "a_queue": (shop.a, active, None),
        "b_inactive_queue": (shop.b, inactive, None),
        "b_other_queue": (shop.b, other, None),
        "a_agent": (shop.a, active, agent),
        "b_teammate": (shop.b, active, teammate),
        "b_agent_in_other_team": (shop.b, other, agent),
    }
    cases = {
        name: Case(
            customer_id=owner.customer.id,
            created_by_user_id=owner.user.id,
            team_id=team and team.id,
            assigned_to_user_id=assignee and assignee.id,
            category=CaseCategory.ORDERS_DELIVERY,
            created_at=NOW + timedelta(minutes=n),
            **TEXT,
        )
        for n, (name, (owner, team, assignee)) in enumerate(layout.items())
    }
    session.add_all(cases.values())
    session.commit()
    return SimpleNamespace(
        cases=cases,
        callers={name: build_caller_context(session, user) for name, user in users.items()},
    )


EVERY_CASE = {
    "a_triage",
    "b_triage",
    "a_queue",
    "b_inactive_queue",
    "b_other_queue",
    "a_agent",
    "b_teammate",
    "b_agent_in_other_team",
}
VISIBLE = {
    "customer_a": {"a_triage", "a_queue", "a_agent"},
    "customer_b": EVERY_CASE - {"a_triage", "a_queue", "a_agent"},
    "unlinked_customer": set(),
    "agent": {"a_queue", "b_inactive_queue", "a_agent", "b_agent_in_other_team"},
    "teammate": {"a_queue", "b_teammate"},
    "teamless_agent": set(),
    "manager": EVERY_CASE,
    "administrator": EVERY_CASE,
    "auditor": EVERY_CASE,
    "agent_manager": EVERY_CASE,
    "roleless": set(),
}


# --- Create ---------------------------------------------------------------------


def test_create_writes_the_case_its_history_and_the_audit_record(session, shop):
    caller = build_caller_context(session, shop.a.user)
    created = create_case(
        session,
        caller,
        **TEXT,
        category=CaseCategory.ORDERS_DELIVERY,
        order_id=shop.a.order.id,
    )

    (case,) = committed(session, Case)
    assert case.id == created.id
    assert case.case_number.startswith("CASE-")
    assert (case.subject, case.description) == (TEXT["subject"], TEXT["description"])
    assert case.customer_id == shop.a.customer.id
    assert case.created_by_user_id == shop.a.user.id
    assert case.order_id == shop.a.order.id
    assert case.category is CaseCategory.ORDERS_DELIVERY
    assert (case.status, case.priority) == (CaseStatus.OPEN, CasePriority.MEDIUM)
    assert case.team_id is None and case.assigned_to_user_id is None and case.intent is None
    assert case.created_at is not None and case.updated_at is not None

    (event,) = committed(session, CaseEvent)
    assert (event.case_id, event.actor_user_id) == (case.id, shop.a.user.id)
    assert (event.event_type, event.visibility) == (CaseEventType.CREATED, CaseVisibility.CUSTOMER)
    assert (event.from_status, event.to_status) == (None, CaseStatus.OPEN)

    (record,) = committed(session, AuditEvent)
    assert (record.action, record.entity_type, record.entity_id) == (
        "case.created",
        "case",
        case.id,
    )
    assert record.actor_user_id == shop.a.user.id
    assert record.details == {
        "case_number": case.case_number,
        "category": "orders_delivery",
        "order_id": str(shop.a.order.id),
    }


def test_create_defaults_and_unique_numbers(session, shop):
    caller = build_caller_context(session, shop.a.user)
    first, second = (create_case(session, caller, **TEXT) for _ in range(2))
    assert first.category is CaseCategory.GENERAL_INQUIRY
    assert first.order_id is None
    assert first.case_number != second.case_number


@pytest.mark.parametrize("name", sorted(set(VISIBLE) - {"customer_a", "customer_b"}))
def test_only_linked_customers_create_cases(session, world, name):  # D1, Q7
    # Invalid text as well: the permission answer must come first.
    with pytest.raises(CasePermissionError):
        create_case(session, world.callers[name], subject="", description="")
    assert len(committed(session, Case)) == len(EVERY_CASE)
    assert committed(session, AuditEvent) == []


@pytest.mark.parametrize(
    "change",
    [
        {"subject": ""},
        {"subject": " \t\n"},
        {"subject": "x" * 201},
        {"subject": "nul\x00"},
        {"subject": "lone surrogate \ud800"},
        {"description": ""},
        {"description": "\u00a0 "},
        {"description": "x" * 5001},
        {"description": "nul\x00"},
        {"description": "lone surrogate \ud800"},
    ],
    ids=lambda change: "-".join(f"{key}-{len(value)}" for key, value in change.items()),
)
def test_invalid_text_is_refused(session, shop, change):
    caller = build_caller_context(session, shop.a.user)
    with pytest.raises(InvalidCaseTextError):
        create_case(session, caller, **(TEXT | change))
    assert committed(session, Case) == []


def test_text_at_the_length_limits_is_accepted(session, shop):
    caller = build_caller_context(session, shop.a.user)
    case = create_case(session, caller, subject="é" * 200, description="é" * 5000)
    assert len(case.subject) == 200


def test_another_customers_order_looks_like_a_missing_one(session, shop):
    caller = build_caller_context(session, shop.a.user)
    for order_id in (shop.b.order.id, uuid4()):
        with pytest.raises(OrderNotAvailableError):
            create_case(session, caller, **TEXT, order_id=order_id)
    assert committed(session, Case) == []


@pytest.mark.parametrize("table", ["case_events", "audit_events"])
def test_create_rolls_back_everything_when_a_write_fails(session, shop, table):
    caller = build_caller_context(session, shop.a.user)
    # A real database failure. The test transaction rolls the rename back.
    session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_unavailable"))
    session.commit()
    with pytest.raises(DBAPIError):
        create_case(session, caller, **TEXT)
    session.execute(text(f"ALTER TABLE {table}_unavailable RENAME TO {table}"))
    session.commit()  # would also persist anything the service had left pending
    for model in (Case, CaseEvent, AuditEvent):
        assert session.scalar(select(func.count()).select_from(model)) == 0, model


def test_create_leaves_nothing_to_commit_when_a_later_step_raises(session, shop, monkeypatch):
    caller = build_caller_context(session, shop.a.user)

    def fail(*_args, **_kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(audit, "record", fail)
    with pytest.raises(RuntimeError):
        create_case(session, caller, **TEXT)
    session.commit()  # a caller that swallowed the error must not save half a case
    assert committed(session, Case) == [] and committed(session, CaseEvent) == []


# --- Visibility -----------------------------------------------------------------


@pytest.mark.parametrize("name", VISIBLE)
def test_list_and_total_hold_exactly_the_visible_cases(session, world, name):
    page = list_cases(session, world.callers[name], limit=100, offset=0)
    assert {case.id for case in page.cases} == {world.cases[c].id for c in VISIBLE[name]}
    assert page.total == len(VISIBLE[name])


@pytest.mark.parametrize("name", VISIBLE)
def test_view_allows_exactly_the_visible_cases(session, world, name):
    caller = world.callers[name]
    for case_name, case in world.cases.items():
        # The SQL list filter and the policy must never disagree.
        assert case_policy.can_view(caller, CaseFacts.of(case)) == (case_name in VISIBLE[name])
        if case_name in VISIBLE[name]:
            assert get_case(session, caller, case.id).case.id == case.id
        else:
            with pytest.raises(CaseNotFoundError):
                get_case(session, caller, case.id)


@pytest.mark.parametrize("name", VISIBLE)
def test_a_missing_case_gives_the_same_error_as_a_hidden_one(session, world, name):
    with pytest.raises(CaseNotFoundError):
        get_case(session, world.callers[name], uuid4())


def test_internal_history_is_hidden_from_the_customer(session, world):
    case = world.cases["a_agent"]
    for event_type, visibility in (
        (CaseEventType.CREATED, CaseVisibility.CUSTOMER),
        (CaseEventType.ASSIGNED, CaseVisibility.INTERNAL),
        (CaseEventType.CUSTOMER_NOTE_ADDED, CaseVisibility.CUSTOMER),
    ):
        # Same transaction, so equal timestamps: order falls back to seq.
        session.add(CaseEvent(case_id=case.id, event_type=event_type, visibility=visibility))
        session.flush()
    session.add(
        CaseEvent(
            case_id=world.cases["a_queue"].id,
            event_type=CaseEventType.CREATED,
            visibility=CaseVisibility.CUSTOMER,
        )
    )
    session.commit()

    def history(name):
        return [e.event_type.value for e in get_case(session, world.callers[name], case.id).events]

    assert history("customer_a") == ["created", "customer_note_added"]
    for name in ("agent", "manager", "administrator", "auditor"):
        assert history(name) == ["created", "assigned", "customer_note_added"]


# --- Pagination -----------------------------------------------------------------


def test_pages_are_newest_first_and_keep_the_visible_total(session, world):
    caller = world.callers["customer_a"]
    expected = [world.cases[name].id for name in ("a_agent", "a_queue", "a_triage")]
    pages = [list_cases(session, caller, limit=2, offset=offset) for offset in (0, 2, 4)]
    assert [[case.id for case in page.cases] for page in pages] == [expected[:2], expected[2:], []]
    assert [page.total for page in pages] == [3, 3, 3]


def test_pages_do_not_overlap_when_timestamps_are_equal(session, shop):
    caller = build_caller_context(session, shop.a.user)
    # One test transaction, so now() gives all of them the same created_at.
    created = [create_case(session, caller, **TEXT) for _ in range(5)]
    assert len({case.created_at for case in created}) == 1
    seen = [
        case.id
        for offset in range(5)
        for case in list_cases(session, caller, limit=1, offset=offset).cases
    ]
    assert seen == [case.id for case in reversed(created)]


# --- Audited reads (D10) --------------------------------------------------------


@pytest.mark.parametrize("name", ["administrator", "auditor"])
def test_administrator_and_auditor_reads_are_audited(session, world, name):
    caller = world.callers[name]
    page = list_cases(session, caller, limit=2, offset=1)
    case_id, missing_id = world.cases["a_queue"].id, uuid4()
    get_case(session, caller, case_id)
    with pytest.raises(CaseNotFoundError):
        get_case(session, caller, missing_id)

    records = committed(session, AuditEvent)
    assert {record.actor_user_id for record in records} == {caller.user_id}
    by_target = {(r.action, r.entity_id): r.details for r in records}
    assert by_target == {
        ("case.listed", None): {
            "limit": 2,
            "offset": 1,
            "case_ids": [str(case.id) for case in page.cases],
        },
        ("case.viewed", case_id): {"found": True},
        ("case.viewed", missing_id): {"found": False},
    }


@pytest.mark.parametrize("name", ["customer_a", "agent", "manager"])
def test_other_reads_are_not_audited(session, world, name):
    list_cases(session, world.callers[name], limit=10, offset=0)
    get_case(session, world.callers[name], world.cases["a_queue"].id)
    assert committed(session, AuditEvent) == []


@pytest.mark.parametrize("name", ["administrator", "auditor"])
def test_no_data_is_released_when_the_read_audit_fails(session, world, name):
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    with pytest.raises(DBAPIError):
        list_cases(session, world.callers[name], limit=10, offset=0)
    session.rollback()
    with pytest.raises(DBAPIError):
        get_case(session, world.callers[name], world.cases["a_queue"].id)
