from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.main import create_app
from tests.conftest import make_settings


def test_missing_required_settings_are_reported(monkeypatch):
    for name in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD", "JWT_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    missing = {e["loc"][0] for e in error.value.errors()}
    assert missing == {"postgres_db", "postgres_user", "postgres_password", "jwt_secret_key"}


@pytest.mark.parametrize("secret", ["too-short-secret", "replace-me" * 5])
def test_weak_or_placeholder_jwt_secret_is_rejected_without_leaking_it(secret):
    with pytest.raises(ValidationError) as error:
        make_settings(jwt_secret_key=secret)
    assert secret not in str(error.value)


def test_secrets_are_masked_in_repr():
    settings = make_settings(postgres_password="p@ss/word:1")
    assert "p@ss/word:1" not in repr(settings)
    assert settings.jwt_secret_key.get_secret_value() not in repr(settings)
    assert "p@ss/word:1" not in str(settings.database_url)
    assert settings.database_url.password == "p@ss/word:1"


# --- Refund limits and approval deadlines (D20, D21, D26) -------------------------

LIMITS = ("refund_agent_limit", "refund_manager_limit")
HOURS = ("approval_overdue_hours", "approval_expiry_hours", "approval_start_hours")


def approval_values(settings):
    return [getattr(settings, name) for name in LIMITS + HOURS]


def test_approved_defaults():
    assert approval_values(make_settings()) == [10_000, 50_000, 24, 72, 24]


def test_limits_and_deadlines_come_from_the_environment(monkeypatch):
    values = ["250.50", "999.99", "1", "2", "3"]
    for name, value in zip(LIMITS + HOURS, values, strict=True):
        monkeypatch.setenv(name.upper(), value)
    assert approval_values(make_settings()) == [Decimal("250.50"), Decimal("999.99"), 1, 2, 3]


def test_empty_values_mean_the_defaults(monkeypatch):
    # docker-compose.yml passes unset values on as empty ones.
    for name in LIMITS + HOURS:
        monkeypatch.setenv(name.upper(), "")
    assert approval_values(make_settings()) == [10_000, 50_000, 24, 72, 24]


@pytest.mark.parametrize("name", LIMITS)
@pytest.mark.parametrize("value", ["0", "-1", "1.005", "NaN", "Infinity", "10000000000", "ten"])
def test_invalid_limits_are_refused(name, value):
    with pytest.raises(ValidationError) as error:
        make_settings(**{name: value})
    assert name in {e["loc"][0] for e in error.value.errors() if e["loc"]}


@pytest.mark.parametrize("name", HOURS)
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "8761", "soon"])
def test_invalid_deadlines_are_refused(name, value):
    with pytest.raises(ValidationError) as error:
        make_settings(**{name: value})
    assert name in {e["loc"][0] for e in error.value.errors() if e["loc"]}


def test_limits_and_deadlines_must_fit_together():
    make_settings(refund_agent_limit=50_000)  # equal limits are allowed
    with pytest.raises(ValidationError, match="REFUND_AGENT_LIMIT must not be above"):
        make_settings(refund_agent_limit="50000.01")
    make_settings(approval_overdue_hours=71)
    with pytest.raises(ValidationError, match="APPROVAL_OVERDUE_HOURS must be below"):
        make_settings(approval_overdue_hours=72)


def test_the_application_does_not_start_with_invalid_values(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # away from any .env
    valid = make_settings()
    monkeypatch.setenv("POSTGRES_DB", valid.postgres_db)
    monkeypatch.setenv("POSTGRES_USER", valid.postgres_user)
    monkeypatch.setenv("POSTGRES_PASSWORD", valid.postgres_password.get_secret_value())
    monkeypatch.setenv("JWT_SECRET_KEY", valid.jwt_secret_key.get_secret_value())
    monkeypatch.setenv("REFUND_AGENT_LIMIT", "-5")
    get_settings.cache_clear()
    try:
        with pytest.raises(ValidationError) as error:
            create_app()
    finally:
        get_settings.cache_clear()
    assert "refund_agent_limit" in str(error.value)
