from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest

from app.security.tokens import InvalidTokenError, create_access_token, decode_access_token
from tests.conftest import make_settings


def encode(settings, *, key=None, algorithm="HS256", drop=None, **overrides):
    now = datetime.now(UTC)
    claims = {
        "sub": str(uuid4()),
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "type": "access",
    } | overrides
    claims.pop(drop, None)
    if key is None:
        key = settings.jwt_secret_key.get_secret_value()
    return jwt.encode(claims, key, algorithm=algorithm)


def test_round_trip(settings):
    user_id = uuid4()
    assert decode_access_token(create_access_token(user_id, settings), settings) == user_id


def test_helper_builds_valid_tokens(settings):
    # Guards the rejection tests below against passing for the wrong reason.
    decode_access_token(encode(settings), settings)


def test_token_carries_expiry_and_no_roles(settings):
    claims = jwt.decode(create_access_token(uuid4(), settings), options={"verify_signature": False})
    assert claims["exp"] - claims["iat"] == settings.access_token_expire_minutes * 60
    assert set(claims) == {"sub", "iss", "aud", "iat", "exp", "jti", "type"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": datetime.now(UTC) - timedelta(seconds=1)},
        {"iss": "someone-else"},
        {"aud": "another-api"},
        {"type": "refresh"},
        {"sub": "not-a-uuid"},
    ],
    ids=lambda o: next(iter(o)),
)
def test_bad_claims_are_rejected(settings, overrides):
    with pytest.raises(InvalidTokenError):
        decode_access_token(encode(settings, **overrides), settings)


@pytest.mark.parametrize("claim", ["sub", "iss", "aud", "iat", "exp", "type"])
def test_missing_claims_are_rejected(settings, claim):
    with pytest.raises(InvalidTokenError):
        decode_access_token(encode(settings, drop=claim), settings)


def test_forged_unsigned_and_garbage_tokens_are_rejected(settings):
    other_key = make_settings().jwt_secret_key.get_secret_value()
    for token in (
        encode(settings, key=other_key),
        encode(settings, key="", algorithm="none"),
        "not.a.token",
        "",
    ):
        with pytest.raises(InvalidTokenError):
            decode_access_token(token, settings)
