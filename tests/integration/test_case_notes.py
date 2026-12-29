"""Replies and internal notes (FR-007), and customer replies that resume a case (FR-005)."""

import json
import threading
import time
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.main import create_app
from app.models import (
    AuditEvent,
    Case,
    CaseEvent,
    CaseNote,
    CaseStatus,
    CaseVisibility,
    RoleName,
    SupportTeamMember,
    User,
)
from app.repositories.users import get_role
from app.services import case_assignment
from app.services.caller import build_caller_context
from app.services.case_assignment import assign_case, claim_case
from app.services.case_lifecycle import change_status, confirm_closure
from app.services.case_notes import add_internal_note, add_reply
from app.services.errors import (
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    ConcurrentUpdateError,
    InvalidNoteTextError,
    StaleCaseError,
)
from tests.integration.test_case_api import CUSTOMER_EVENT_FIELDS
from tests.integration.test_case_assignment import outcome, run_together, set_status
from tests.integration.test_case_lifecycle import RELATIONS, in_own_session

CASES = "/api/v1/cases"
S = CaseStatus
BODY = "Synthetic note text 7Q4"
CUSTOMER_NOTE_FIELDS = {"id", "created_at", "author", "body"}
STAFF_NOTE_FIELDS = {"id", "created_at", "visibility", "author_user_id", "body"}


@pytest.fixture
def write(client, world, auth):
    def write(name, case, route="replies", body=BODY, **extra):
        # Encoded here because the test client cannot send escaped surrogates itself.
        content = json.dumps({"body": body, **extra})
        headers = auth(world.users[name]) | {"Content-Type": "application/json"}
        return client.post(f"{CASES}/{case.id}/{route}", content=content, headers=headers)

    return write


@pytest.fixture
def read(client, world, auth):
    def read(name, case, path="/notes", **params):
        url = f"{CASES}/{case.id}{path}"
        return client.get(url, params=params, headers=auth(world.users[name]))

    return read


def saved(session, case):
    """The durable case row and the number of durable records about it."""
    session.rollback()
    row = session.execute(
        select(Case.status, Case.version, Case.updated_at, Case.assigned_to_user_id).where(
            Case.id == case.id
        )
    ).one()
    counts = [
        session.scalar(select(func.count()).select_from(model))
        for model in (CaseNote, CaseEvent, AuditEvent)
    ]
    return tuple(row), counts


# --- Every role and status ------------------------------------------------------

AUTHORS = {
    "replies": {"owner", "assignee", "manager"},
    "internal-notes": {"assignee", "manager"},
}


@pytest.mark.parametrize("route", AUTHORS)
@pytest.mark.parametrize("status", list(S))
@pytest.mark.parametrize(("name", "case_name", "relation"), RELATIONS)
def test_who_may_write_in_which_status(
    session, world, write, name, case_name, relation, status, route
):
    case = world.cases[case_name]
    set_status(session, case, status)
    before = saved(session, case)
    response = write(name, case, route)
    if relation is None:
        expected = 404, "case_not_found"
    elif relation not in AUTHORS[route]:
        expected = 403, "forbidden"
    elif status is S.CLOSED:
        expected = 409, "case_closed"
    else:
        expected = 201, None
    assert outcome(response) == expected
    after = saved(session, case)
    if expected[0] != 201:
        assert after == before
        assert BODY not in response.text
        return

    assert set(response.json()) == (
        CUSTOMER_NOTE_FIELDS if relation == "owner" else STAFF_NOTE_FIELDS
    )
    assert response.json()["body"] == BODY
    resumed = relation == "owner" and status is S.WAITING_FOR_CUSTOMER  # D4
    (old_status, version, updated_at, assignee), counts = before
    if route == "internal-notes":
        assert after[0] == before[0]  # D18: nothing a customer could notice
    else:
        new_status, new_version, new_updated_at, new_assignee = after[0]
        assert new_status == (S.IN_PROGRESS if resumed else old_status)
        assert (new_version, new_assignee) == (version + 1, assignee)
        assert new_updated_at > updated_at
    assert after[1] == [counts[0] + 1, counts[1] + 1 + resumed, counts[2] + 1 + resumed]


