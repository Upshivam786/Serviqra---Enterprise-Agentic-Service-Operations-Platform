"""The session of a browser: its cookie, how long it lasts, and who may use it (D83, D88)."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient

from app.core.config import Environment
from app.models import RoleName
from app.security.tokens import InvalidTokenError, create_access_token, decode_session_token
from tests.conftest import make_settings
from tests.integration.conftest import PASSWORD

SESSION, ME, CASES = "/api/v1/auth/session", "/api/v1/auth/me", "/api/v1/cases"
COOKIE = "serviqra_session"
ORIGIN = {"Origin": "http://localhost:5173"}


@pytest.fixture
def browser(client):
    """Like a browser: HTTPS, keeps cookies, and names the origin of what it changes."""
    with TestClient(client.app, base_url="https://testserver") as browser:
        yield browser


def sign_in(browser, email="user@example.com", password=PASSWORD, headers=ORIGIN):
    return browser.post(SESSION, json={"email": email, "password": password}, headers=headers)


@pytest.fixture
def token(settings):
    """A cookie that started and was last renewed this long ago."""

    def make(user, *, started=timedelta(0), issued=timedelta(0), drop=None, **changes):
        now = datetime.now(UTC)
        claims = {
            "sub": str(user.id),
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "iat": now - issued,
            "exp": now + timedelta(days=1),  # so that only our own rules can end it
            "auth_time": int((now - started).timestamp()),
            "type": "session",
        } | changes
        claims.pop(drop, None)
        return jwt.encode(claims, settings.jwt_secret_key.get_secret_value(), algorithm="HS256")

    return make


def ask(browser, token, path=ME):
    browser.cookies.clear()
    return browser.get(path, headers={"Cookie": f"{COOKIE}={token}"})


def test_signing_in_sets_a_cookie_that_no_script_can_read(browser, make_user, settings):
    user = make_user(RoleName.SUPPORT_AGENT)
    response = sign_in(browser, email="User@Example.com")
    assert response.status_code == 200
    assert response.json() == {
        "id": str(user.id),
        "email": "user@example.com",
        "full_name": "Synthetic User",
        "roles": ["support_agent"],
    }
    assert response.headers["Cache-Control"] == "no-store"
    session, known = sorted(response.headers.get_list("set-cookie"), key=lambda c: "browser" in c)
    value, *rules = session.split("; ")
    assert value.startswith(f"{COOKIE}=")
    assert set(rules) == {"HttpOnly", "Secure", "SameSite=strict", "Path=/api", "Max-Age=1800"}
    assert {"HttpOnly", "Secure", "SameSite=strict", "Path=/api/v1/auth"} <= set(known.split("; "))
    assert "user" not in known.lower() and str(user.id) not in known
    assert value.partition("=")[2] not in response.text
    assert browser.get(ME).json() == response.json()


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://evil.example"}, {"Origin": "null"}])
def test_other_sites_can_neither_sign_in_nor_out_nor_change_anything(browser, make_user, headers):
    make_user(RoleName.CUSTOMER)
    refused = sign_in(browser, headers=headers)
    assert (refused.status_code, refused.json()["code"]) == (403, "foreign_origin")
    assert "set-cookie" not in refused.headers

    assert sign_in(browser).status_code == 200
    case = {"subject": "Parcel", "description": "Late"}
    for response in (
        browser.post(CASES, json=case, headers=headers),
        browser.request("DELETE", SESSION, headers=headers),
    ):
        assert (response.status_code, response.json()["code"]) == (403, "foreign_origin")
    assert browser.get(CASES).json()["total"] == 0
    assert browser.get(ME).status_code == 200  # still signed in


def test_two_origins_are_refused(browser, make_user):
    make_user(RoleName.CUSTOMER)
    both = [("Origin", ORIGIN["Origin"]), ("Origin", "https://evil.example")]
    assert sign_in(browser, headers=both).status_code == 403


def test_changes_from_the_app_itself_work(browser, shop):
    assert sign_in(browser, email="login1@example.com").status_code == 200
    case = {"subject": "Parcel", "description": "Late"}
    assert browser.post(CASES, json=case, headers=ORIGIN).status_code == 201


def test_the_header_needs_no_origin_and_comes_first(browser, shop, make_user, auth):
    case = {"subject": "Parcel", "description": "Late"}
    header = auth(shop.a.user)
    assert browser.post(CASES, json=case, headers=header).status_code == 201
    make_user(RoleName.MANAGER)
    assert sign_in(browser).status_code == 200
    # As the customer of the header, not as the manager of the cookie.
    assert browser.get(ME, headers=header).json()["roles"] == ["customer"]
    # And a wrong header is not made good by the cookie.
    assert browser.get(ME, headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_header_and_cookie_cannot_stand_in_for_each_other(browser, make_user, settings, token):
    user = make_user(RoleName.MANAGER)
    assert ask(browser, create_access_token(user.id, settings)).status_code == 401
    header = {"Authorization": f"Bearer {token(user)}"}
    assert browser.get(ME, headers=header).status_code == 401


@pytest.mark.parametrize(
    ("minutes", "expected"), [(0, 200), (29.9, 200), (30, 401), (31, 401), (600, 401)]
)
def test_it_ends_after_30_minutes_without_a_request(browser, make_user, token, minutes, expected):
    idle = timedelta(minutes=minutes)
    assert ask(browser, token(make_user(), started=idle, issued=idle)).status_code == expected


@pytest.mark.parametrize(("hours", "expected"), [(9.99, 200), (10, 401), (11, 401)])
def test_it_ends_after_10_hours_in_any_case(browser, make_user, token, hours, expected):
    value = token(make_user(), started=timedelta(hours=hours))
    assert ask(browser, value).status_code == expected


def test_work_renews_it_but_keeps_when_it_started(browser, make_user, settings, token):
    user = make_user(RoleName.MANAGER)
    fresh = ask(browser, token(user, started=timedelta(hours=5), issued=timedelta(seconds=30)))
    assert "set-cookie" not in fresh.headers  # not with every request

    response = ask(browser, token(user, started=timedelta(hours=5), issued=timedelta(minutes=20)))
    cookie = response.headers["set-cookie"]
    assert {"HttpOnly", "Secure", "SameSite=strict", "Path=/api", "Max-Age=1800"} <= set(
        cookie.split("; ")
    )
    renewed = decode_session_token(cookie.partition("=")[2].partition(";")[0], settings)
    assert renewed.user_id == user.id
    age = datetime.now(UTC) - renewed.started
    assert timedelta(hours=5) <= age < timedelta(hours=5, minutes=1)


def test_near_the_end_it_is_renewed_only_until_the_end(browser, make_user, token):
    value = token(make_user(), started=timedelta(hours=9, minutes=50), issued=timedelta(minutes=5))
    cookie = ask(browser, value).headers["set-cookie"]
    seconds = int(cookie.partition("Max-Age=")[2].partition(";")[0])
    assert 9 * 60 < seconds <= 10 * 60


def test_shorter_limits_count_at_once(make_user, token, settings):
    shorter = settings.model_copy(update={"session_idle_minutes": 5, "session_max_hours": 1})
    user = make_user()
    for ages in ({"issued": timedelta(minutes=6)}, {"started": timedelta(hours=2)}):
        value = token(user, **ages)
        assert decode_session_token(value, settings).user_id == user.id
        with pytest.raises(InvalidTokenError):
            decode_session_token(value, shorter)


@pytest.mark.parametrize("claim", ["sub", "iss", "aud", "iat", "exp", "auth_time", "type"])
def test_a_cookie_without_a_claim_is_refused(browser, make_user, token, claim):
    assert ask(browser, token(make_user(), drop=claim)).status_code == 401


@pytest.mark.parametrize(
    "changes", [{"sub": "nobody"}, {"auth_time": "x"}, {"auth_time": 1e30}, {"aud": "other"}]
)
def test_a_cookie_with_a_wrong_claim_is_refused(browser, make_user, token, changes):
    assert ask(browser, token(make_user(), **changes)).status_code == 401


def test_a_garbled_or_unknown_cookie_is_refused(browser, make_user, token):
    user = make_user()
    assert ask(browser, "garbage").status_code == 401
    assert ask(browser, token(user) + "x").status_code == 401
    assert ask(browser, token(user, sub=str(uuid4()))).status_code == 401


def test_signing_out_removes_the_cookie(browser, make_user):
    make_user(RoleName.MANAGER)
    sign_in(browser)
    response = browser.request("DELETE", SESSION, headers=ORIGIN)
    assert response.status_code == 204
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f'{COOKIE}="";') and "Max-Age=0" in cookie and "Path=/api;" in cookie
    assert browser.get(ME).status_code == 401
    assert browser.request("DELETE", SESSION, headers=ORIGIN).status_code == 204  # again


def test_a_blocked_account_and_a_changed_role_count_at_once(browser, make_user, session):
    user = make_user(RoleName.MANAGER)
    sign_in(browser)
    assert browser.get("/api/v1/orders").status_code == 200
    user.roles = []
    session.commit()
    assert browser.get("/api/v1/orders").status_code == 403
    assert browser.get(ME).json()["roles"] == []
    user.is_active = False
    session.commit()
    blocked = browser.get(ME)
    assert blocked.status_code == 401 and "set-cookie" not in blocked.headers
    assert sign_in(browser).status_code == 401


def test_production_needs_an_https_address():
    production = {"environment": Environment.PRODUCTION}
    with pytest.raises(ValueError, match="WEB_ORIGIN"):
        make_settings(**production)
    assert make_settings(**production, web_origin="https://desk.example.com")


@pytest.mark.parametrize("origin", ["*", "null", "https://a.example/", "a.example", "ftp://a"])
def test_the_address_of_the_app_is_only_an_origin(origin):
    with pytest.raises(ValueError, match="web_origin"):
        make_settings(web_origin=origin)
