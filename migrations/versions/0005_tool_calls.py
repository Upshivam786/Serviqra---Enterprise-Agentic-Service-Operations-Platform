"""tool calls

Adds `tool_calls`: one row per user and request ID for each tool call that
changed something, saved in the same transaction as the change. A repeated call
finds the row and gets the first result instead of being applied again.

No existing table changes.

Downgrade loses data. Without the rows, a call that is repeated afterwards
would be applied a second time. Downgrade counts them and refuses unless run as
`alembic -x allow_history_loss=true downgrade 0004`.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-24 18:00:00.000000+00:00
"""

import logging
import sys

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

log = logging.getLogger(f"alembic.{__name__}")

HISTORY_LOSS_FLAG = "allow_history_loss"


def upgrade() -> None:
    op.create_table(
        "tool_calls",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "input_hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_tool_calls_input_hash_format")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(result) = 'object'", name=op.f("ck_tool_calls_result_is_object")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_tool_calls_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tool_calls")),
        sa.UniqueConstraint("user_id", "request_id", name=op.f("uq_tool_calls_user_id_request_id")),
    )


def _history_loss_allowed() -> bool:
    return context.get_x_argument(as_dictionary=True).get(HISTORY_LOSS_FLAG) == "true"


def downgrade() -> None:
    # So that no call is saved between counting and dropping.
    op.execute("LOCK TABLE tool_calls IN ACCESS EXCLUSIVE MODE")
    calls = op.get_bind().scalar(sa.text("SELECT count(*) FROM tool_calls"))
    if calls:
        lost = f"{calls} saved tool call(s), after which a repeated call would be applied a second time"
        if not _history_loss_allowed():
            raise RuntimeError(
                f"Refusing to downgrade 0005: this destroys {lost}. Nothing was changed. To "
                f"accept the loss, run `alembic -x {HISTORY_LOSS_FLAG}=true downgrade 0004`."
            )
        message = f"Downgrading 0005 permanently destroys {lost}."
        log.warning(message)
        # env.py configures no logging, so tell the operator directly as well.
        print(f"WARNING: {message}", file=sys.stderr)  # noqa: T201
    op.drop_table("tool_calls")
