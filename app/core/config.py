"""Centralized application configuration.

Every setting comes from environment variables (or a local `.env`) and is
validated at startup. Validation errors never include the offending value.
"""

import hashlib
import hmac
import re
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL

_PLACEHOLDER_MARKER = "replace-me"
OPENROUTER_URL = "https://openrouter.ai/api/v1"


def _reject_placeholder(value: SecretStr) -> SecretStr:
    if _PLACEHOLDER_MARKER in value.get_secret_value().lower():
        raise ValueError("still set to the .env.example placeholder")
    return value


# Up to the largest amount the database can hold.
Amount = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
# Fractions are allowed, so that a test stack need not wait an hour.
Hours = Annotated[float, Field(ge=0.001, le=24 * 365)]
Seconds = Annotated[int, Field(ge=1, le=7 * 24 * 3600)]
Dollars = Annotated[Decimal, Field(gt=0, le=1000, max_digits=12, decimal_places=8)]


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class EmbeddingProvider(StrEnum):
    OFF = "off"
    FAKE = "fake"  # made from the words alone, without any network
    OPENROUTER = "openrouter"  # a real model, for sample data only (D50)


class ChatProvider(StrEnum):
    OFF = "off"
    FAKE = "fake"  # fixed answers made by code, without any network
    OPENROUTER = "openrouter"  # a real model, for sample customers only (D50, D62)


class AgentActions(StrEnum):
    OFF = "off"
    ON = "on"  # the AI may ask a manager for a refund (D98)


# What docker-compose.yml passes for a setting that is not in .env.
UNSET = "unset"


