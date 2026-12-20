"""Shared fixtures. Test settings never read `.env` or development variables."""

import os
import secrets

import pytest

from app.core.config import Environment, Settings

TEST_DATABASE = "serviqra_test"


def make_settings(**overrides) -> Settings:
    values = {
        "environment": Environment.TEST,
        "postgres_host": "127.0.0.1",
        "postgres_port": int(os.environ.get("TEST_POSTGRES_PORT", "5435")),
        "postgres_db": TEST_DATABASE,
        "postgres_user": os.environ.get("TEST_POSTGRES_USER", TEST_DATABASE),
        "postgres_password": os.environ.get("TEST_POSTGRES_PASSWORD", "unused-trust-auth"),
        "jwt_secret_key": secrets.token_urlsafe(48),
        "jwt_issuer": "serviqra",
        "jwt_audience": "serviqra-api",
        "access_token_expire_minutes": 5,
        "log_level": "INFO",
    }
    return Settings(_env_file=None, **(values | overrides))


@pytest.fixture(scope="session")
def settings() -> Settings:
    return make_settings()
