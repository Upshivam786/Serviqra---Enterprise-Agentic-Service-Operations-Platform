from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.models import AuditEvent, RoleName
from app.security.dependencies import require_roles

ORDERS = "/api/v1/orders"


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        (RoleName.CUSTOMER, 200),
        (RoleName.SUPPORT_AGENT, 200),  # D12
        (RoleName.MANAGER, 200),
        (RoleName.ADMINISTRATOR, 200),
        (RoleName.AUDITOR, 200),
    ],
)
def test_role_matrix(client, make_user, auth, role, expected):
    assert client.get(ORDERS, headers=auth(make_user(role))).status_code == expected


def test_user_without_roles_is_forbidden(client, make_user, auth):
    assert client.get(ORDERS, headers=auth(make_user())).status_code == 403


def test_anonymous_access_is_rejected(client):
    assert client.get(ORDERS).status_code == 401
    assert client.get(f"{ORDERS}/{uuid4()}").status_code == 401


def test_require_roles_refuses_an_empty_list():
    with pytest.raises(ValueError, match="at least one role"):
        require_roles()


def test_customer_sees_only_their_own_orders(client, shop, auth):
    headers = auth(shop.a.user)
    assert [o["id"] for o in client.get(ORDERS, headers=headers).json()] == [str(shop.a.order.id)]

    own = client.get(f"{ORDERS}/{shop.a.order.id}", headers=headers)
    assert own.status_code == 200
    assert own.json()["amount"] == "10.50"
    assert own.json()["currency"] == "INR"

    other = client.get(f"{ORDERS}/{shop.b.order.id}", headers=headers)
    missing = client.get(f"{ORDERS}/{uuid4()}", headers=headers)
    assert other.status_code == missing.status_code == 404
    assert other.json() == missing.json()


def test_customer_id_parameter_cannot_widen_access(client, shop, auth):
    response = client.get(
        ORDERS, params={"customer_id": str(shop.b.customer.id)}, headers=auth(shop.a.user)
    )
    assert [o["id"] for o in response.json()] == [str(shop.a.order.id)]


def test_customer_login_without_a_customer_record_sees_nothing(client, shop, make_user, auth):
    headers = auth(make_user(RoleName.CUSTOMER))
    assert client.get(ORDERS, headers=headers).json() == []
    assert client.get(f"{ORDERS}/{shop.a.order.id}", headers=headers).status_code == 404


def test_a_support_agent_without_cases_sees_no_order(client, shop, make_user, auth):  # D12
    headers = auth(make_user(RoleName.SUPPORT_AGENT))
    assert client.get(ORDERS, headers=headers).json() == []
    hidden = client.get(f"{ORDERS}/{shop.a.order.id}", headers=headers)
    missing = client.get(f"{ORDERS}/{uuid4()}", headers=headers)
    assert hidden.status_code == missing.status_code == 404
    assert hidden.content == missing.content


@pytest.mark.parametrize("role", [RoleName.MANAGER, RoleName.ADMINISTRATOR, RoleName.AUDITOR])
def test_privileged_roles_see_all_orders(client, shop, make_user, auth, role):
    headers = auth(make_user(role))
    expected = {str(shop.a.order.id), str(shop.b.order.id)}
    assert {o["id"] for o in client.get(ORDERS, headers=headers).json()} == expected
    for order_id in expected:
        assert client.get(f"{ORDERS}/{order_id}", headers=headers).status_code == 200


def committed_audit_events(session):
    # Discard anything uncommitted, so only durable events are returned.
    session.rollback()
    return session.scalars(select(AuditEvent)).all()


AUDITED = pytest.mark.parametrize("role", [RoleName.AUDITOR, RoleName.ADMINISTRATOR])  # C2


@AUDITED
def test_list_is_audited(client, shop, make_user, auth, session, role):
    auditor = make_user(role)
    response = client.get(ORDERS, params={"limit": 1, "offset": 1}, headers=auth(auditor))
    (event,) = committed_audit_events(session)
    assert (event.action, event.entity_type, event.entity_id) == ("order.listed", "order", None)
    assert event.actor_user_id == auditor.id
    assert event.details == {"limit": 1, "offset": 1, "order_ids": [str(shop.b.order.id)]}
    assert [o["id"] for o in response.json()] == event.details["order_ids"]


@AUDITED
def test_single_reads_are_audited_even_when_missing(client, shop, make_user, auth, session, role):
    auditor = make_user(role)
    missing_id = uuid4()
    assert client.get(f"{ORDERS}/{shop.a.order.id}", headers=auth(auditor)).status_code == 200
    assert client.get(f"{ORDERS}/{missing_id}", headers=auth(auditor)).status_code == 404
    events = committed_audit_events(session)
    assert len(events) == 2
    assert {(e.action, e.actor_user_id, e.entity_id, e.details["found"]) for e in events} == {
        ("order.viewed", auditor.id, shop.a.order.id, True),
        ("order.viewed", auditor.id, missing_id, False),
    }


@AUDITED
def test_an_audited_role_with_another_role_is_still_audited(
    client, shop, make_user, auth, session, role
):
    user = make_user(role, RoleName.MANAGER)
    assert client.get(ORDERS, headers=auth(user)).status_code == 200
    assert len(committed_audit_events(session)) == 1


@AUDITED
@pytest.mark.parametrize("single", [False, True], ids=["list", "single"])
def test_no_data_is_returned_when_the_audit_write_fails(
    client, shop, make_user, auth, session, single, role
):
    headers = auth(make_user(role))
    path = f"{ORDERS}/{shop.a.order.id}" if single else ORDERS
    # A real database failure. The test transaction rolls the rename back.
    session.execute(text("ALTER TABLE audit_events RENAME TO audit_events_unavailable"))
    session.commit()
    response = TestClient(client.app, raise_server_exceptions=False).get(path, headers=headers)
    assert response.status_code == 500
    assert response.text == "Internal Server Error"


@pytest.mark.parametrize("role", [RoleName.CUSTOMER, RoleName.MANAGER])
def test_other_roles_do_not_create_read_events(client, shop, make_user, auth, session, role):
    assert client.get(ORDERS, headers=auth(make_user(role))).status_code == 200
    assert committed_audit_events(session) == []
