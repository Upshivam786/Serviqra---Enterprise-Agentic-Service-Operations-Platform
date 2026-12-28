"""JWT tokens: for the Authorization header, and for the cookie of a browser.

Tokens identify the user only. Roles are read from the database on every
request, so role changes and deactivation take effect immediately.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import jwt

from app.core.config import Settings

_ALGORITHM = "HS256"
_TOKEN_TYPE = "access"  # noqa: S105 - a claim value, not a secret
_SESSION_TYPE = "session"


class InvalidTokenError(Exception):
    """The token is malformed, expired, forged or meant for something else."""


def create_access_token(user_id: UUID, settings: Settings) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": str(user_id),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_expire_minutes),
        "jti": str(uuid4()),
        "type": _TOKEN_TYPE,
    }
    return jwt.encode(claims, settings.jwt_secret_key.get_secret_value(), algorithm=_ALGORITHM)


def decode_access_token(token: str, settings: Settings) -> UUID:
    """Return the user ID from a valid token, or raise InvalidTokenError."""
    try:
        return UUID(_claims(token, settings, _TOKEN_TYPE)["sub"])
    except ValueError as exc:
        raise InvalidTokenError from exc


# --- The session of a browser -------------------------------------------------------


@dataclass(frozen=True)
class BrowserSession:
    user_id: UUID
    started: datetime  # when the password was checked
    issued: datetime  # when this cookie was made


def create_session_token(
    user_id: UUID, settings: Settings, *, started: datetime | None = None
) -> tuple[str, int]:
    """The token for the cookie and its seconds. A renewed one keeps when it `started`."""
    now = datetime.now(UTC)
    started = started or now
    expires = min(now + _idle(settings), started + _longest(settings))
    claims = {
        "sub": str(user_id),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
        "exp": expires,
        "auth_time": int(started.timestamp()),
        "jti": str(uuid4()),
        "type": _SESSION_TYPE,
    }
    token = jwt.encode(claims, settings.jwt_secret_key.get_secret_value(), algorithm=_ALGORITHM)
    return token, max(0, int((expires - now).total_seconds()))


def decode_session_token(token: str, settings: Settings) -> BrowserSession:
    """Return the session of a valid cookie, or raise InvalidTokenError."""
    claims = _claims(token, settings, _SESSION_TYPE, "auth_time")
    try:
        session = BrowserSession(
            UUID(claims["sub"]),
            started=datetime.fromtimestamp(claims["auth_time"], UTC),
            issued=datetime.fromtimestamp(claims["iat"], UTC),
        )
    except (ValueError, TypeError, OverflowError, OSError) as exc:
        raise InvalidTokenError from exc
    # Checked again, so that shorter limits count at once for sessions that exist.
    now = datetime.now(UTC)
    if now >= min(session.issued + _idle(settings), session.started + _longest(settings)):
        raise InvalidTokenError
    return session


def _idle(settings: Settings) -> timedelta:
    return timedelta(minutes=settings.session_idle_minutes)


def _longest(settings: Settings) -> timedelta:
    return timedelta(hours=settings.session_max_hours)


def _claims(token: str, settings: Settings, type_: str, *more: str) -> dict[str, Any]:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret_key.get_secret_value(),
            algorithms=[_ALGORITHM],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            options={"require": ["sub", "iss", "aud", "iat", "exp", "type", *more]},
        )
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidTokenError from exc
    # A cookie never works as a header, nor the other way round.
    if claims["type"] != type_:
        raise InvalidTokenError
    return claims
