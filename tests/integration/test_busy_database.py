"""When every database connection is in use, the API says so and can be retried (D39)."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app import db
from app.core.logging import JsonFormatter
from app.main import create_app
from app.security.tokens import create_access_token
from app.services.payment_provider import SimulatedPaymentProvider
from tests.integration import test_approvals as base
from tests.integration.test_refunds import state

working, pending = base.working, base.pending
BUSY = {"detail": "The service is busy. Try again shortly.", "code": "unavailable"}


class Pool:
    """Every connection the application's pool gives out, on request."""

    def __init__(self, engine):
        self.engine, self.held = engine, []

    def exhaust(self):
        with pytest.raises(PoolTimeoutError):
            while True:
                self.held.append(self.engine.connect())

    def release(self):
        while self.held:
            self.held.pop().close()


@pytest.fixture
def busy(settings, engine, monkeypatch):
    """The real application with its own pool; `engine` makes sure the schema exists."""
    monkeypatch.setattr(db, "POOL_TIMEOUT_SECONDS", 0.2)
    app = create_app(settings)
    pool = Pool(app.state.engine)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, pool
        pool.release()


def headers_of(user, settings):
    return {"Authorization": f"Bearer {create_access_token(user.id, settings)}"}


def assert_busy(response):
    assert (response.status_code, response.json()) == (503, BUSY)
    assert response.headers["Retry-After"] == "5"
    assert response.headers["X-Request-ID"]


def test_every_kind_of_request_can_be_retried(busy, live, settings, caplog):
    client, pool = busy
    headers = headers_of(live.customer, settings)
    case = {"subject": "Synthetic subject 5T1", "description": "Synthetic"}
    requests = [
        lambda: client.get("/api/v1/cases", headers=headers),
        lambda: client.post("/api/v1/cases", json=case, headers=headers),
        lambda: client.post(
            "/api/v1/auth/login", json={"email": "a@example.com", "password": "synthetic"}
        ),
    ]
    pool.exhaust()
    for request in requests:
        assert_busy(request())
    logs = "".join(JsonFormatter().format(record) for record in caplog.records)
    assert "no database connection was free" in logs
    for secret in ("Traceback", "QueuePool", "Synthetic", "a@example.com"):
        assert secret not in logs

    pool.release()
    assert [request().status_code for request in requests] == [200, 201, 401]
    # The first attempt at creating the case saved nothing.
    assert client.get("/api/v1/cases", headers=headers).json()["total"] == 2


def test_an_approval_that_was_saved_is_not_paid_twice_by_a_retry(busy, engine, pending, settings):
    """The connections run out after the approval, while the refund is being made."""
    client, pool = busy
    app = client.app

    class Provider(SimulatedPaymentProvider):
        def refund(self, key, amount, currency):
            reference = super().refund(key, amount, currency)
            pool.exhaust()
            return reference

    app.state.payment_provider = Provider(db.build_session_factory(engine))
    url = f"/api/v1/approvals/{pending.request.id}/approve"
    headers = headers_of(pending.manager, settings)
    assert_busy(client.post(url, json={}, headers=headers))
    pool.release()
    retried = client.post(url, json={}, headers=headers)
    assert (retried.status_code, retried.json()["code"]) == (409, "already_decided")
    now = state(engine, pending)
    assert (now.status, now.payments) == ("executing", 1)  # the worker finishes it


def test_every_route_documents_it(client):
    paths = client.get("/openapi.json").json()["paths"]
    operations = [
        operation
        for path, methods in paths.items()
        if path.startswith("/api/")
        for operation in methods.values()
    ]
    assert operations
    for operation in operations:
        assert "unavailable" in json.dumps(operation["responses"]["503"])
