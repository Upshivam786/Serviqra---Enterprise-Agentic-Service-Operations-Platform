"""Replies and internal notes sent twice are saved once (M5, D36)."""

import re
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    AuditEvent,
    Case,
    CaseEvent,
    CaseNote,
    CaseStatus,
    CaseVisibility,
    RoleName,
    ToolCall,
)
from app.services import case_assignment
from app.services.case_assignment import assign_case
from app.services.errors import CaseClosedError, ConcurrentUpdateError, RequestIdReusedError
from app.services.note_requests import add_note_once
from tests.integration import test_case_notes as base
from tests.integration.conftest import PASSWORD
from tests.integration.test_case_api import CASES, VISIBLE
from tests.integration.test_case_assignment import outcome, run_together, set_status
from tests.integration.test_case_lifecycle import in_own_session

waiting = base.waiting
BODY = "Synthetic keyed text 7Q4"
KEY = b"k" * 32
S, V = CaseStatus, CaseVisibility
ROUTES = {"replies": V.CUSTOMER, "internal-notes": V.INTERNAL}


@pytest.fixture
def send(client, world, auth):
    def send(name, case, key, route="replies", body=BODY):
        headers = auth(world.users[name]) | ({"Idempotency-Key": str(key)} if key else {})
        return client.post(f"{CASES}/{case.id}/{route}", json={"body": body}, headers=headers)

    return send


def numbers(session):
    session.rollback()
    return [
        session.scalar(select(func.count()).select_from(model))
        for model in (CaseNote, CaseEvent, AuditEvent, ToolCall)
    ] + [sorted(session.scalars(select(Case.version)))]


WRITERS = [
    ("customer_a", "replies"),
    ("agent", "replies"),
    ("agent", "internal-notes"),
    ("manager", "internal-notes"),
]
every_writer = pytest.mark.parametrize(("name", "route"), WRITERS)


@every_writer
def test_a_repeat_gets_the_first_note(session, world, send, name, route):
    case, key = world.cases["a_agent"], uuid4()
    set_status(session, case, S.WAITING_FOR_CUSTOMER)
    first = send(name, case, key, route)
    assert first.status_code == 201
    before = numbers(session)
    for _ in range(2):
        repeat = send(name, case, key, route)
        assert (repeat.status_code, repeat.json()) == (201, first.json())
    assert numbers(session) == before
    assert before[0] == 1
    # A new key, or none as before, is a new message, also with the same text.
    for other in (uuid4(), None):
        assert send(name, case, other, route).json()["id"] != first.json()["id"]
    assert numbers(session)[0] == 3


def test_one_key_for_something_else_is_refused(session, world, send):
    case, key = world.cases["a_agent"], uuid4()
    assert send("agent", case, key).status_code == 201
    before = numbers(session)
    refused = [
        send("agent", case, key, body=BODY + " "),
        send("agent", case, key, "internal-notes"),
        send("agent", world.cases["b_agent_in_other_team"], key),
    ]
    assert [outcome(one) for one in refused] == [(409, "request_id_reused")] * 3
    assert numbers(session) == before


def test_a_key_counts_for_one_user(session, world, send):
    case, key = world.cases["a_agent"], uuid4()
    notes = {send(name, case, key).json()["id"] for name in ("agent", "manager", "customer_a")}
    assert len(notes) == 3


def test_a_repeat_on_a_case_closed_since(session, world, send):
    case, key = world.cases["a_agent"], uuid4()
    first = send("agent", case, key)
    set_status(session, case, S.CLOSED)
    assert send("agent", case, key).json() == first.json()
    assert outcome(send("agent", case, uuid4())) == (409, "case_closed")


@pytest.mark.parametrize("route", ROUTES)
def test_a_repeat_without_access_learns_nothing(session, world, send, route):
    case, key = world.cases["a_agent"], uuid4()
    assert send("agent", case, key, route).status_code == 201
    teammate = world.users["teammate"].id
    manager, team = world.callers["manager"], case.team_id
    assign_case(session, manager, case.id, version=case.version, team_id=team, assignee_id=teammate)
    hidden = send("agent", case, key, route)
    missing = send("agent", type("Missing", (), {"id": uuid4()}), uuid4(), route)
    assert (hidden.status_code, hidden.content) == (404, missing.content)
    # Seen in the queue again, but not theirs: writing there is not allowed either.
    assign_case(session, manager, case.id, version=case.version, team_id=team, assignee_id=None)
    assert send("agent", case, key, route).content == missing.content


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("name", VISIBLE)
def test_a_key_opens_nothing(session, world, send, name, route):
    """With a key, every role gets the same answer on every case as without one."""
    for case in world.cases.values():
        without, with_key = (send(name, case, key, route) for key in (None, uuid4()))
        assert outcome(with_key) == outcome(without)


def test_a_refused_request_does_not_use_up_its_key(session, world, send):
    case, key = world.cases["a_agent"], uuid4()
    assert outcome(send("agent", case, key, body=" ")) == (422, "invalid_note_text")
    set_status(session, case, S.CLOSED)
    assert outcome(send("agent", case, key)) == (409, "case_closed")
    set_status(session, case, S.IN_PROGRESS)
    assert send("agent", case, key).status_code == 201


def test_a_key_must_be_a_uuid(world, send):
    assert send("agent", world.cases["a_agent"], "again").status_code == 422


def test_what_is_kept_holds_no_text(session, world, send, caplog):
    case, key = world.cases["a_agent"], uuid4()
    note = send("agent", case, key).json()
    (row,) = session.scalars(select(ToolCall))
    assert (row.user_id, row.request_id) == (world.users["agent"].id, key)
    assert row.result == {"note_id": note["id"]}
    actions = [event.action for event in session.scalars(select(AuditEvent))]
    assert actions == ["case.note_added"]  # it was no tool of an AI agent
    assert BODY not in caplog.text


