from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from sqlalchemy import select

from app.models import AuditEvent, RoleName
from app.repositories.users import get_role
from app.security.tokens import create_access_token
from tests.integration.conftest import PASSWORD

LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"


def login(client, email="user@example.com", password=PASSWORD):
    return client.post(LOGIN, json={"email": email, "password": password})


def test_login_returns_a_working_token(client, make_user, settings, session):
    user = make_user(RoleName.MANAGER)
    response = login(client, email="User@Example.com")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert set(body) == {"access_token", "token_type", "expires_in"}
    assert body["expires_in"] == settings.access_token_expire_minutes * 60

    me = client.get(ME, headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200
    assert me.json() == {
        "id": str(user.id),
        "email": "user@example.com",
        "full_name": "Synthetic User",
        "roles": ["manager"],
    }
    event = session.scalars(select(AuditEvent)).one()
    assert (event.action, event.actor_user_id) == ("auth.login_succeeded", user.id)


def test_every_login_failure_looks_the_same(client, make_user, session):
    make_user(RoleName.CUSTOMER)
    make_user(RoleName.CUSTOMER, email="inactive@example.com", is_active=False)
    responses = [
        login(client, password="wrong-password"),
        login(client, email="nobody@example.com"),
        login(client, email="inactive@example.com"),
    ]
    assert {r.status_code for r in responses} == {401}
    assert {r.text for r in responses} == {'{"detail":"Incorrect email or password"}'}
    events = session.scalars(select(AuditEvent)).all()
    assert sorted(e.details["reason"] for e in events) == ["inactive_user", "wrong_password"]


def test_validation_errors_do_not_echo_the_password(client):
    response = client.post(LOGIN, json={"email": "not-an-email", "password": PASSWORD})
    assert response.status_code == 422
    assert PASSWORD not in response.text


def test_login_rejects_attempts_to_supply_roles(client, make_user):
    make_user(RoleName.CUSTOMER)
    response = client.post(
        LOGIN,
        json={"email": "user@example.com", "password": PASSWORD, "roles": ["administrator"]},
    )
    assert response.status_code == 422


@pytest.mark.parametrize("header", [None, "Bearer garbage", "Basic dXNlcjpwYXNz", "Bearer"])
def test_missing_or_malformed_credentials(client, header):
    response = client.get(ME, headers={"Authorization": header} if header else {})
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_expired_token_is_rejected(client, make_user, settings):
    user = make_user(RoleName.CUSTOMER)
    key = settings.jwt_secret_key.get_secret_value()
    claims = jwt.decode(
        create_access_token(user.id, settings),
        key,
        algorithms=["HS256"],
        audience=settings.jwt_audience,
    )

    def get_me():
        token = jwt.encode(claims, key, algorithm="HS256")
        return client.get(ME, headers={"Authorization": f"Bearer {token}"}).status_code

    assert get_me() == 200
    claims["exp"] = datetime.now(UTC) - timedelta(seconds=1)
    assert get_me() == 401


def test_token_stops_working_when_user_is_deactivated_or_unknown(
    client, make_user, auth, session, settings
):
    user = make_user(RoleName.CUSTOMER)
    assert client.get(ME, headers=auth(user)).status_code == 200
    user.is_active = False
    session.commit()
    assert client.get(ME, headers=auth(user)).status_code == 401
    unknown = create_access_token(uuid4(), settings)
    assert client.get(ME, headers={"Authorization": f"Bearer {unknown}"}).status_code == 401


def test_role_changes_apply_to_existing_tokens(client, make_user, auth, session):
    user = make_user(RoleName.MANAGER)
    headers = auth(user)
    assert client.get("/api/v1/orders", headers=headers).status_code == 200
    user.roles = [get_role(session, RoleName.SUPPORT_AGENT)]
    session.commit()
    assert client.get("/api/v1/orders", headers=headers).status_code == 403
