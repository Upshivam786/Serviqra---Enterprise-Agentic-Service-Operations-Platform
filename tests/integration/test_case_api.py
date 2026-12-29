"""Case routes: status codes, response shapes and validation."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.models import AuditEvent, Case, CaseEvent, CaseEventType, CaseVisibility, RoleName
from tests.integration.test_case_service import EVERY_CASE, VISIBLE

CASES = "/api/v1/cases"
BODY = {"subject": "Parcel has not arrived", "description": "Ordered two weeks ago."}
CUSTOMERS = ["customer_a", "customer_b"]
STAFF = ["agent", "teammate", "manager", "administrator", "auditor", "agent_manager"]

# Written out in full: a new field must be added here on purpose.
CUSTOMER_CASE_FIELDS = {
    "id",
    "case_number",
    "order_id",
    "subject",
    "description",
    "category",
    "status",
    "version",  # D17
    "created_at",
    "updated_at",
    "resolved_at",
    "closed_at",
}
CUSTOMER_EVENT_FIELDS = {
    "id",
    "occurred_at",
    "event_type",
    "from_status",
    "to_status",
    "resolution_summary",
}
STAFF_CASE_FIELDS = CUSTOMER_CASE_FIELDS | {
    "customer_id",
    "created_by_user_id",
    "team_id",
    "assigned_to_user_id",
    "priority",
}
STAFF_EVENT_FIELDS = CUSTOMER_EVENT_FIELDS | {"visibility", "actor_user_id", "details", "reason"}


def count(session, model):
    session.rollback()  # only durable rows
    return session.scalar(select(func.count()).select_from(model))


# --- Authentication and roles ---------------------------------------------------


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-token"}])
def test_every_route_needs_a_valid_token(client, headers):
    responses = [
        client.post(CASES, json=BODY, headers=headers),
        client.get(CASES, headers=headers),
        client.get(f"{CASES}/{uuid4()}", headers=headers),
    ]
    for response in responses:
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid or missing credentials"}
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_customer_plus_staff_is_forbidden_everywhere(client, make_user, auth):  # R3
    headers = auth(make_user(RoleName.CUSTOMER, RoleName.MANAGER))
    for response in (
        client.post(CASES, json=BODY, headers=headers),
        client.get(CASES, headers=headers),
        client.get(f"{CASES}/{uuid4()}", headers=headers),
    ):
        assert response.status_code == 403
        assert response.json() == {
            "detail": "This account's roles do not allow case operations.",
            "code": "role_conflict",
        }


# --- Create ---------------------------------------------------------------------


def test_customer_creates_a_case(client, session, shop, auth):
    body = BODY | {"category": "orders_delivery", "order_id": str(shop.a.order.id)}
    response = client.post(CASES, json=body, headers=auth(shop.a.user))
    assert response.status_code == 201
    created = response.json()
    assert set(created) == CUSTOMER_CASE_FIELDS
    assert {key: created[key] for key in body} == body
    assert created["status"] == "open"

    detail = client.get(f"{CASES}/{created['id']}", headers=auth(shop.a.user)).json()
    assert detail["case"] == created
    assert [event["event_type"] for event in detail["events"]] == ["created"]
    assert session.get(Case, detail["case"]["id"]).customer_id == shop.a.customer.id


@pytest.mark.parametrize("name", sorted(set(VISIBLE) - set(CUSTOMERS)))
def test_everyone_else_may_not_create(client, session, world, auth, name):  # D1, Q7
    response = client.post(CASES, json=BODY, headers=auth(world.users[name]))
    assert response.status_code == 403
    assert response.json() == {"detail": "Insufficient permissions.", "code": "forbidden"}
    assert count(session, Case) == len(EVERY_CASE)


@pytest.mark.parametrize(
    "field",
    [
        "id",
        "case_number",
        "customer_id",
        "created_by_user_id",
        "owner",
        "status",
        "priority",
        "team_id",
        "team",
        "assigned_to_user_id",
        "assignee",
        "version",
        "anything_else",
    ],
)
def test_create_refuses_fields_the_customer_may_not_set(client, session, shop, auth, field):
    response = client.post(CASES, json=BODY | {field: "high"}, headers=auth(shop.a.user))
    assert response.status_code == 422
    (error,) = response.json()["detail"]
    assert (error["type"], error["loc"]) == ("extra_forbidden", ["body", field])
    assert count(session, Case) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"subject": None},
        {"subject": ""},
        {"subject": "   "},
        {"subject": "x" * 201},
        {"subject": "nul\x00"},
        {"subject": "lone surrogate \ud800"},
        {"description": ""},
        {"description": "x" * 5001},
        {"category": "nonsense"},
        {"category": None},
        {"order_id": "not-a-uuid"},
        {"lone surrogate \ud800": 1},
    ],
    ids=str,
)
def test_create_validation(client, session, shop, auth, change):
    # Encoded here because the test client cannot send escaped surrogates itself.
    headers = auth(shop.a.user) | {"Content-Type": "application/json"}
    response = client.post(CASES, content=json.dumps(BODY | change), headers=headers)
    assert response.status_code == 422
    body = response.json()
    if isinstance(body["detail"], list):  # request validation: unchanged, no code
        assert set(body) == {"detail"}
    else:
        assert body["code"] == "invalid_case_text"
    assert count(session, Case) == 0


@pytest.mark.parametrize("missing", ["subject", "description"])
def test_create_needs_subject_and_description(client, shop, auth, missing):
    body = {key: value for key, value in BODY.items() if key != missing}
    assert client.post(CASES, json=body, headers=auth(shop.a.user)).status_code == 422


def test_another_customers_order_answers_like_a_missing_one(client, shop, auth):
    responses = [
        client.post(CASES, json=BODY | {"order_id": str(order_id)}, headers=auth(shop.a.user))
        for order_id in (shop.b.order.id, uuid4())
    ]
    assert [response.status_code for response in responses] == [422, 422]
    assert responses[0].content == responses[1].content
    assert responses[0].json() == {
        "detail": "The order was not found.",
        "code": "order_not_available",
    }


# --- List and view --------------------------------------------------------------


@pytest.mark.parametrize("name", VISIBLE)
def test_list_holds_exactly_the_visible_cases(client, world, auth, name):
    response = client.get(CASES, headers=auth(world.users[name]))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items", "total"}
    assert {item["id"] for item in body["items"]} == {
        str(world.cases[case].id) for case in VISIBLE[name]
    }
    assert body["total"] == len(VISIBLE[name])


@pytest.mark.parametrize("name", VISIBLE)
def test_hidden_and_missing_cases_answer_identically(client, world, auth, name):
    headers = auth(world.users[name])
    missing = client.get(f"{CASES}/{uuid4()}", headers=headers)
    assert missing.status_code == 404
    assert missing.json() == {"detail": "Case not found.", "code": "case_not_found"}
    for case_name, case in world.cases.items():
        response = client.get(f"{CASES}/{case.id}", headers=headers)
        if case_name in VISIBLE[name]:
            assert response.status_code == 200
            assert response.json()["case"]["id"] == str(case.id)
        else:
            assert (response.status_code, response.content) == (404, missing.content)


@pytest.fixture
def history(session, world):
    """A case assigned to `agent`, with secrets in events the customer may see."""
    case, agent = world.cases["a_agent"], world.users["agent"]
    secrets = {"priority": "critical", "team_id": str(case.team_id), "assignee": str(agent.id)}
    for event_type, visibility in (
        (CaseEventType.CREATED, CaseVisibility.CUSTOMER),
        (CaseEventType.STATUS_CHANGED, CaseVisibility.CUSTOMER),
        (CaseEventType.ASSIGNED, CaseVisibility.INTERNAL),
    ):
        session.add(
            CaseEvent(
                case_id=case.id,
                actor_user_id=agent.id,
                event_type=event_type,
                visibility=visibility,
                details=secrets,
            )
        )
        session.flush()
    session.commit()
    return case


# Query parameters and headers must not be able to switch the schema.
@pytest.mark.parametrize("query", ["", "?view=staff&role=manager&is_customer=false"])
def test_customers_never_receive_internal_fields(client, world, auth, history, query):  # D5
    headers = auth(world.users["customer_a"]) | {"X-Role": "manager"}
    detail = client.get(f"{CASES}/{history.id}{query}", headers=headers)
    assert set(detail.json()) == {"case", "events"}
    assert set(detail.json()["case"]) == CUSTOMER_CASE_FIELDS
    assert [e["event_type"] for e in detail.json()["events"]] == ["created", "status_changed"]
    assert all(set(event) == CUSTOMER_EVENT_FIELDS for event in detail.json()["events"])

    listed = client.get(f"{CASES}{query}", headers=headers)
    assert len(listed.json()["items"]) == 3
    assert all(set(item) == CUSTOMER_CASE_FIELDS for item in listed.json()["items"])

    for secret in ("critical", str(history.team_id), str(history.assigned_to_user_id)):
        assert secret not in detail.text and secret not in listed.text


@pytest.mark.parametrize("name", sorted(set(STAFF) - {"teammate"}))
def test_staff_receive_internal_fields(client, world, auth, history, name):
    headers = auth(world.users[name])
    detail = client.get(f"{CASES}/{history.id}", headers=headers).json()
    assert set(detail["case"]) == STAFF_CASE_FIELDS
    assert detail["case"]["priority"] == "medium"
    assert detail["case"]["team_id"] == str(history.team_id)
    assert detail["case"]["assigned_to_user_id"] == str(world.users["agent"].id)
    assert [e["event_type"] for e in detail["events"]] == ["created", "status_changed", "assigned"]
    assert all(set(event) == STAFF_EVENT_FIELDS for event in detail["events"])
    items = client.get(CASES, headers=headers).json()["items"]
    assert items and all(set(item) == STAFF_CASE_FIELDS for item in items)


# --- Page limits and identifiers ------------------------------------------------


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=-1", "offset=-1", "limit=x"])
def test_page_limits_are_validated(client, shop, auth, query):
    headers = auth(shop.a.user)
    assert client.get(f"{CASES}?{query}", headers=headers).status_code == 422
    # The same bounds as orders.
    assert client.get(f"/api/v1/orders?{query}", headers=headers).status_code == 422


def test_paging(client, world, auth):
    headers = auth(world.users["customer_a"])
    assert client.get(f"{CASES}?limit=1", headers=headers).status_code == 200
    assert client.get(f"{CASES}?limit=100", headers=headers).status_code == 200
    page = client.get(CASES, params={"limit": 1, "offset": 1}, headers=headers).json()
    assert [item["id"] for item in page["items"]] == [str(world.cases["a_queue"].id)]
    assert page["total"] == 3


def test_a_malformed_case_id_is_a_validation_error(client, shop, auth):
    assert client.get(f"{CASES}/not-a-uuid", headers=auth(shop.a.user)).status_code == 422


# --- Audit ----------------------------------------------------------------------


@pytest.mark.parametrize("name", ["administrator", "auditor"])
def test_no_case_data_is_returned_when_the_read_audit_fails(client, session, world, auth, name):
    headers = auth(world.users[name])
    assert client.get(CASES, headers=headers).status_code == 200
    assert count(session, AuditEvent) == 1  # D10
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    quiet = TestClient(client.app, raise_server_exceptions=False)
    for path in (CASES, f"{CASES}/{world.cases['a_queue'].id}"):
        response = quiet.get(path, headers=headers)
        assert (response.status_code, response.text) == (500, "Internal Server Error")


# --- OpenAPI --------------------------------------------------------------------


def test_openapi_describes_the_case_routes(client):
    schema = client.get("/openapi.json").json()
    assert set(schema["paths"][CASES]) == {"get", "post"}
    assert set(schema["paths"][f"{CASES}/{{case_id}}"]) == {"get", "patch"}
    models = schema["components"]["schemas"]
    assert set(models["CustomerCaseResponse"]["properties"]) == CUSTOMER_CASE_FIELDS
    assert set(models["CustomerCaseEventResponse"]["properties"]) == CUSTOMER_EVENT_FIELDS
    assert set(models["StaffCaseResponse"]["properties"]) == STAFF_CASE_FIELDS
    assert set(models["StaffCaseEventResponse"]["properties"]) == STAFF_EVENT_FIELDS
    assert models["CaseCreateRequest"]["additionalProperties"] is False
    assert set(models["CaseCreateRequest"]["properties"]) == {
        "subject",
        "description",
        "category",
        "order_id",
    }


def documented_codes(client, method, path, *, unavailable=frozenset({"unavailable"})):
    responses = client.get("/openapi.json").json()["paths"][path][method]["responses"]
    codes = {
        status: set(response["content"]["application/json"]["examples"])
        for status, response in responses.items()
        if "examples" in response.get("content", {}).get("application/json", {})
    }
    assert codes.pop("503") == unavailable  # every route documents it (D39)
    return codes


def test_openapi_documents_the_error_codes(client):
    assert documented_codes(client, "post", CASES) == {
        "403": {"forbidden", "role_conflict"},
        "422": {"invalid_case_text", "order_not_available"},
    }
    assert documented_codes(client, "get", CASES) == {"403": {"forbidden", "role_conflict"}}
    assert documented_codes(client, "get", f"{CASES}/{{case_id}}") == {
        "403": {"role_conflict"},
        "404": {"case_not_found"},
    }
    assert documented_codes(client, "put", f"{CASES}/{{case_id}}/assignment") == {
        "403": {"forbidden", "role_conflict"},
        "404": {"case_not_found", "team_not_found"},
        "409": {"case_closed", "stale_version", "concurrent_update"},
        "422": {"inactive_team", "assignee_not_eligible"},
    }
    assert documented_codes(client, "post", f"{CASES}/{{case_id}}/claim") == {
        "403": {"forbidden", "role_conflict"},
        "404": {"case_not_found"},
        "409": {
            "case_closed",
            "already_assigned",
            "not_claimable",
            "stale_version",
            "concurrent_update",
        },
        "422": {"inactive_team", "assignee_not_eligible"},
    }
    changed = {"invalid_transition", "stale_version", "concurrent_update"}
    for route, conflicts, invalid in (
        (
            "status",
            {"case_closed", "assignee_required", "approval_open"},
            {"missing_content", "invalid_content", "unexpected_content"},
        ),
        ("escalate", {"case_closed"}, {"missing_content", "invalid_content"}),
        ("confirm-closure", {"case_closed"}, None),
        ("reopen", set(), {"missing_content", "invalid_content"}),
    ):
        expected = {
            "403": {"forbidden", "role_conflict"},
            "404": {"case_not_found"},
            "409": changed | conflicts,
        }
        if invalid:
            expected["422"] = invalid
        assert documented_codes(client, "post", f"{CASES}/{{case_id}}/{route}") == expected
    assert documented_codes(client, "patch", f"{CASES}/{{case_id}}") == {
        "403": {"forbidden", "role_conflict"},
        "404": {"case_not_found"},
        "409": {"case_closed", "stale_version", "concurrent_update"},
    }
    for route in ("replies", "internal-notes"):
        assert documented_codes(client, "post", f"{CASES}/{{case_id}}/{route}") == {
            "403": {"forbidden", "role_conflict"},
            "404": {"case_not_found"},
            "409": {"case_closed", "concurrent_update", "request_id_reused"},
            "422": {"invalid_note_text"},
        }
    assert documented_codes(client, "get", f"{CASES}/{{case_id}}/notes") == {
        "403": {"role_conflict"},
        "404": {"case_not_found"},
    }
    models = client.get("/openapi.json").json()["components"]["schemas"]
    assert set(models["DomainErrorResponse"]["required"]) == {"detail", "code"}
