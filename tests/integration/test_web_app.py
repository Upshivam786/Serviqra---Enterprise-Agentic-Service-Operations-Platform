"""The built web app at the address of the API (D96)."""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import web
from app.db import get_session
from app.main import create_app
from app.models import RoleName
from tests.conftest import make_settings
from tests.integration.conftest import PASSWORD

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
PAGE = "<!doctype html><title>Serviqra</title>"
SCRIPT = "/assets/index-abc123.js"


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    root = tmp_path_factory.mktemp("web")
    (root / "assets").mkdir()
    (root / "index.html").write_text(PAGE)
    (root / "favicon.svg").write_text("<svg/>")
    (root / SCRIPT[1:]).write_text("start()")
    (root.parent / "outside.js").write_text("secret")
    return root


def open_app(folder, **settings):
    # HTTPS, because the cookie of a session needs it.
    app = create_app(make_settings(web_dir=folder, **settings))
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


@pytest.fixture
def site(folder):
    with open_app(folder) as site:
        yield site


@pytest.mark.parametrize("path", ["/", "/sign-in", "/cases", "/cases?status=open", "/cases/x-1"])
def test_every_page_can_be_opened_and_reloaded(site, path):
    answer = site.get(path)
    assert (answer.status_code, answer.text) == (200, PAGE)
    assert answer.headers["Content-Type"] == "text/html; charset=utf-8"
    assert answer.headers["Cache-Control"] == "no-store"
    assert site.head(path).status_code == 200
    assert site.post(path).status_code == 405


def test_the_pages_are_those_of_the_app():
    routes = re.findall(r'<Route path="(/[^"]*)"', (FRONTEND / "src/App.tsx").read_text())
    assert {"/", *(re.sub(r":\w+", "{case_id}", path) for path in routes)} == set(web.PAGES)


@pytest.mark.parametrize("path", ["/", "/cases/1", "/nowhere", "/favicon.svg", SCRIPT])
def test_everything_has_the_security_headers(site, path):
    first, second = site.get(path).headers, site.get(path).headers
    assert first["Content-Security-Policy"] == (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    assert first["X-Content-Type-Options"] == "nosniff"
    assert first["X-Frame-Options"] == "DENY"
    assert first["Referrer-Policy"] == "no-referrer"
    assert first["Cross-Origin-Opener-Policy"] == "same-origin"
    assert first["Cross-Origin-Resource-Policy"] == "same-origin"
    assert "Strict-Transport-Security" not in first
    assert first["X-Request-ID"] != second["X-Request-ID"]


def test_with_https_it_stays_https(folder):
    settings = {"environment": "production", "web_origin": "https://desk.example.com"}
    with open_app(folder, **settings) as site:
        assert site.get("/").headers["Strict-Transport-Security"] == "max-age=31536000"
        assert site.get("/docs").status_code == 404


def test_only_files_with_a_hash_in_the_name_may_be_kept(site):
    script = site.get(SCRIPT)
    assert script.text == "start()"
    assert script.headers["Content-Type"].startswith("text/javascript")
    assert script.headers["Cache-Control"] == "public, max-age=31536000, immutable"
    icon = site.get("/favicon.svg")
    assert icon.headers["Content-Type"] == "image/svg+xml"
    assert icon.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        "/api",
        "/api/v1/nowhere",
        "/api/v1/../nowhere",
        "/assets/old-123.js",
        "/assets/%2e%2e/%2e%2e/outside.js",
        "/health/x",
    ],
)
def test_an_unknown_address_of_the_api_or_a_file_is_json(site, path):
    answer = site.get(path)
    assert (answer.status_code, answer.json()) == (404, {"detail": "Not Found"})
    assert answer.headers["Cache-Control"] == "no-store"


def test_an_unknown_page_says_so_in_the_app(site):
    for path in ("/nowhere", "/cases/1/2", "/.env", "/..%2foutside.js"):
        answer = site.get(path)
        assert (answer.status_code, answer.text) == (404, PAGE)
    assert site.post("/nowhere").json() == {"detail": "Not Found"}


def test_unusual_requests_are_refused_and_break_nothing(site):
    assert site.options("*").status_code in (404, 405)
    assert site.options("/nowhere").status_code == 404
    with pytest.raises(WebSocketDisconnect), site.websocket_connect("/nowhere"):
        pass


def test_the_api_answers_as_without_the_app(site, session, make_user):
    site.app.dependency_overrides[get_session] = lambda: session
    assert site.get("/health").json()["status"] == "ok"
    assert site.get("/api/v1/cases").status_code == 401
    assert site.get("/api/v1/auth/session").status_code == 405
    documented = site.get("/openapi.json").json()["paths"]
    assert [path for path in documented if not path.startswith("/api/v1/")] == ["/health"]
    make_user(RoleName.SUPPORT_AGENT)
    body = {"email": "user@example.com", "password": PASSWORD}
    for origin, status in (
        ("http://localhost:8000", 200),
        ("http://localhost:5173", 200),
        ("http://localhost:9000", 403),
        ("https://localhost:8000", 403),
        ("http://127.0.0.1:8000", 403),
        ("https://evil.example", 403),
    ):
        answer = site.post("/api/v1/auth/session", json=body, headers={"Origin": origin})
        assert answer.status_code == status, origin
        assert answer.headers["Cache-Control"] == "no-store"


def test_in_production_only_the_address_of_the_app_may_change_something():
    desk = "https://desk.example.com"
    assert make_settings(environment="production", web_origin=desk).web_origins == {desk}
    assert desk in make_settings(web_origin=desk).web_origins


def test_without_the_app_there_is_only_the_api(client):
    assert client.get("/").json() == {"detail": "Not Found"}


def test_a_broken_build_stops_the_start(tmp_path):
    with pytest.raises(FileNotFoundError):
        open_app(tmp_path)
    (tmp_path / "index.html").write_text(PAGE)
    (tmp_path / "index.js.map").write_text("{}")
    with pytest.raises(ValueError, match="unknown kind"):
        open_app(tmp_path)
