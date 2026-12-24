"""Centralized application configuration.

Every setting comes from environment variables (or a local `.env`) and is
validated at startup. Validation errors never include the offending value.
"""

import hashlib
import hmac
from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from itertools import pairwise
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy import URL

_PLACEHOLDER_MARKER = "replace-me"


def _reject_placeholder(value: SecretStr) -> SecretStr:
    if _PLACEHOLDER_MARKER in value.get_secret_value().lower():
        raise ValueError("still set to the .env.example placeholder")
    return value


# Up to the largest amount the database can hold.
Amount = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
# Fractions are allowed, so that a test stack need not wait an hour.
Hours = Annotated[float, Field(ge=0.001, le=24 * 365)]
Seconds = Annotated[int, Field(ge=1, le=7 * 24 * 3600)]


class Environment(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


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

    @property
    def tool_call_key(self) -> bytes:
        """The key for the hashes in `tool_calls` (D36), derived so that no other use shares it."""
        secret = self.jwt_secret_key.get_secret_value().encode()
        return hmac.new(secret, b"serviqra:tool-call-inputs:v1", hashlib.sha256).digest()

    _check_jwt_secret = field_validator("jwt_secret_key")(_reject_placeholder)

    @field_validator("refund_retry_delays_seconds", mode="before")
    @classmethod
    def _split_delays(cls, value: object) -> object:
        return value.split(",") if isinstance(value, str) else value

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


@lru_cache
def get_settings() -> Settings:
    return Settings()
