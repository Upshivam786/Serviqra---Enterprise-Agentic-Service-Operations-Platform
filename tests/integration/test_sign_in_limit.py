"""The limit on failed sign-ins (M4), at its edges and at the same moment."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text, update

from app.main import create_app
from app.models import AuditEvent, RoleName
from app.repositories import sign_ins
from app.services.sign_in_limit import SignInLimits, _network
from tests.integration.conftest import PASSWORD

SESSION, LOGIN = "/api/v1/auth/session", "/api/v1/auth/login"
ORIGIN = {"Origin": "http://localhost:5173"}
ME = "user@example.com"


@pytest.fixture
def at(client):
    """A browser at this address."""

    def at(address="192.0.2.1"):
        return TestClient(client.app, base_url="https://testserver", client=(address, 1))

    return at


@pytest.fixture
def limits(client):
    def limits(**changes):
        client.app.state.sign_in_limits = SignInLimits(**changes)

    return limits


@pytest.fixture
def age(session):
    def age(**by):
        session.execute(
            update(AuditEvent)
            .where(AuditEvent.entity_type == sign_ins.ENTITY)
            .values(occurred_at=AuditEvent.occurred_at - timedelta(**by))
        )
        session.commit()

    return age


WRONG = "not-the-password"


def attempt(browser, password=WRONG, email=ME, path=SESSION):
    return browser.post(path, json={"email": email, "password": password}, headers=ORIGIN)


def fail(browser, times, **more):
    assert [attempt(browser, **more).status_code for _ in range(times)] == [401] * times


def wait_of(response):
    assert (response.status_code, response.json()["code"]) == (429, "sign_in_limit_reached")
    return int(response.headers["Retry-After"])


@pytest.mark.parametrize("path", [SESSION, LOGIN])
def test_five_may_fail_and_the_sixth_waits(at, make_user, path):
    make_user(RoleName.MANAGER)
    browser = at()
    fail(browser, 4, path=path)
    assert attempt(browser, PASSWORD, path=path).status_code == 200  # the fifth is still fine

    stranger = at("192.0.2.2")
    fail(stranger, 5, path=path)
    # Even the right password is refused now, so guessing on tells nothing.
    assert 55 <= wait_of(attempt(stranger, PASSWORD, path=path)) <= 60


def test_an_unknown_email_is_treated_exactly_alike(at, make_user):
    make_user(RoleName.MANAGER)
    make_user(RoleName.MANAGER, email="blocked@example.com", is_active=False)
    answers = []
    for n, email in enumerate((ME, "nobody@example.com", "blocked@example.com")):
        browser = at(f"192.0.2.{n}")
        seen = [attempt(browser, email=email) for _ in range(7)]
        answers.append([(r.status_code, r.text, sorted(r.headers)) for r in seen])
        assert all("set-cookie" not in r.headers for r in seen)
    assert answers[0] == answers[1] == answers[2]
    assert [status for status, *_ in answers[0]] == [401] * 5 + [429] * 2


def test_after_the_wait_it_works_again_and_starts_anew(at, make_user, age):
    make_user(RoleName.MANAGER)
    browser = at()
    fail(browser, 5)
    age(seconds=50)
    assert wait_of(attempt(browser, PASSWORD)) <= 10
    age(seconds=11)
    assert attempt(browser, PASSWORD).status_code == 200
    browser.cookies.clear()
    fail(browser, 5)  # five again, not one


def test_the_wait_grows_but_never_beyond_five_minutes(at, make_user, age):
    make_user(RoleName.MANAGER)
    browser = at()
    fail(browser, 5)
    waits = []
    for _ in range(5):
        waits.append(wait_of(attempt(browser)))
        age(seconds=waits[-1])
        fail(browser, 1)
    assert waits == pytest.approx([60, 120, 240, 300, 300], abs=1)


def test_a_refused_attempt_does_not_make_the_wait_longer(at, session, make_user):
    browser = at()
    fail(browser, 5)
    before = len(session.scalars(select(AuditEvent)).all())
    for _ in range(3):
        assert wait_of(attempt(browser)) <= 60
    assert len(session.scalars(select(AuditEvent)).all()) == before


@pytest.mark.parametrize("path", [SESSION, LOGIN])
def test_strangers_elsewhere_cannot_lock_anybody_out(at, make_user, path):
    """However many addresses they have, also not from a new device or a program."""
    make_user(RoleName.MANAGER)
    for n in range(12):
        fail(at(f"198.51.100.{n}"), 5)
        wait_of(attempt(at(f"198.51.100.{n}")))
    assert attempt(at("192.0.2.1"), PASSWORD, path=path).status_code == 200


def test_a_stranger_at_the_same_address_cannot_lock_out_a_known_browser(at, make_user, limits):
    make_user(RoleName.MANAGER)
    limits(shared=6)
    owner = at()
    assert attempt(owner, PASSWORD).status_code == 200
    fail(at(), 5)
    wait_of(attempt(at(), PASSWORD))
    fail(at(), 1, email="other@example.com")  # now the whole address waits
    wait_of(attempt(at(), PASSWORD, email="third@example.com"))
    assert attempt(owner, PASSWORD).status_code == 200


def test_a_known_browser_has_a_limit_too(at, make_user):
    make_user(RoleName.MANAGER)
    owner = at()
    attempt(owner, PASSWORD)
    fail(owner, 5)
    wait_of(attempt(owner, PASSWORD))


def test_the_cookie_of_a_known_browser_counts_only_for_its_email(at, make_user):
    make_user(RoleName.MANAGER)
    make_user(RoleName.MANAGER, email="other@example.com")
    mine = at()
    assert attempt(mine, PASSWORD).status_code == 200
    fail(at(), 5, email="other@example.com")
    wait_of(attempt(mine, PASSWORD, email="other@example.com"))


@pytest.mark.parametrize("value", ["", "x", "9999999999.abc.", "9999999999.abc.0f", "é.b.c"])
def test_a_made_up_cookie_helps_nobody(at, make_user, value):
    make_user(RoleName.MANAGER)
    browser = at()
    cookie = {"Cookie": f"serviqra_browser={value}".encode()} | ORIGIN
    body = {"email": ME, "password": "wrong"}
    seen = [browser.post(SESSION, json=body, headers=cookie).status_code for _ in range(6)]
    assert seen == [401] * 5 + [429]


def test_one_address_with_many_emails_is_slowed_down_only_shortly(at, make_user, limits, age):
    make_user(RoleName.MANAGER)
    limits(shared=10)
    browser = at()
    for n in range(10):
        fail(browser, 1, email=f"guess{n}@example.com")
    assert wait_of(attempt(browser, PASSWORD)) <= 60
    assert attempt(at("192.0.2.2"), PASSWORD).status_code == 200  # others are not affected
    age(seconds=60)
    assert attempt(browser, PASSWORD).status_code == 200


def test_successes_never_fill_the_shared_counts(at, make_user, limits):
    make_user(RoleName.MANAGER)
    limits(shared=3)
    for _ in range(6):
        assert attempt(at(), PASSWORD).status_code == 200


def test_the_records_do_not_tell_who_tried(at, make_user, session):
    make_user(RoleName.MANAGER)
    attempt(at(), PASSWORD)
    fail(at(), 1, email="nobody@example.com")
    rows = session.scalars(select(AuditEvent).where(AuditEvent.entity_type == sign_ins.ENTITY))
    rows = rows.all()
    assert len(rows) == 2 * 2 + 2
    assert {(row.actor_user_id, str(row.details)) for row in rows} == {(None, "{}")}


def test_one_network_of_ipv6_is_one_address():
    assert (
        _network("2001:db8:1:2::1") == _network("2001:db8:1:2:ffff::9") != _network("2001:db8::1")
    )
    assert _network("::ffff:192.0.2.1") == _network("192.0.2.1") == "192.0.2.1"
    assert _network("") == ""


def test_attempts_at_the_same_moment_in_two_processes(settings, live, engine):
    """Two whole applications that share nothing but the database."""
    many, barrier = 16, Barrier(16)
    apps = [create_app(settings) for _ in range(2)]

    def guess(n):
        browser = TestClient(apps[n % 2], base_url="https://testserver")
        barrier.wait()
        return attempt(browser, email="manager@example.com").status_code

    try:
        with ThreadPoolExecutor(many) as pool:
            seen = list(pool.map(guess, range(many)))
        assert sorted(seen) == [401] * 5 + [429] * 11
    finally:
        for app in apps:
            app.state.engine.dispose()
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE audit_events"))


def test_another_spelling_of_the_email_gives_no_more_attempts(at, make_user):
    make_user(RoleName.MANAGER)
    browser = at()
    for email in (ME, "User@Example.com", " user@example.com ", "USER@EXAMPLE.COM", ME):
        fail(browser, 1, email=email)
    wait_of(attempt(browser, PASSWORD, email="uSer@example.com"))