@pytest.mark.parametrize("name", ["manager", "agent", "agent_manager"])
def test_a_staff_reply_does_not_resume_a_waiting_case(session, world, write, name):
    case = world.cases["a_agent"]
    set_status(session, case, S.WAITING_FOR_CUSTOMER)
    assert write(name, case).status_code == 201
    assert saved(session, case)[0][0] == S.WAITING_FOR_CUSTOMER


def test_the_system_resumes_the_case_after_the_reply(session, world, write, read):
    case, customer = world.cases["a_agent"], world.users["customer_a"]
    set_status(session, case, S.WAITING_FOR_CUSTOMER)
    note_id = write("customer_a", case).json()["id"]
    events = read("manager", case, "").json()["events"]
    keys = ("event_type", "from_status", "to_status", "actor_user_id", "details")
    assert [tuple(event[key] for key in keys) for event in events] == [
        ("customer_note_added", None, None, str(customer.id), {"note_id": note_id}),
        ("status_changed", "waiting_for_customer", "in_progress", None, {}),
    ]
    session.rollback()
    audits = {audit.action: audit for audit in session.scalars(select(AuditEvent))}
    assert audits["case.note_added"].actor_user_id == customer.id
    assert audits["case.note_added"].details == {"note_id": note_id, "visibility": "customer"}
    assert audits["case.status_changed"].actor_user_id is None
    assert audits["case.status_changed"].details == {
        "from_status": "waiting_for_customer",
        "to_status": "in_progress",
        "note_id": note_id,
    }


def test_hidden_and_missing_cases_answer_identically(client, world, write, read, auth):
    case, headers = world.cases["a_agent"], auth(world.users["teammate"])
    for route in AUTHORS:
        hidden = write("teammate", case, route)
        missing = client.post(f"{CASES}/{uuid4()}/{route}", json={"body": BODY}, headers=headers)
        assert hidden.status_code == missing.status_code == 404
        assert hidden.content == missing.content
    hidden = read("teammate", case)
    missing = client.get(f"{CASES}/{uuid4()}/notes", headers=headers)
    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content


def test_every_route_needs_a_token_and_a_single_kind_of_role(client, world, make_user, auth):
    both = auth(make_user(RoleName.CUSTOMER, RoleName.MANAGER, email="both@example.com"))
    url = f"{CASES}/{world.cases['a_agent'].id}"
    for method, path, body in (
        ("GET", "/notes", None),
        ("POST", "/replies", {"body": BODY}),
        ("POST", "/internal-notes", {"body": BODY}),
        ("PATCH", "", {"version": 1, "priority": "high"}),
    ):
        assert client.request(method, url + path, json=body).status_code == 401
        response = client.request(method, url + path, json=body, headers=both)
        assert outcome(response) == (403, "role_conflict")  # R3


# --- The text -------------------------------------------------------------------


@pytest.mark.parametrize("route", AUTHORS)
def test_blank_oversized_and_unstorable_text_is_refused(session, world, write, route):
    case = world.cases["a_agent"]
    before = saved(session, case)
    for body, code in {
        "": "invalid_note_text",
        " \n\t\u00a0\u2003": "invalid_note_text",
        "nul\x00": "invalid_note_text",
        "x" * 5001: None,  # request validation
        "lone surrogate \ud800": None,
        None: None,
    }.items():
        assert outcome(write("agent", case, route, body)) == (422, code), repr(body)[:30]
    for extra in ({"visibility": "customer"}, {"author_user_id": str(uuid4())}, {"version": 1}):
        assert write("agent", case, route, **extra).status_code == 422
    assert saved(session, case) == before
    assert write("agent", case, route, "x" * 5000).status_code == 201


@pytest.mark.parametrize("body", ["", "  ", "x" * 5001, "nul\x00", "\ud800"], ids=ascii)
def test_the_service_checks_the_text_itself(session, world, body):
    for add in (add_reply, add_internal_note):
        with pytest.raises(InvalidNoteTextError):
            add(session, world.callers["agent"], world.cases["a_agent"].id, body=body)


def test_text_is_kept_exactly_as_plain_text(world, write, read):
    case = world.cases["a_agent"]
    body = "  <script>alert(1)</script> **bold** {{x}} %s \r\n 'quote' \u202e \U0001f600  "
    assert write("customer_a", case, body=body).json()["body"] == body
    for name in ("agent", "customer_a"):
        response = read(name, case)
        assert response.json()["items"][0]["body"] == body
        assert response.headers["content-type"] == "application/json"


