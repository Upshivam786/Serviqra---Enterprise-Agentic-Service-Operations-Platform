"""The built web app, served at the same address as the API (D96).

The image holds it in the folder `WEB_DIR`. Its few files are read once at the start, so
no request can ever choose a file on the disk.
"""

from collections.abc import Callable
from functools import partial
from mimetypes import guess_type
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

# The addresses in frontend/src/App.tsx. Reloading one of them must work.
PAGES = ("/", "/sign-in", "/cases", "/cases/{case_id}")
# Below these there are no pages: an unknown address is a mistake of a program.
_NOT_PAGES = ("api", "assets", "health", "docs", "redoc", "openapi.json")

SECURITY_HEADERS = {
    "Content-Security-Policy": "; ".join(
        [
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self'",
            "img-src 'self'",
            "connect-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    ),
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}
_HTTPS_ONLY = {"Strict-Transport-Security": "max-age=31536000"}
# Vite puts a hash of the content into the name, so a file with that name never changes.
# They hold no data. Everything else gets `no-store` in app.main.
_KEEP = {"Cache-Control": "public, max-age=31536000, immutable"}


def serve(app: Starlette, folder: Path, *, https: bool) -> None:
    headers = SECURITY_HEADERS | (_HTTPS_ONLY if https else {})
    page = (folder / "index.html").read_bytes()

    def show_page(status: int = 200) -> Response:
        return Response(page, status, headers, "text/html")

    # A new answer each time: app.main adds the ID of the request to it.
    def add(path: str, answer: Callable[[], Response]) -> None:
        async def endpoint(_: Request) -> Response:
            return answer()

        app.router.add_route(path, endpoint, methods=["GET"], include_in_schema=False)

    for path in PAGES:
        add(path, show_page)
    for file in sorted(folder.rglob("*")):
        name = file.relative_to(folder).as_posix()
        if not file.is_file() or name == "index.html":
            continue
        kind, _ = guess_type(name)
        if kind is None:
            raise ValueError(f"The web app holds a file of an unknown kind: {name}")
        extra = headers | (_KEEP if name.startswith("assets/") else {})
        add(f"/{name}", partial(Response, file.read_bytes(), 200, extra, kind))

    json_answer = app.router.default

    async def nothing_here(scope: Scope, receive: Receive, send: Send) -> None:
        """For people the page that says so, and for programs JSON as before."""
        if scope["type"] == "http" and scope["method"] in ("GET", "HEAD"):
            if scope["path"].split("/")[1] not in _NOT_PAGES:
                return await show_page(404)(scope, receive, send)
        await json_answer(scope, receive, send)

    app.router.default = nothing_here
