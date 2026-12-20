import pytest
from pydantic import ValidationError

from app.core.config import Settings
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