def test_text_appears_only_in_the_notes(session, world, write, read, caplog, capsys):
    case = world.cases["a_agent"]
    for name, route in (("customer_a", "replies"), ("agent", "internal-notes")):
        assert write(name, case, route).status_code == 201
    assert BODY not in read("manager", case, "").text
    session.rollback()
    for model in (CaseEvent, AuditEvent):
        records = session.scalars(select(model)).all()
        assert records and BODY not in json.dumps([record.details for record in records])

    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    with pytest.raises(DBAPIError) as failure:
        add_reply(session, world.callers["agent"], case.id, body=BODY)
    assert BODY not in str(failure.value)
    assert caplog.records and BODY not in caplog.text
    assert BODY not in capsys.readouterr().out


# --- Reading --------------------------------------------------------------------


@pytest.fixture
def conversation(world, write):
    case = world.cases["a_agent"]
    for name, route, body in (
        ("customer_a", "replies", "Where is it?"),
        ("agent", "internal-notes", "SECRET suspected fraud"),
        ("agent", "replies", "It is on its way."),
        ("manager", "internal-notes", "SECRET agreed"),
        ("manager", "replies", "It arrives tomorrow."),
    ):
        assert write(name, case, route, body).status_code == 201
    return case


def test_customers_read_replies_only(client, world, write, read, auth, conversation):  # D5
    response = read("customer_a", conversation)
    assert set(response.json()) == {"items", "total"}
    items = response.json()["items"]
    assert all(set(item) == CUSTOMER_NOTE_FIELDS for item in items)
    assert [(item["author"], item["body"]) for item in items] == [
        ("customer", "Where is it?"),
        ("support", "It is on its way."),
        ("support", "It arrives tomorrow."),
    ]
    assert response.json()["total"] == 3
    past_the_end = read("customer_a", conversation, offset=3)
    assert past_the_end.json() == {"items": [], "total": 3}

    detail = read("customer_a", conversation, "")
    assert [e["event_type"] for e in detail.json()["events"]] == ["customer_note_added"] * 3
    assert all(set(event) == CUSTOMER_EVENT_FIELDS for event in detail.json()["events"])
    refused = write("customer_a", conversation, "internal-notes")
    listed = client.get(CASES, headers=auth(world.users["customer_a"]))
    staff_ids = [str(world.users[name].id) for name in ("agent", "manager")]
    for text_ in (response.text, past_the_end.text, detail.text, refused.text, listed.text):
        for secret in ("SECRET", "internal", "priority", *staff_ids):
            assert secret not in text_


@pytest.mark.parametrize("name", ["agent", "manager", "administrator", "auditor"])
def test_staff_read_every_note(session, world, read, conversation, name):
    response = read(name, conversation)
    items = response.json()["items"]
    assert all(set(item) == STAFF_NOTE_FIELDS for item in items)
    assert [item["visibility"] for item in items] == [
        "customer",
        "internal",
        "customer",
        "internal",
        "customer",
    ]
    assert items[1]["author_user_id"] == str(world.users["agent"].id)
    assert response.json()["total"] == 5
    page = read(name, conversation, limit=2, offset=1).json()
    people = page.pop("people")
    assert page == {"items": items[1:3], "total": 5}
    # Only the authors of this page.
    assert {one["id"] for one in people} == {item["author_user_id"] for item in items[1:3]}

    session.rollback()
    reads = session.scalars(select(AuditEvent).where(AuditEvent.action == "case.notes_viewed"))
    expected = 2 if name in ("administrator", "auditor") else 0  # D10
    assert [audit.actor_user_id for audit in reads] == [world.users[name].id] * expected


def test_queue_agents_read_but_do_not_write(world, write, read):
    case = world.cases["a_queue"]
    assert write("manager", case, "internal-notes").status_code == 201
    assert read("agent", case).json()["total"] == 1
    assert outcome(write("agent", case, "internal-notes")) == (403, "forbidden")


