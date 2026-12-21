"""case event content

Moves free text that belongs to a case event (escalation reasons, reopening
reasons, resolution summaries) into `case_event_content`, and makes case
history immutable.

- `case_event_content` rows belong to exactly one event of the same case, and
  the database checks that each kind sits on the right kind of event. They
  have no timestamp of their own: their time is the event's `occurred_at`.
- `cases.resolution_summary` is replaced by `resolution_content_id`, which can
  only point at a resolution summary of the same case. Reopening a case clears
  the pointer; earlier summaries stay in `case_event_content`.
- Triggers refuse UPDATE and DELETE on `case_event_content`, `case_notes` and
  `case_events`. `audit_events` is not changed here.

Upgrade refuses to run while any case is resolved or closed, or holds a
resolution summary: there is no event to attach that text to.

Downgrade loses history. Revision 0002 can hold only each case's current
resolution summary, so escalation and reopening reasons and every earlier
summary would be destroyed. Downgrade counts them and refuses unless run as
`alembic -x allow_history_loss=true downgrade 0002`.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-21 12:00:00.000000+00:00
"""

import logging
import sys

import sqlalchemy as sa
from alembic import context, op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

log = logging.getLogger(f"alembic.{__name__}")

CASE_STATUSES = (
    "open",
    "in_progress",
    "waiting_for_approval",
    "waiting_for_customer",
    "escalated",
    "resolved",
    "closed",
)
EVENT_TYPES = (
    "created",
    "status_changed",
    "closure_confirmed",
    "reopened",
    "team_assigned",
    "assigned",
    "claimed",
    "unassigned",
    "priority_changed",
    "category_changed",
    "customer_note_added",
    "internal_note_added",
)
CONTENT_KINDS = ("escalation_reason", "reopen_reason", "resolution_summary")
VISIBILITIES = ("customer", "internal")
IMMUTABLE_TABLES = ("case_event_content", "case_notes", "case_events")
HISTORY_LOSS_FLAG = "allow_history_loss"


