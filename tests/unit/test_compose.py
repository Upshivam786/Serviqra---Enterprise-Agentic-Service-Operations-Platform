"""What the Compose files pass to the containers.

Docker Desktop can hang while it creates a container with an empty setting.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "docker-compose.yml").read_text()
REQUIRED = {
    "JWT_SECRET_KEY",
    "POSTGRES_DB",
    "POSTGRES_PASSWORD",
    "POSTGRES_USER",
    "QDRANT_API_KEY",
}


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.test.yml"])
def test_no_setting_is_ever_passed_empty(name):
    text = (ROOT / name).read_text()
    settings = re.sub(r"^\s*#.*$", "", text, flags=re.MULTILINE)
    assert re.findall(r"\$\{\w+(?::?-)?\}|\$\w+", settings.replace("$$", "")) == []
    assert not re.search(r"^\s+\w+: *(\"\"|'')\s*$", settings, re.MULTILINE)


def test_required_settings_fail_by_name_and_have_no_default():
    used = set(re.findall(r"\$\{(\w+):\?set it in \.env\}", COMPOSE))
    assert used == REQUIRED
    for name in REQUIRED:
        others = re.findall(rf"\$\{{{name}(?!:\?set it in \.env\}})", COMPOSE)
        assert others == [], name


def test_the_example_has_no_blank_line_and_names_every_optional_setting():
    example = (ROOT / ".env.example").read_text()
    assert re.findall(r"^\w+=\s*$", example, re.MULTILINE) == []
    optional = set(re.findall(r"^  ([A-Z_]+):$", COMPOSE, re.MULTILINE))
    assert "CHAT_PROVIDER" in optional and "LLM_API_KEY" in optional
    for name in optional | REQUIRED:
        assert re.search(rf"^(# )?{name}=", example, re.MULTILINE), name