@pytest.mark.parametrize(("name", "case_name", "relation"), RELATIONS)
def test_notes_of_a_closed_case_stay_readable(session, world, read, name, case_name, relation):
    case = world.cases[case_name]
    set_status(session, case, S.CLOSED)
    assert read(name, case).status_code == (404 if relation is None else 200)


def test_no_notes_are_returned_when_the_read_audit_fails(client, session, world, auth):
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    quiet = TestClient(client.app, raise_server_exceptions=False)
    url = f"{CASES}/{world.cases['a_agent'].id}/notes"
    response = quiet.get(url, headers=auth(world.users["auditor"]))
    assert (response.status_code, response.text) == (500, "Internal Server Error")


# --- All or nothing -------------------------------------------------------------


@pytest.mark.parametrize("table", ["case_notes", "case_events", "audit_events"])
@pytest.mark.parametrize("add", [add_reply, add_internal_note])
def test_nothing_is_saved_when_a_write_fails(session, world, add, table):
    case = world.cases["a_agent"]
    set_status(session, case, S.WAITING_FOR_CUSTOMER)
    before = saved(session, case)
    writer = world.callers["customer_a" if add is add_reply else "agent"]
    # A real database failure. The test transaction rolls the rename back.
    session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_unavailable"))
    session.commit()
    with pytest.raises(DBAPIError):
        add(session, writer, case.id, body=BODY)
    session.execute(text(f"ALTER TABLE {table}_unavailable RENAME TO {table}"))
    session.commit()  # would also persist anything the service had left pending
    assert saved(session, case) == before


# --- D18, with separate connections and real commits ----------------------------


def run_in_order(engine, first, second):
    """Run `second` while `first` has written but not committed; return both results.

    `first` commits only once PostgreSQL reports that `second` waits for its lock.
    So `second` always starts from the old case and finishes after `first`.
    """
    written = threading.Event()

    class HeldSession(Session):
        def commit(self):
            self.flush()
            written.set()
            with engine.connect() as observer:
                for _ in range(500):
                    waiting = observer.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                            "AND datname = current_database()"
                        )
                    )
                    observer.rollback()
                    if waiting:
                        break
                    time.sleep(0.01)
                else:
                    raise AssertionError("the second change never waited")
            super().commit()

    def run_first():
        user, operation, args, kwargs = first
        with HeldSession(engine, expire_on_commit=False) as session:
            caller = build_caller_context(session, session.get_one(User, user.id))
            return operation(session, caller, *args, **kwargs)

    def run_second():
        assert written.wait(timeout=10)
        user, operation, args, kwargs = second
        return in_own_session(engine, user, operation, *args, **kwargs)()

    return run_together(run_first, run_second)


def do(user, operation, *args, **kwargs):
    return user, operation, args, kwargs


@pytest.fixture
def waiting(engine, live):
    """The live case (version 4), waiting for its customer, assigned to the first agent."""
    agent, case_id = live.agents[0], live.case.id
    in_own_session(engine, agent, claim_case, case_id)()
    for version, status in ((2, S.IN_PROGRESS), (3, S.WAITING_FOR_CUSTOMER)):
        in_own_session(engine, agent, change_status, case_id, version=version, status=status)()
    return live


def resolve(live, version):
    return do(
        live.agents[0],
        change_status,
        live.case.id,
        version=version,
        status=S.RESOLVED,
        resolution_summary="Done",
    )


def committed(engine, live):
    """The live case, its number of notes, and its last status changes."""
    with Session(engine, expire_on_commit=False) as session:
        case = session.get_one(Case, live.case.id)
        notes = session.scalar(select(func.count()).select_from(CaseNote))
        moves = session.scalars(
            select(CaseEvent.to_status)
            .where(CaseEvent.to_status.is_not(None))
            .order_by(CaseEvent.occurred_at, CaseEvent.seq)
        ).all()
        return case, notes, moves


def test_resolve_then_reply(engine, waiting):
    reply = do(waiting.customer, add_reply, waiting.case.id, body=BODY)
    resolved, note = run_in_order(engine, resolve(waiting, 4), reply)
    assert isinstance(resolved, Case) and isinstance(note, CaseNote)
    case, notes, moves = committed(engine, waiting)
    assert (case.status, case.version, notes) == (S.RESOLVED, 6, 1)  # not resumed
    assert moves == [S.IN_PROGRESS, S.WAITING_FOR_CUSTOMER, S.RESOLVED]
    with Session(engine) as session:  # history shows the reply after what it waited for
        last = session.scalars(
            select(CaseEvent.event_type).order_by(CaseEvent.occurred_at.desc())
        ).first()
        assert last == "customer_note_added"


