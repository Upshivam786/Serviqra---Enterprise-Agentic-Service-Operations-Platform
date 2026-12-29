"""The session of a browser: a cookie that no script can read (D83, D88).

The browser sends it by itself, also when another site makes it ask. So whatever
changes something must also come from the address of the web app.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import Request, Response

from app.core.config import Settings
from app.security.tokens import BrowserSession, create_session_token
from app.services.errors import ForeignOriginError

SESSION_COOKIE = "serviqra_session"
KNOWN_COOKIE = "serviqra_browser"
_SESSION_PATH, _KNOWN_PATH = "/api", "/api/v1/auth"
_HARMLESS = frozenset({"GET", "HEAD", "OPTIONS"})
# A page asks many things at once. One new cookie a minute is enough.
_RENEW_AFTER = timedelta(minutes=1)
_KNOWN_FOR = timedelta(days=90)


def check_origin(request: Request, settings: Settings) -> None:
    """Refuse a change that another site asks for. Browsers always name the origin of one."""
    if request.method in _HARMLESS:
        return
    origins = request.headers.getlist("origin")
    if len(origins) != 1 or origins[0] not in settings.web_origins:
        raise ForeignOriginError


def _cookie(path: str) -> dict[str, Any]:
    return {"path": path, "httponly": True, "secure": True, "samesite": "strict"}


def start(response: Response, user_id: UUID, settings: Settings) -> None:
    _set(response, *create_session_token(user_id, settings))


def renew(response: Response, session: BrowserSession, settings: Settings) -> None:
    """While somebody works, the session goes on, but never beyond its longest time."""
    if datetime.now(UTC) - session.issued >= _RENEW_AFTER:
        _set(response, *create_session_token(session.user_id, settings, started=session.started))


def end(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, **_cookie(_SESSION_PATH))


def _set(response: Response, token: str, seconds: int) -> None:
    response.set_cookie(SESSION_COOKIE, token, max_age=seconds, **_cookie(_SESSION_PATH))


# --- Browsers that signed in before ------------------------------------------------
#
# Their failed sign-ins are counted apart, so that nobody else can lock their owner
# out. The cookie opens nothing: it only says that this browser knew the password.


def remember(response: Response, request: Request, email: str, settings: Settings) -> None:
    if known(request, email, settings):
        return
    until = int((datetime.now(UTC) + _KNOWN_FOR).timestamp())
    value = f"{until}.{secrets.token_urlsafe(16)}"
    response.set_cookie(
        KNOWN_COOKIE,
        f"{value}.{_sign(value, email, settings)}",
        max_age=int(_KNOWN_FOR.total_seconds()),
        **_cookie(_KNOWN_PATH),
    )


def known(request: Request, email: str, settings: Settings) -> str | None:
    """What tells this browser apart, if this email signed in with it before."""
    value, _, signature = request.cookies.get(KNOWN_COOKIE, "").rpartition(".")
    if not hmac.compare_digest(signature.encode(), _sign(value, email, settings).encode()):
        return None
    # Signed by us, so it has this form.
    return value if int(value.partition(".")[0]) > datetime.now(UTC).timestamp() else None


def _sign(value: str, email: str, settings: Settings) -> str:
    text = f"browser|{value}|{email.lower()}".encode()
    return hmac.new(settings.sign_in_key, text, hashlib.sha256).hexdigest()