class DatabaseSettings(BaseSettings):
    """Database-only settings, so migrations do not need the JWT secret."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5434, ge=1, le=65535)
    postgres_db: str = Field(min_length=1)
    postgres_user: str = Field(min_length=1)
    postgres_password: SecretStr = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _leave_out_unset(cls, values: dict[str, Any]) -> dict[str, Any]:
        """The default counts, and a required setting is missing."""
        return {name: value for name, value in values.items() if value != UNSET}

    _check_password = field_validator("postgres_password")(_reject_placeholder)

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )


class Settings(DatabaseSettings):
    app_name: str = "Serviqra"
    environment: Environment = Environment.DEVELOPMENT
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    # HS256 needs a key of at least 256 bits (32 bytes).
    jwt_secret_key: SecretStr = Field(min_length=32)
    jwt_issuer: str = "serviqra"
    jwt_audience: str = "serviqra-api"
    access_token_expire_minutes: int = Field(default=30, ge=1, le=1440)
    # The session of a browser (D88): it ends after this long without a request, and
    # after the hours in any case.
    session_idle_minutes: int = Field(default=30, ge=1, le=1440)
    session_max_hours: int = Field(default=10, ge=1, le=168)
    # The address people type to open the web app. A browser may only change something
    # from there, or from the usual addresses on this computer (see `web_origins`).
    web_origin: str = Field(
        default="http://localhost:8000", pattern=r"^https?://[a-z0-9.-]+(:[0-9]{1,5})?$"
    )
    # The folder of the built web app. The image has one. Without it, only the API answers.
    web_dir: Path | None = None

    # Refunds, in INR (D20): the most each role may propose, and a manager approve.
    refund_agent_limit: Amount = Decimal(10_000)
    refund_manager_limit: Amount = Decimal(50_000)
    # Approval requests (D21): pending ones become overdue, then expire, and
    # approved ones must start in time.
    approval_overdue_hours: Hours = 24
    approval_expiry_hours: Hours = 72
    approval_start_hours: Hours = 24
    # Running an approved refund (D31). An attempt belongs to one process for the
    # length of the claim, which must outlast a provider call. After an unknown
    # result it is tried again, after a longer delay each time.
    refund_claim_seconds: int = Field(default=300, ge=30, le=3600)
    refund_max_attempts: int = Field(default=5, ge=1, le=20)
    refund_retry_delays_seconds: Annotated[tuple[Seconds, ...], NoDecode] = (60, 300, 900, 3600)
    # How often an idle worker looks for work.
    worker_poll_seconds: int = Field(default=10, ge=1, le=60)

    # The most time one tool call may take.
    tool_timeout_seconds: int = Field(default=15, ge=1, le=120)

    # The most searches one person may start, over all processes and tools (D58).
    search_limit_per_minute: int = Field(default=10, ge=1, le=1000)
    search_limit_per_day: int = Field(default=200, ge=1, le=100_000)

    # Knowledge search (Phase 4). Real embeddings are never on by default (D41).
    embedding_provider: EmbeddingProvider = EmbeddingProvider.OFF
    # OpenRouter (D50). Nothing here switches it on: only EMBEDDING_PROVIDER does.
    llm_api_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    # The chat model for drafts (D59), never for embeddings.
    llm_model: str = Field(
        default="openai/gpt-6-luna", pattern=r"^[\w.-]+/[\w.:-]+$", max_length=64
    )
    # What it costs per million tokens, in US dollars. A more expensive provider of
    # the model is never chosen, so these two change together with the model.
    llm_input_price: Dollars = Decimal("0.10")
    llm_output_price: Dollars = Decimal("0.50")
    embedding_model: str = Field(
        default="google/gemini-embedding-001", pattern=r"^[\w.-]+/[\w.:-]+$", max_length=64
    )
    # These two belong to the model. A change of any of the three needs a rebuild.
    embedding_dimensions: int = Field(default=768, ge=1, le=10_000)
    embedding_min_score: float = Field(default=0.58, ge=-1, le=1)
    qdrant_url: str = ""
    qdrant_api_key: SecretStr = SecretStr("")
    # Drafts written by a model (Phase 5). A real one is never on by default.
    chat_provider: ChatProvider = ChatProvider.OFF
    # Whether the AI may ask a manager for a refund (Phase 6). Off by default.
    agent_actions: AgentActions = AgentActions.OFF
    # Limits for one call and for one draft (D64).
    draft_max_input_tokens: int = Field(default=8000, ge=100, le=100_000)
    draft_max_output_tokens: int = Field(default=2000, ge=100, le=20_000)
    draft_call_seconds: int = Field(default=20, ge=1, le=120)
    draft_max_calls: int = Field(default=10, ge=1, le=50)
    draft_max_seconds: int = Field(default=180, ge=1, le=3600)
    draft_max_cost: Dollars = Decimal("0.05")
    # Limits for one person, and for everyone together, in any hour and any 24 hours.
    draft_limit_per_hour: int = Field(default=10, ge=1, le=1000)
    draft_limit_per_day: int = Field(default=50, ge=1, le=10_000)
    draft_person_cost_per_day: Dollars = Decimal("0.25")
    draft_total_cost_per_day: Dollars = Decimal(1)
    # How long the AI may remember a closed case of a customer (D104), and when the worker
    # deletes the texts of closed drafts (D67) and saved tool calls (D105). An unfinished
    # run can take days and must find its call again.
    memory_keep_days: int = Field(default=365, ge=1, le=3650)
    draft_text_keep_days: int = Field(default=90, ge=1, le=3650)
    tool_call_keep_days: int = Field(default=90, ge=7, le=3650)
    # Limits for uploaded files (D47).
    knowledge_max_file_bytes: int = Field(default=5_000_000, ge=1, le=50_000_000)
    knowledge_max_pages: int = Field(default=200, ge=1, le=2000)
    knowledge_max_characters: int = Field(default=500_000, ge=1, le=5_000_000)
    knowledge_max_passages: int = Field(default=2000, ge=1, le=20_000)
    knowledge_read_seconds: int = Field(default=30, ge=1, le=300)
    knowledge_read_memory_mb: int = Field(default=512, ge=128, le=4096)

    @property
    def tool_call_key(self) -> bytes:
        """The key for the hashes in `tool_calls` (D36), derived so that no other use shares it."""
        secret = self.jwt_secret_key.get_secret_value().encode()
        return hmac.new(secret, b"serviqra:tool-call-inputs:v1", hashlib.sha256).digest()

    @property
    def checkpoint_key(self) -> bytes:
        """The key for the saved steps of unfinished drafts, derived in the same way."""
        secret = self.jwt_secret_key.get_secret_value().encode()
        return hmac.new(secret, b"serviqra:draft-checkpoints:v1", hashlib.sha256).digest()

    @property
    def sign_in_key(self) -> bytes:
        """The key for counting sign-ins without saving who tried, derived in the same way."""
        secret = self.jwt_secret_key.get_secret_value().encode()
        return hmac.new(secret, b"serviqra:sign-in:v1", hashlib.sha256).digest()

    _check_secrets = field_validator("jwt_secret_key", "qdrant_api_key")(_reject_placeholder)

    @field_validator("refund_retry_delays_seconds", mode="before")
    @classmethod
    def _split_delays(cls, value: object) -> object:
        return value.split(",") if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check_knowledge_search(self) -> Self:
        if self.embedding_provider is EmbeddingProvider.OFF:
            return self
        if not self.qdrant_url or not self.qdrant_api_key.get_secret_value():
            raise ValueError("EMBEDDING_PROVIDER needs QDRANT_URL and QDRANT_API_KEY")
        if self.embedding_provider is EmbeddingProvider.FAKE:
            if self.environment is Environment.PRODUCTION:
                raise ValueError("EMBEDDING_PROVIDER=fake is not allowed in production")
            return self
        self._check_openrouter("EMBEDDING_PROVIDER")
        return self

    @model_validator(mode="after")
    def _check_drafts(self) -> Self:
        if self.chat_provider is ChatProvider.OFF:
            return self
        if self.embedding_provider is EmbeddingProvider.OFF:
            raise ValueError("CHAT_PROVIDER needs EMBEDDING_PROVIDER, to find the sources")
        if self.chat_provider is ChatProvider.FAKE:
            if self.environment is Environment.PRODUCTION:
                raise ValueError("CHAT_PROVIDER=fake is not allowed in production")
            return self
        self._check_openrouter("CHAT_PROVIDER")
        return self

    @model_validator(mode="after")
    def _check_agent_actions(self) -> Self:
        if self.agent_actions is AgentActions.OFF:
            return self
        if self.environment is Environment.PRODUCTION:
            raise ValueError("AGENT_ACTIONS=on is not allowed in production")
        if self.chat_provider is not ChatProvider.FAKE:
            # A real model only once its quality has been measured (D109).
            raise ValueError("AGENT_ACTIONS=on works only with CHAT_PROVIDER=fake until measured")
        return self

    def _check_openrouter(self, name: str) -> None:
        if self.environment is Environment.PRODUCTION:
            # What people wrote would go to OpenRouter, which is not settled (D57).
            raise ValueError(f"{name}=openrouter is not allowed in production yet")
        key = self.llm_api_key.get_secret_value()
        if not self.llm_api_url or not key:
            raise ValueError(f"{name}=openrouter needs LLM_API_URL and LLM_API_KEY")
        # The key goes nowhere else, whatever is set.
        if self.llm_api_url.rstrip("/") != OPENROUTER_URL:
            raise ValueError(f"LLM_API_URL must be {OPENROUTER_URL}")
        if _PLACEHOLDER_MARKER in key.lower() or not re.fullmatch(r"[!-~]+", key):
            raise ValueError("LLM_API_KEY is a placeholder, or holds characters no key has")

    @model_validator(mode="after")
    def _check_approval_rules(self) -> Self:
        if self.refund_agent_limit > self.refund_manager_limit:
            raise ValueError("REFUND_AGENT_LIMIT must not be above REFUND_MANAGER_LIMIT")
        if self.approval_overdue_hours >= self.approval_expiry_hours:
            raise ValueError("APPROVAL_OVERDUE_HOURS must be below APPROVAL_EXPIRY_HOURS")
        delays = self.refund_retry_delays_seconds
        if any(later <= earlier for earlier, later in pairwise(delays)):
            raise ValueError("REFUND_RETRY_DELAYS_SECONDS must increase")
        if len(delays) < self.refund_max_attempts - 1:
            raise ValueError("REFUND_RETRY_DELAYS_SECONDS needs a delay before every retry")
        return self

    @model_validator(mode="after")
    def _check_web_origin(self) -> Self:
        # Browsers send the cookie of a session only over HTTPS, except to this machine.
        if self.environment is Environment.PRODUCTION and not self.web_origin.startswith("https:"):
            raise ValueError("WEB_ORIGIN must be set to an https address in production")
        return self

    @property
    def web_origins(self) -> frozenset[str]:
        """Where a browser may change something from.

        On a developer's computer the app comes from Docker or from `npm run dev`. That
        weakens nothing elsewhere: the cookie is `SameSite=Strict`, so a page on
        `localhost` can only ever use a session at `localhost`.
        """
        if self.environment is Environment.PRODUCTION:
            return frozenset({self.web_origin})
        return frozenset({self.web_origin, "http://localhost:8000", "http://localhost:5173"})


@lru_cache
def get_settings() -> Settings:
    return Settings()
