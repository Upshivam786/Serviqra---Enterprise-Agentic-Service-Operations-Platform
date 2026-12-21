"""case management

Adds support teams, cases, case notes and case history, and links approval
requests to cases. Purely additive: no Phase 1 column or row changes.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21 06:07:10.047472+00:00
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

CASE_STATUSES = (
    "open",
    "in_progress",
    "waiting_for_approval",
    "waiting_for_customer",
    "escalated",
    "resolved",
    "closed",
)
VISIBILITIES = ("customer", "internal")


def _checked_enum(name: str, values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def _timestamp(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def _uuid_pk() -> sa.Column:
    return sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False)


def _seq() -> sa.Column:
    """Insertion-order tie-breaker: now() is the same for a whole transaction."""
    return sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False)


def upgrade() -> None:
    # Must exist before cases: the composite foreign key below points at it.
    op.create_unique_constraint(op.f("uq_orders_id_customer_id"), "orders", ["id", "customer_id"])
    op.execute(
        sa.schema.CreateSequence(
            sa.Sequence("case_number_seq", minvalue=1, maxvalue=999_999, cycle=False)
        )
    )

    op.create_table(
        "support_teams",
        _uuid_pk(),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.CheckConstraint(
            "name ~ '^[^[:space:]]([^[:cntrl:]]*[^[:space:]])?$'",
            name=op.f("ck_support_teams_name_trimmed"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_support_teams")),
        sa.UniqueConstraint("name", name=op.f("uq_support_teams_name")),
    )
    op.create_table(
        "support_team_members",
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        _timestamp("added_at"),
        sa.Column("added_by_user_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["added_by_user_id"],
            ["users.id"],
            name=op.f("fk_support_team_members_added_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["support_teams.id"],
            name=op.f("fk_support_team_members_team_id_support_teams"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_support_team_members_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("team_id", "user_id", name=op.f("pk_support_team_members")),
    )
    op.create_index(
        op.f("ix_support_team_members_added_by_user_id"),
        "support_team_members",
        ["added_by_user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_support_team_members_user_id"), "support_team_members", ["user_id"], unique=False
    )

    op.create_table(
        "cases",
        _uuid_pk(),
        sa.Column(
            "case_number",
            sa.String(length=20),
            server_default=sa.text("'CASE-' || lpad(nextval('case_number_seq')::text, 6, '0')"),
            nullable=False,
        ),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=True),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=True),
        sa.Column("assigned_to_user_id", sa.Uuid(), nullable=True),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "category",
            _checked_enum(
                "category",
                (
                    "account_access",
                    "billing_payments",
                    "orders_delivery",
                    "refunds_returns",
                    "technical_support",
                    "general_inquiry",
                ),
            ),
            nullable=False,
        ),
        sa.Column("intent", sa.String(length=64), nullable=True),
        sa.Column(
            "priority",
            _checked_enum("priority", ("low", "medium", "high", "critical")),
            server_default="medium",
            nullable=False,
        ),
        sa.Column(
            "status",
            _checked_enum("status", CASE_STATUSES),
            server_default="open",
            nullable=False,
        ),
        sa.Column("resolution_summary", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        sa.CheckConstraint(
            "case_number ~ '^CASE-[0-9]{6}$'", name=op.f("ck_cases_case_number_format")
        ),
        sa.CheckConstraint("subject ~ '[^[:space:]]'", name=op.f("ck_cases_subject_not_blank")),
        sa.CheckConstraint(
            "description ~ '[^[:space:]]' AND char_length(description) <= 5000",
            name=op.f("ck_cases_description_length"),
        ),
        sa.CheckConstraint(
            "char_length(resolution_summary) <= 5000",
            name=op.f("ck_cases_resolution_summary_length"),
        ),
        sa.CheckConstraint(
            "assigned_to_user_id IS NULL OR team_id IS NOT NULL",
            name=op.f("ck_cases_assignee_requires_team"),
        ),
        sa.CheckConstraint(
            "(status IN ('resolved', 'closed')) = (resolved_at IS NOT NULL)",
            name=op.f("ck_cases_resolved_at_matches_status"),
        ),
        sa.CheckConstraint(
            "(status = 'closed') = (closed_at IS NOT NULL)",
            name=op.f("ck_cases_closed_at_matches_status"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('resolved', 'closed') OR "
            "(resolution_summary IS NOT NULL AND resolution_summary ~ '[^[:space:]]')",
            name=op.f("ck_cases_resolution_summary_required"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_cases_version_positive")),
        sa.ForeignKeyConstraint(
            ["assigned_to_user_id"],
            ["users.id"],
            name=op.f("fk_cases_assigned_to_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"],
            ["users.id"],
            name=op.f("fk_cases_created_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_cases_customer_id_customers"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["order_id", "customer_id"],
            ["orders.id", "orders.customer_id"],
            name=op.f("fk_cases_order_id_customer_id_orders"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["support_teams.id"],
            name=op.f("fk_cases_team_id_support_teams"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cases")),
        sa.UniqueConstraint("case_number", name=op.f("uq_cases_case_number")),
    )
    op.create_index(
        op.f("ix_cases_assigned_to_user_id_status"),
        "cases",
        ["assigned_to_user_id", "status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_cases_created_by_user_id"), "cases", ["created_by_user_id"], unique=False
    )
    op.create_index(
        op.f("ix_cases_customer_id_created_at"),
        "cases",
        ["customer_id", "created_at"],
        unique=False,
    )
    op.create_index(op.f("ix_cases_order_id"), "cases", ["order_id"], unique=False)
    op.create_index(op.f("ix_cases_status"), "cases", ["status"], unique=False)
    op.create_index(
        "ix_cases_unassigned_team_id",
        "cases",
        ["team_id"],
        unique=False,
        postgresql_where=sa.text("assigned_to_user_id IS NULL"),
    )

    op.create_table(
        "case_notes",
        _uuid_pk(),
        _seq(),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("author_user_id", sa.Uuid(), nullable=False),
        sa.Column("visibility", _checked_enum("visibility", VISIBILITIES), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        _timestamp("created_at"),
        sa.CheckConstraint(
            "body ~ '[^[:space:]]' AND char_length(body) <= 5000",
            name=op.f("ck_case_notes_body_length"),
        ),
        sa.ForeignKeyConstraint(
            ["author_user_id"],
            ["users.id"],
            name=op.f("fk_case_notes_author_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name=op.f("fk_case_notes_case_id_cases"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_notes")),
        sa.UniqueConstraint("seq", name=op.f("uq_case_notes_seq")),
    )
    op.create_index(
        op.f("ix_case_notes_author_user_id"), "case_notes", ["author_user_id"], unique=False
    )
    op.create_index(
        op.f("ix_case_notes_case_id_created_at_seq"),
        "case_notes",
        ["case_id", "created_at", "seq"],
        unique=False,
    )

    op.create_table(
        "case_events",
        _uuid_pk(),
        _seq(),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        _timestamp("occurred_at"),
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column(
            "event_type",
            _checked_enum(
                "event_type",
                (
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
                ),
            ),
            nullable=False,
        ),
        sa.Column("visibility", _checked_enum("visibility", VISIBILITIES), nullable=False),
        sa.Column("from_status", _checked_enum("from_status", CASE_STATUSES), nullable=True),
        sa.Column("to_status", _checked_enum("to_status", CASE_STATUSES), nullable=True),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name=op.f("fk_case_events_actor_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["cases.id"],
            name=op.f("fk_case_events_case_id_cases"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_events")),
        sa.UniqueConstraint("seq", name=op.f("uq_case_events_seq")),
    )
    op.create_index(
        op.f("ix_case_events_actor_user_id"), "case_events", ["actor_user_id"], unique=False
    )
    op.create_index(
        op.f("ix_case_events_case_id_occurred_at_seq"),
        "case_events",
        ["case_id", "occurred_at", "seq"],
        unique=False,
    )

    op.add_column("approval_requests", sa.Column("case_id", sa.Uuid(), nullable=True))
    op.create_index(
        op.f("ix_approval_requests_case_id"), "approval_requests", ["case_id"], unique=False
    )
    op.create_foreign_key(
        op.f("fk_approval_requests_case_id_cases"),
        "approval_requests",
        "cases",
        ["case_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    # Destroys all case data. Phase 1 tables and rows are left as they were.
    op.drop_constraint(
        op.f("fk_approval_requests_case_id_cases"), "approval_requests", type_="foreignkey"
    )
    op.drop_index(op.f("ix_approval_requests_case_id"), table_name="approval_requests")
    op.drop_column("approval_requests", "case_id")
    op.drop_table("case_events")
    op.drop_table("case_notes")
    op.drop_table("cases")
    op.drop_table("support_team_members")
    op.drop_table("support_teams")
    op.execute(sa.schema.DropSequence(sa.Sequence("case_number_seq")))
    op.drop_constraint(op.f("uq_orders_id_customer_id"), "orders", type_="unique")
