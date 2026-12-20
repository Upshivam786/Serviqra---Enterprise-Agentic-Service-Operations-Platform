"""JWT access tokens.

Tokens identify the user only. Roles are read from the database on every
request, so role changes and deactivation take effect immediately.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt

from app.core.config import Settings

_ALGORITHM = "HS256"
_TOKEN_TYPE = "access"  # noqa: S105 - a claim value, not a secret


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
        claims = jwt.decode(
            token,
            settings.jwt_secret_key.get_secret_value(),
            algorithms=[_ALGORITHM],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            options={"require": ["sub", "iss", "aud", "iat", "exp", "type"]},
        )
        if claims["type"] != _TOKEN_TYPE:
            raise InvalidTokenError
        return UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidTokenError from exc