def _checked_enum(name: str, values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def upgrade() -> None:
    connection = op.get_bind()
    unplaced = connection.scalar(
        sa.text(
            "SELECT count(*) FROM cases "
            "WHERE status IN ('resolved', 'closed') OR resolution_summary IS NOT NULL"
        )
    )
    if unplaced:
        raise RuntimeError(
            f"Refusing to upgrade to 0003: {unplaced} case(s) are resolved or closed or hold "
            "a resolution summary, and there is no case event to attach that summary to. "
            "Nothing was changed."
        )

    # Target of the content foreign key below.
    op.create_unique_constraint(
        op.f("uq_case_events_id_case_id_event_type_to_status"),
        "case_events",
        ["id", "case_id", "event_type", "to_status"],
    )

    op.create_table(
        "case_event_content",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", _checked_enum("event_type", EVENT_TYPES), nullable=False),
        sa.Column("to_status", _checked_enum("to_status", CASE_STATUSES), nullable=False),
        sa.Column("kind", _checked_enum("kind", CONTENT_KINDS), nullable=False),
        sa.Column("visibility", _checked_enum("visibility", VISIBILITIES), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "(kind = 'resolution_summary') = (visibility = 'customer')",
            name=op.f("ck_case_event_content_kind_matches_visibility"),
        ),
        sa.CheckConstraint(
            "(kind = 'escalation_reason' AND event_type = 'status_changed' "
            "AND to_status = 'escalated') OR "
            "(kind = 'reopen_reason' AND event_type = 'reopened' "
            "AND to_status = 'in_progress') OR "
            "(kind = 'resolution_summary' AND event_type = 'status_changed' "
            "AND to_status = 'resolved')",
            name=op.f("ck_case_event_content_kind_matches_event"),
        ),
        sa.CheckConstraint(
            "body ~ '[^[:space:]]' AND char_length(body) <= "
            "CASE WHEN kind = 'resolution_summary' THEN 5000 ELSE 1000 END",
            name=op.f("ck_case_event_content_body_length"),
        ),
        sa.ForeignKeyConstraint(
            ["event_id", "case_id", "event_type", "to_status"],
            [
                "case_events.id",
                "case_events.case_id",
                "case_events.event_type",
                "case_events.to_status",
            ],
            name="fk_case_event_content_event",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_event_content")),
        sa.UniqueConstraint("event_id", "kind", name=op.f("uq_case_event_content_event_id_kind")),
        sa.UniqueConstraint(
            "id", "case_id", "kind", name=op.f("uq_case_event_content_id_case_id_kind")
        ),
    )
    op.create_index(
        op.f("ix_case_event_content_case_id_kind"),
        "case_event_content",
        ["case_id", "kind"],
        unique=False,
    )

    op.drop_constraint(op.f("ck_cases_resolution_summary_required"), "cases", type_="check")
    op.drop_constraint(op.f("ck_cases_resolution_summary_length"), "cases", type_="check")
    op.drop_column("cases", "resolution_summary")
    op.add_column("cases", sa.Column("resolution_content_id", sa.Uuid(), nullable=True))
    op.add_column(
        "cases", sa.Column("resolution_content_kind", sa.String(length=32), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_cases_resolution_content_kind"),
        "cases",
        "(resolution_content_id IS NULL AND resolution_content_kind IS NULL) OR "
        # IS NOT NULL first: a NULL kind would pass the CHECK and disable the key.
        "(resolution_content_id IS NOT NULL AND resolution_content_kind IS NOT NULL "
        "AND resolution_content_kind = 'resolution_summary')",
    )
    op.create_check_constraint(
        op.f("ck_cases_resolution_content_matches_status"),
        "cases",
        "(status IN ('resolved', 'closed')) = (resolution_content_id IS NOT NULL)",
    )
    op.create_foreign_key(
        "fk_cases_resolution_content",
        "cases",
        "case_event_content",
        ["resolution_content_id", "id", "resolution_content_kind"],
        ["id", "case_id", "kind"],
        ondelete="RESTRICT",
        deferrable=True,
        initially="DEFERRED",
    )

    op.execute(
        """
        CREATE FUNCTION forbid_case_history_change() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% on % is not allowed: case history is immutable',
                TG_OP, TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END
        $$
        """
    )
    for table in IMMUTABLE_TABLES:
        op.execute(
            f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION forbid_case_history_change()"
        )


def _history_loss_allowed() -> bool:
    return context.get_x_argument(as_dictionary=True).get(HISTORY_LOSS_FLAG) == "true"


def downgrade() -> None:
    connection = op.get_bind()
    reasons, earlier_summaries = connection.execute(
        sa.text(
            "SELECT count(*) FILTER (WHERE kind <> 'resolution_summary'), "
            "count(*) FILTER (WHERE kind = 'resolution_summary' AND NOT EXISTS ("
            "  SELECT 1 FROM cases c WHERE c.resolution_content_id = content.id)) "
            "FROM case_event_content content"
        )
    ).one()
    if reasons or earlier_summaries:
        counts = (
            f"{reasons} escalation/reopening reason(s) and "
            f"{earlier_summaries} earlier resolution summary(ies)"
        )
        if not _history_loss_allowed():
            raise RuntimeError(
                f"Refusing to downgrade 0003: {counts} cannot be represented in revision 0002 "
                "and would be destroyed. Nothing was changed. To accept the loss, run "
                f"`alembic -x {HISTORY_LOSS_FLAG}=true downgrade 0002`."
            )
        message = f"Downgrading 0003 permanently destroys {counts}."
        log.warning(message)
        # env.py configures no logging, so tell the operator directly as well.
        print(f"WARNING: {message}", file=sys.stderr)  # noqa: T201

    for table in IMMUTABLE_TABLES:
        op.execute(f"DROP TRIGGER {table}_immutable ON {table}")
    op.execute("DROP FUNCTION forbid_case_history_change()")

    # Each case keeps its current resolution summary.
    op.add_column("cases", sa.Column("resolution_summary", sa.Text(), nullable=True))
    op.execute(
        "UPDATE cases SET resolution_summary = content.body FROM case_event_content content "
        "WHERE content.id = cases.resolution_content_id"
    )
    op.drop_constraint("fk_cases_resolution_content", "cases", type_="foreignkey")
    op.drop_constraint(op.f("ck_cases_resolution_content_matches_status"), "cases", type_="check")
    op.drop_constraint(op.f("ck_cases_resolution_content_kind"), "cases", type_="check")
    op.drop_column("cases", "resolution_content_kind")
    op.drop_column("cases", "resolution_content_id")
    op.create_check_constraint(
        op.f("ck_cases_resolution_summary_length"),
        "cases",
        "char_length(resolution_summary) <= 5000",
    )
    op.create_check_constraint(
        op.f("ck_cases_resolution_summary_required"),
        "cases",
        "status NOT IN ('resolved', 'closed') OR "
        "(resolution_summary IS NOT NULL AND resolution_summary ~ '[^[:space:]]')",
    )

    op.drop_index(op.f("ix_case_event_content_case_id_kind"), table_name="case_event_content")
    op.drop_table("case_event_content")
    op.drop_constraint(
        op.f("uq_case_events_id_case_id_event_type_to_status"), "case_events", type_="unique"
    )
