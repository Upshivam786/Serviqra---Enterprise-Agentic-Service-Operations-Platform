"""Tool calls that changed something, so that a repeated call is not applied twice (D36)."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, UuidPk


class ToolCall(Base):
    """Saved in the same transaction as the change. A call that failed leaves no row."""

    __tablename__ = "tool_calls"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id"),
        CheckConstraint("input_hash ~ '^[0-9a-f]{64}$'", name="input_hash_format"),
        CheckConstraint("jsonb_typeof(result) = 'object'", name="result_is_object"),
    )

    id: Mapped[UuidPk]
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    # Chosen by the server for each call, never by a model.
    request_id: Mapped[UUID]
    # A keyed hash of the tool name and inputs. The inputs themselves are never stored.
    input_hash: Mapped[str] = mapped_column(String(64))
    # Identifiers, states and amounts only: never free text.
    result: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