def test_reply_then_resolve(engine, waiting):
    reply = do(waiting.customer, add_reply, waiting.case.id, body=BODY)
    note, refused = run_in_order(engine, reply, resolve(waiting, 4))
    assert isinstance(note, CaseNote) and isinstance(refused, StaleCaseError)
    case, notes, moves = committed(engine, waiting)
    assert (case.status, case.version, notes) == (S.IN_PROGRESS, 5, 1)
    assert moves == [S.IN_PROGRESS, S.WAITING_FOR_CUSTOMER, S.IN_PROGRESS]
    # Having seen the reply, the agent can resolve it.
    user, operation, args, kwargs = resolve(waiting, 5)
    assert isinstance(in_own_session(engine, user, operation, *args, **kwargs)(), Case)


@pytest.fixture
def resolved(engine, waiting):
    """The live case (version 5), resolved."""
    user, operation, args, kwargs = resolve(waiting, 4)
    in_own_session(engine, user, operation, *args, **kwargs)()
    return waiting


@pytest.mark.parametrize("closer", ["customer", "manager"])
def test_close_and_reply_in_both_orders(engine, resolved, closer):
    case_id = resolved.case.id

    def close(version):
        if closer == "customer":
            return do(resolved.customer, confirm_closure, case_id, version=version)
        return do(resolved.manager, change_status, case_id, version=version, status=S.CLOSED)

    reply = do(resolved.customer, add_reply, case_id, body=BODY)
    note, refused = run_in_order(engine, reply, close(5))
    assert isinstance(note, CaseNote) and isinstance(refused, StaleCaseError)
    case, notes, _ = committed(engine, resolved)
    assert (case.status, case.version, notes) == (S.RESOLVED, 6, 1)

    closed, refused = run_in_order(engine, close(6), reply)
    assert isinstance(closed, Case) and isinstance(refused, CaseClosedError)
    case, notes, _ = committed(engine, resolved)
    assert (case.status, case.version, notes) == (S.CLOSED, 7, 1)


def test_two_replies_together_are_both_saved_and_resume_the_case_once(engine, waiting):
    replies = [do(waiting.customer, add_reply, waiting.case.id, body=f"{BODY} {n}") for n in (1, 2)]
    results = run_in_order(engine, *replies)
    assert [note.body for note in results] == [f"{BODY} 1", f"{BODY} 2"]
    case, notes, moves = committed(engine, waiting)
    assert (case.status, case.version, notes) == (S.IN_PROGRESS, 6, 2)
    assert moves == [S.IN_PROGRESS, S.WAITING_FOR_CUSTOMER, S.IN_PROGRESS]


def test_an_internal_note_does_not_get_in_the_way_of_closure(engine, resolved):
    case_id = resolved.case.id
    before, *_ = committed(engine, resolved)
    note = do(resolved.agents[0], add_internal_note, case_id, body=BODY)
    # Written just before, and even while the customer confirms what they saw earlier.
    in_own_session(engine, *note[:2], *note[2], **note[3])()
    after, notes, _ = committed(engine, resolved)
    assert (after.version, after.updated_at, notes) == (before.version, before.updated_at, 1)
    confirm = do(resolved.customer, confirm_closure, case_id, version=before.version)
    saved_note, closed = run_in_order(engine, note, confirm)
    assert isinstance(saved_note, CaseNote) and isinstance(closed, Case)
    case, notes, _ = committed(engine, resolved)
    assert (case.status, notes) == (S.CLOSED, 2)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("to the queue", CasePermissionError),  # still visible: it is in their team's queue
        ("to a teammate", CaseNotFoundError),
        ("to triage", CaseNotFoundError),
    ],
)
@pytest.mark.parametrize("add", [add_reply, add_internal_note])
def test_an_agent_unassigned_while_their_note_waits(engine, waiting, change, error, add):
    agent, teammate = waiting.agents
    unassign = do(
        waiting.manager,
        assign_case,
        waiting.case.id,
        version=4,
        team_id=None if change == "to triage" else waiting.team.id,
        assignee_id=teammate.id if change == "to a teammate" else None,
    )
    note = do(agent, add, waiting.case.id, body=BODY)
    unassigned, refused = run_in_order(engine, unassign, note)
    assert isinstance(unassigned, Case)
    assert type(refused) is error
    assert committed(engine, waiting)[1] == 0


