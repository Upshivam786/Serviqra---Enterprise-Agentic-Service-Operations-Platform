import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import make_settings


def test_healthy_when_database_is_reachable(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
    assert response.headers["X-Request-ID"]


def test_unavailable_when_database_is_down_without_leaking_details(capsys):
    settings = make_settings(postgres_port=1)
    with TestClient(create_app(settings)) as client:
        response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unavailable"}
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert any(line["message"] == "database health check failed" for line in lines)


def test_api_schema_is_hidden_in_production():
    with TestClient(
        create_app(make_settings(environment="production", web_origin="https://desk.example.com"))
    ) as client:
        assert client.get("/openapi.json").status_code == 404
        assert client.get("/docs").status_code == 404


@pytest.mark.parametrize("path", ["/health", "/api/v1/auth/me", "/api/v1/nowhere"])
def test_no_answer_may_be_kept_or_taken_for_something_else(client, path):
    headers = client.get(path).headers
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
