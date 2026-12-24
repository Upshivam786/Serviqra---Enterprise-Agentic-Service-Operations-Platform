"""Centralized application configuration.

Every setting comes from environment variables (or a local `.env`) and is
validated at startup. Validation errors never include the offending value.
"""

from decimal import Decimal
from enum import StrEnum
from functools import lru_cache
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

_PLACEHOLDER_MARKER = "replace-me"


def _reject_placeholder(value: SecretStr) -> SecretStr:
    if _PLACEHOLDER_MARKER in value.get_secret_value().lower():
        raise ValueError("still set to the .env.example placeholder")
    return value


# Up to the largest amount the database can hold.
Amount = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
Hours = Annotated[int, Field(ge=1, le=24 * 365)]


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

    _check_jwt_secret = field_validator("jwt_secret_key")(_reject_placeholder)

    @model_validator(mode="after")
    def _check_approval_rules(self) -> Self:
        if self.refund_agent_limit > self.refund_manager_limit:
            raise ValueError("REFUND_AGENT_LIMIT must not be above REFUND_MANAGER_LIMIT")
        if self.approval_overdue_hours >= self.approval_expiry_hours:
            raise ValueError("APPROVAL_OVERDUE_HOURS must be below APPROVAL_EXPIRY_HOURS")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