@pytest.mark.parametrize("loss", ["deactivated", "role removed", "made a customer"])
def test_a_writer_who_lost_access_while_waiting(engine, waiting, loss):
    agent = waiting.agents[0]

    def take_away(session, _caller):
        session.scalars(select(Case.id).where(Case.id == waiting.case.id).with_for_update()).one()
        user = session.get_one(User, agent.id)
        if loss == "deactivated":
            user.is_active = False
        elif loss == "role removed":
            user.roles = []
        else:
            user.roles = [*user.roles, get_role(session, RoleName.CUSTOMER)]
        session.commit()

    note = do(agent, add_reply, waiting.case.id, body=BODY)
    _, refused = run_in_order(engine, do(waiting.manager, take_away), note)
    assert isinstance(refused, CaseNotFoundError)
    assert committed(engine, waiting)[1] == 0


@pytest.mark.parametrize("route", AUTHORS)
def test_a_lock_timeout_saves_nothing_and_can_be_retried(
    engine, settings, waiting, auth, monkeypatch, route
):
    assert case_assignment.LOCK_TIMEOUT_MS == 5000
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    before = committed(engine, waiting)
    url = f"{CASES}/{waiting.case.id}/{route}"
    headers = auth(waiting.agents[0])
    app = create_app(settings)  # its own real connection pool
    with TestClient(app) as client:
        with Session(engine) as holder:
            holder.scalars(select(Case.id).with_for_update()).one()
            response = client.post(url, json={"body": BODY}, headers=headers)
            assert response.status_code == 409
            assert response.json() == {
                "detail": "Another change was in progress, so nothing was saved. Try again.",
                "code": "concurrent_update",
            }
        after = committed(engine, waiting)
        assert (after[0].version, *after[1:]) == (before[0].version, *before[1:])
        assert client.post(url, json={"body": BODY}, headers=headers).status_code == 201
    assert committed(engine, waiting)[1] == 1


def test_the_lock_timeout_does_not_outlive_its_transaction(engine, waiting, monkeypatch):
    """Checked on one physical connection, as a pool would hand it on."""
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    with engine.connect() as connection:

        def timeout():
            value = connection.scalar(text("SHOW lock_timeout"))
            connection.rollback()
            return value

        original = timeout()
        assert original != "100ms"
        with Session(connection) as session:
            caller = build_caller_context(session, session.get_one(User, waiting.manager.id))
            session.rollback()
            add_reply(session, caller, waiting.case.id, body=BODY)
            assert timeout() == original  # after a commit
            with Session(engine) as holder:
                holder.scalars(select(Case.id).with_for_update()).one()
                with pytest.raises(ConcurrentUpdateError):
                    add_reply(session, caller, waiting.case.id, body=BODY)
            assert timeout() == original  # after a rollback


def test_removed_members_are_not_left_with_access(session, world, write):
    """Leaving the team hides its queue at once; an assigned case stays writable."""
    session.execute(SupportTeamMember.__table__.delete())
    session.commit()
    assert outcome(write("agent", world.cases["a_queue"])) == (404, "case_not_found")
    assert write("agent", world.cases["a_agent"]).status_code == 201


def test_notes_are_ordered_when_timestamps_are_equal(session, world, read):
    case, now = world.cases["a_agent"], world.cases["a_agent"].created_at
    for body, at in (("2", now), ("3", now), ("1", now - timedelta(minutes=1))):
        session.add(
            CaseNote(
                case_id=case.id,
                author_user_id=world.users["agent"].id,
                visibility=CaseVisibility.CUSTOMER,
                body=body,
                created_at=at,
            )
        )
        session.flush()
    session.commit()
    assert [item["body"] for item in read("agent", case).json()["items"]] == ["1", "2", "3"]