def test_internal_notes_reach_no_customer_by_any_route(client, session, world, auth, send):
    case, key, secret = world.cases["a_agent"], uuid4(), "Synthetic secret 9Z1"
    note = send("agent", case, key, "internal-notes", secret).json()
    send("agent", case, uuid4(), "replies", "For the customer")
    headers = auth(world.users["customer_a"])
    paths = client.get("/openapi.json").json()["paths"]
    reads = [path for path, methods in paths.items() if "get" in methods and "{" in path]
    reads += [path for path, methods in paths.items() if "get" in methods and "{" not in path]
    assert f"{CASES}/{{case_id}}/notes" in reads
    answers = [
        client.get(re.sub(r"{\w+}", value, path), headers=headers)
        for path in reads
        for value in (str(case.id), note["id"])
    ]
    # Nor by writing: with the key of the colleague, with the same text, or by a reply.
    answers += [
        send("customer_a", case, key, route, body)
        for route in ROUTES
        for body in (secret[:-1], "Thank you")
    ]
    assert any("For the customer" in one.text for one in answers)
    for answer in answers:
        assert secret not in answer.text
        assert note["id"] not in answer.text.replace(str(answer.request.url), "")
        assert "internal_note" not in answer.text
        assert str(world.users["agent"].id) not in answer.text


# --- With separate connections and real commits ---------------------------------


def scalar(engine, query):
    # Closed at once: an open transaction would hold up the clean-up of `live`.
    with Session(engine) as session:
        return session.scalar(query)


def note(user, case_id, key, body=BODY, visibility=V.CUSTOMER):
    options = {"body": body, "visibility": visibility, "request_id": key, "hash_key": KEY}
    return base.do(user, add_note_once, case_id, **options)


def alone(engine, request):
    user, operation, args, kwargs = request
    return in_own_session(engine, user, operation, *args, **kwargs)


@pytest.mark.parametrize("visibility", list(V))
def test_simultaneous_sends_are_saved_once(engine, waiting, visibility):
    key, writer = uuid4(), waiting.agents[0]
    request = note(writer, waiting.case.id, key, visibility=visibility)
    results = run_together(*[alone(engine, request)] * 6)
    assert len({one.id for one in results}) == 1
    assert scalar(engine, select(func.count()).select_from(CaseNote)) == 1
    version = scalar(engine, select(Case.version))
    assert version == 4 + (visibility is V.CUSTOMER)


def test_a_second_send_waits_for_the_first(engine, waiting):
    request = note(waiting.customer, waiting.case.id, uuid4())
    first, second = base.run_in_order(engine, request, request)
    assert first.id == second.id
    # The reply of the customer resumed the case once (D4).
    moves = select(func.count()).where(
        CaseEvent.actor_user_id.is_(None), CaseEvent.to_status == S.IN_PROGRESS
    )
    assert scalar(engine, moves) == 1


def test_another_text_with_the_same_key_at_once(engine, waiting):
    key, writer, case_id = uuid4(), waiting.agents[0], waiting.case.id
    first, second = base.run_in_order(
        engine, note(writer, case_id, key), note(writer, case_id, key, body="Another")
    )
    assert first.body == BODY
    assert isinstance(second, RequestIdReusedError)
    assert scalar(engine, select(func.count()).select_from(CaseNote)) == 1


def test_waiting_too_long_saves_nothing_and_can_be_repeated(engine, waiting, monkeypatch):
    monkeypatch.setattr(case_assignment, "LOCK_TIMEOUT_MS", 100)
    request = note(waiting.agents[0], waiting.case.id, uuid4())
    with Session(engine) as other:
        other.execute(select(Case.id).with_for_update())
        (refused,) = run_together(alone(engine, request))
    assert isinstance(refused, ConcurrentUpdateError)
    assert scalar(engine, select(func.count()).select_from(ToolCall)) == 0
    assert alone(engine, request)().body == BODY


def test_a_case_closed_while_the_reply_waits(engine, waiting):
    manager, writer, case_id = waiting.manager, waiting.agents[0], waiting.case.id
    user, change, args, kwargs = base.resolve(waiting, 4)
    in_own_session(engine, user, change, *args, **kwargs)()
    close = base.do(manager, change, case_id, version=5, status=S.CLOSED)
    closed, refused = base.run_in_order(engine, close, note(writer, case_id, uuid4()))
    assert closed.status is S.CLOSED
    assert isinstance(refused, CaseClosedError)
    assert scalar(engine, select(func.count()).select_from(CaseNote)) == 0


def test_with_the_cookie_of_a_browser(client, session, world, settings):
    """As the web app sends it: from its own address, with the cookie."""
    case, key = world.cases["a_agent"], str(uuid4())
    origin = {"Origin": settings.web_origin}
    login = {"email": "agent@example.com", "password": PASSWORD}
    client.base_url = "https://testserver"
    assert client.post("/api/v1/auth/session", json=login, headers=origin).status_code == 200
    url = f"{CASES}/{case.id}/replies"
    headers = {"Idempotency-Key": key}
    foreign = client.post(url, json={"body": BODY}, headers=headers | {"Origin": "https://x.test"})
    assert outcome(foreign) == (403, "foreign_origin")
    sent = [client.post(url, json={"body": BODY}, headers=headers | origin) for _ in range(2)]
    assert sent[0].status_code == 201 and sent[0].json() == sent[1].json()
    assert RoleName.SUPPORT_AGENT in world.users["agent"].role_names
