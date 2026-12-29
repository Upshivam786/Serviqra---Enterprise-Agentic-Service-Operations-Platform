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
    # Such as a line without a value in .env.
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
@pytest.mark.parametrize("value", ["0", "-1", "0.0009", "NaN", "8760.5", "8761", "soon"])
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


def test_deadlines_may_be_fractions_of_an_hour():  # D33
    settings = make_settings(approval_overdue_hours="0.001", approval_expiry_hours="1.5")
    assert (settings.approval_overdue_hours, settings.approval_expiry_hours) == (0.001, 1.5)


# --- Retries and the worker (D31) ---------------------------------------------------

RETRIES = {
    "refund_claim_seconds": ("30", 30),
    "refund_max_attempts": ("3", 3),
    "refund_retry_delays_seconds": ("1, 2,30", (1, 2, 30)),
    "worker_poll_seconds": ("1", 1),
}


def retry_values(settings):
    return [getattr(settings, name) for name in RETRIES]


def test_retry_settings_and_their_defaults(monkeypatch):
    defaults = [300, 5, (60, 300, 900, 3600), 10]
    assert retry_values(make_settings()) == defaults
    for name in RETRIES:
        monkeypatch.setenv(name.upper(), "")
    assert retry_values(make_settings()) == defaults
    for name, (text, _) in RETRIES.items():
        monkeypatch.setenv(name.upper(), text)
    assert retry_values(make_settings()) == [value for _, value in RETRIES.values()]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(("refund_claim_seconds", value) for value in ("0", "29", "3601", "long")),
        *(("refund_max_attempts", value) for value in ("0", "-1", "21", "2.5")),
        *(("worker_poll_seconds", value) for value in ("0", "61", "often")),
        *(
            ("refund_retry_delays_seconds", value)
            for value in ("0,1,2,3", "-1,1,2,3", "1,2,3,x", "1,,2,3", "1;2;3;4", "1,2,3,604801")
        ),
    ],
)
def test_invalid_retry_settings_are_refused(name, value):
    with pytest.raises(ValidationError) as error:
        make_settings(**{name: value})
    assert name in {e["loc"][0] for e in error.value.errors() if e["loc"]}


def test_retry_settings_must_fit_together():
    for delays in ("60,300,300,3600", "60,300,200,3600"):
        with pytest.raises(ValidationError, match="must increase"):
            make_settings(refund_retry_delays_seconds=delays)
    with pytest.raises(ValidationError, match="a delay before every retry"):
        make_settings(refund_max_attempts=6)
    make_settings(refund_max_attempts=6, refund_retry_delays_seconds="1,2,3,4,5")
    make_settings(refund_max_attempts=1, refund_retry_delays_seconds=())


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


# --- Drafts (D59, D64) ------------------------------------------------------------

KNOWLEDGE = {
    "embedding_provider": "fake",
    "qdrant_url": "http://qdrant.invalid:6333",
    "qdrant_api_key": "synthetic-key-31x",
}
OPENROUTER = {"llm_api_url": "https://openrouter.ai/api/v1", "llm_api_key": "synthetic-key"}


def test_drafts_are_off_by_default():
    settings = make_settings(**KNOWLEDGE, **OPENROUTER)
    assert settings.chat_provider == "off" and settings.llm_model == "openai/gpt-6-luna"


@pytest.mark.parametrize("provider", ["fake", "openrouter"])
def test_drafts_need_the_search_and_never_run_in_production(provider):
    with pytest.raises(ValidationError, match="CHAT_PROVIDER needs EMBEDDING_PROVIDER"):
        make_settings(chat_provider=provider, **OPENROUTER)
    assert make_settings(chat_provider=provider, **KNOWLEDGE, **OPENROUTER)
    with pytest.raises(ValidationError, match="not allowed in production"):
        make_settings(chat_provider=provider, environment="production", **KNOWLEDGE, **OPENROUTER)


@pytest.mark.parametrize(
    "change",
    [
        {"llm_api_key": ""},
        {"llm_api_url": ""},
        {"llm_api_url": "https://openrouter.ai.example/api/v1"},
        {"llm_api_url": "http://openrouter.ai/api/v1"},
        {"llm_api_key": "replace-me"},
        {"llm_model": "no-provider"},
    ],
)
def test_real_drafts_need_a_complete_setting(change):
    with pytest.raises(ValidationError):
        make_settings(chat_provider="openrouter", **KNOWLEDGE, **OPENROUTER | change)


@pytest.mark.parametrize(
    "name",
    [
        "draft_max_calls",
        "draft_max_cost",
        "draft_limit_per_hour",
        "draft_total_cost_per_day",
        "llm_input_price",
    ],
)
def test_no_limit_can_be_switched_off(name):
    for value in (0, -1):
        with pytest.raises(ValidationError):
            make_settings(**{name: value})


def test_agent_actions_are_off_and_never_real_or_in_production():
    assert make_settings().agent_actions == "off"
    fake = KNOWLEDGE | {"chat_provider": "fake"}
    assert make_settings(agent_actions="on", **fake).agent_actions == "on"
    with pytest.raises(ValidationError, match="only with CHAT_PROVIDER=fake"):
        make_settings(agent_actions="on")
    with pytest.raises(ValidationError, match="only with CHAT_PROVIDER=fake"):
        make_settings(agent_actions="on", chat_provider="openrouter", **KNOWLEDGE, **OPENROUTER)
    with pytest.raises(ValidationError, match="not allowed in production"):
        make_settings(agent_actions="on", environment="production", web_origin="https://x.example")
