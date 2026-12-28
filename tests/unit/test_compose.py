"""What the Compose files pass to the containers.

Docker Desktop hangs while it creates a container with an empty setting, and
also with a name that has no value.
"""

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import UNSET, Settings
from tests.conftest import make_settings

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "docker-compose.yml").read_text()
REQUIRED = {
    "JWT_SECRET_KEY",
    "POSTGRES_DB",
    "POSTGRES_PASSWORD",
    "POSTGRES_USER",
    "QDRANT_API_KEY",
}
OPTIONAL = set(re.findall(r"^  ([A-Z_]+): \$\{\1:-unset\}$", COMPOSE, re.MULTILINE))


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.test.yml"])
def test_every_setting_always_has_a_value(name):
    text = re.sub(r"^\s*#.*$", "", (ROOT / name).read_text(), flags=re.MULTILINE)
    for reference in re.findall(r"\$\{[^}]*\}", text):
        assert re.fullmatch(r"\$\{\w+:[-?][^}]+\}", reference), reference
    assert not re.search(r"^\s+[A-Z_]+: *(\"\"|''|null|~)?\s*$", text, re.MULTILINE)


def test_required_settings_fail_by_name_and_have_no_default():
    assert set(re.findall(r"\$\{(\w+):\?set it in \.env\}", COMPOSE)) == REQUIRED
    for name in REQUIRED:
        others = re.findall(rf"\$\{{{name}(?!:\?set it in \.env\}})", COMPOSE)
        assert others == [], name


def test_unset_means_the_default_of_the_app(monkeypatch):
    assert {"CHAT_PROVIDER", "LLM_API_KEY", "REFUND_RETRY_DELAYS_SECONDS"} <= OPTIONAL
    fields = {name.lower() for name in OPTIONAL}
    assert fields <= set(Settings.model_fields)
    for name in OPTIONAL:
        monkeypatch.delenv(name, raising=False)
    defaults = make_settings(jwt_secret_key="x" * 40)
    for name in OPTIONAL:
        monkeypatch.setenv(name, UNSET)
    assert make_settings(jwt_secret_key="x" * 40) == defaults
    assert defaults.llm_api_key.get_secret_value() == ""


@pytest.mark.parametrize("name", ["jwt_secret_key", "postgres_password"])
def test_a_required_setting_cannot_be_unset(name):
    with pytest.raises(ValidationError, match=name):
        make_settings(**{name: UNSET})


def test_the_example_names_every_setting():
    example = (ROOT / ".env.example").read_text()
    for name in OPTIONAL | REQUIRED:
        assert re.search(rf"^(# ?)?{name}=", example, re.MULTILINE), name
