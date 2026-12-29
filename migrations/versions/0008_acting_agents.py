"""agents that act

Prepares the tables for Phase 6 and changes no existing data. `draft_runs` also
holds runs that ask a manager for a refund: they have a kind, the approval request
they made, who stopped them, and two more statuses. `case_memory` will hold one
short entry for each closed case. Nothing is written there yet.

Five checks, one index and one trigger are replaced by ones that also allow the
new values. Everything they allowed before is still allowed.

Downgrade loses data: every refund run with its draft, decisions and costs, and
every memory entry. It counts them and refuses unless run as
`alembic -x allow_history_loss=true downgrade 0007`. The approval requests and the
replies that were sent are kept, like the history of the cases and the audit records.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-29 18:00:00.000000+00:00
"""

import logging
import sys

import sqlalchemy as sa
from alembic import context, op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

log = logging.getLogger(f"alembic.{__name__}")

HISTORY_LOSS_FLAG = "allow_history_loss"
_STATUSES = ("queued", "running", "ready", "handed_over", "failed")
_STEPS = (
    "load",
    "classify",
    "summarize",
    "questions",
    "search",
    "check_sources",
    "draft_reply",
    "check_reply",
    "save",
)
_HANDOVERS = ("no_policy_question", "not_answered", "not_supported", "no_answer")
_NEW_STATUSES = ("waiting_for_approval", "stopped")
_NEW_STEPS = ("understand", "check_policy", "check_rules", "ask_approval", "wait", "outcome")
_NEW_HANDOVERS = (
    "no_refund_wanted",
    "other_order",
    "refund_not_allowed",
    "case_without_order",
    "already_refunded",
    "unsupported_currency",
    "not_refundable",
    "amount_over_limit",
    "approval_open",
    "case_changed",
    "approval_expired",
    "approval_cancelled",
    "refund_failed",
)
# (table, column, old values, new values)
_ENUMS = (
    ("draft_runs", "status", _STATUSES, _NEW_STATUSES),
    ("draft_runs", "step", _STEPS, _NEW_STEPS),
    ("model_calls", "step", _STEPS, _NEW_STEPS),
    ("drafts", "handover_reason", _HANDOVERS, _NEW_HANDOVERS),
)
_UNFINISHED = "status IN ('queued', 'running')"
_UNFINISHED_NOW = "status IN ('queued', 'running', 'waiting_for_approval')"

_GUARD_BEFORE = """
        IF TG_OP = 'DELETE' THEN
            problem := 'draft runs cannot be deleted';
        ELSIF TG_OP = 'INSERT' THEN
            IF NEW.status <> 'queued' THEN
                problem := 'a draft run starts as queued';
            END IF;
        ELSIF OLD.finished_at IS NOT NULL THEN
            problem := 'a finished draft run cannot change';
        ELSIF (NEW.id, NEW.case_id, NEW.requested_by_user_id, NEW.provider, NEW.model,
               NEW.prompt_version, NEW.created_at)
              IS DISTINCT FROM
              (OLD.id, OLD.case_id, OLD.requested_by_user_id, OLD.provider, OLD.model,
               OLD.prompt_version, OLD.created_at)
        THEN
            problem := 'what a draft run was asked for cannot change';
        ELSIF OLD.status = 'queued' AND NEW.status IN ('ready', 'handed_over') THEN
            problem := format('a draft run cannot go from %s to %s', OLD.status, NEW.status);
        END IF;
    """
_GUARD_NOW = """
        IF TG_OP = 'DELETE' THEN
            problem := 'draft runs cannot be deleted';
        ELSIF TG_OP = 'INSERT' THEN
            IF NEW.status <> 'queued' OR NEW.approval_request_id IS NOT NULL THEN
                problem := 'a draft run starts as queued';
            END IF;
        ELSIF OLD.finished_at IS NOT NULL THEN
            problem := 'a finished draft run cannot change';
        ELSIF (NEW.id, NEW.case_id, NEW.requested_by_user_id, NEW.provider, NEW.model,
               NEW.prompt_version, NEW.created_at, NEW.kind)
              IS DISTINCT FROM
              (OLD.id, OLD.case_id, OLD.requested_by_user_id, OLD.provider, OLD.model,
               OLD.prompt_version, OLD.created_at, OLD.kind)
        THEN
            problem := 'what a draft run was asked for cannot change';
        ELSIF OLD.approval_request_id IS NOT NULL
            AND NEW.approval_request_id IS DISTINCT FROM OLD.approval_request_id
        THEN
            problem := 'a draft run asks for one approval, and it cannot change';
        ELSIF NEW.approval_request_id IS NOT NULL AND OLD.approval_request_id IS NULL
            AND NOT EXISTS (SELECT FROM approval_requests
                            WHERE id = NEW.approval_request_id AND case_id = NEW.case_id
                            AND requested_by_user_id = NEW.requested_by_user_id)
        THEN
            problem := 'the approval of a draft run is of its own case and person';
        ELSIF OLD.status = 'queued'
                AND NEW.status IN ('ready', 'handed_over', 'waiting_for_approval')
            OR OLD.status = 'waiting_for_approval'
                AND NEW.status IN ('queued', 'ready', 'handed_over')
        THEN
            problem := format('a draft run cannot go from %s to %s', OLD.status, NEW.status);
        END IF;
    """


def _set_guard(body: str) -> None:
    op.execute(
        "CREATE OR REPLACE FUNCTION guard_draft_runs() RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"DECLARE problem text; BEGIN {body} "
        "IF problem IS NOT NULL THEN "
        "RAISE EXCEPTION '%', problem USING ERRCODE = 'restrict_violation'; "
        "END IF; "
        "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END $$"
    )


def _replace_check(table: str, name: str, condition: str) -> None:
    name = op.f(f"ck_{table}_{name}")
    op.drop_constraint(name, table, type_="check")
    op.create_check_constraint(name, table, condition)


def _set_values(*, with_new: bool) -> None:
    for table, column, old, new in _ENUMS:
        values = ", ".join(f"'{value}'" for value in (old + new if with_new else old))
        _replace_check(table, column, f"{column} IN ({values})")
    unfinished = _UNFINISHED_NOW if with_new else _UNFINISHED
    _replace_check(
        "draft_runs", "finished_at_matches_status", f"({unfinished}) = (finished_at IS NULL)"
    )
    op.drop_index("uq_draft_runs_case_id_unfinished", table_name="draft_runs")
    op.create_index(
        "uq_draft_runs_case_id_unfinished",
        "draft_runs",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text(unfinished),
    )


def upgrade() -> None:
    op.add_column(
        "draft_runs",
        sa.Column(
            "kind",
            sa.Enum(
                "draft",
                "refund",
                name="kind",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="draft",
            nullable=False,
        ),
    )
    op.add_column("draft_runs", sa.Column("approval_request_id", sa.Uuid(), nullable=True))
    op.add_column("draft_runs", sa.Column("stopped_by_user_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_draft_runs_approval_request_id_approval_requests"),
        "draft_runs",
        "approval_requests",
        ["approval_request_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_draft_runs_stopped_by_user_id_users"),
        "draft_runs",
        "users",
        ["stopped_by_user_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        op.f("uq_draft_runs_approval_request_id"), "draft_runs", ["approval_request_id"]
    )
    _set_values(with_new=True)
    op.create_check_constraint(
        op.f("ck_draft_runs_approval_only_for_refunds"),
        "draft_runs",
        "kind = 'refund' OR approval_request_id IS NULL",
    )
    op.create_check_constraint(
        op.f("ck_draft_runs_waits_for_its_approval"),
        "draft_runs",
        "status <> 'waiting_for_approval' OR approval_request_id IS NOT NULL",
    )
    op.create_check_constraint(
        op.f("ck_draft_runs_stopped_by_matches_status"),
        "draft_runs",
        "(status = 'stopped') = (stopped_by_user_id IS NOT NULL)",
    )
    _set_guard(_GUARD_NOW)
    op.create_table(
        "case_memory",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column(
            "category",
            sa.Enum(
                "account_access",
                "billing_payments",
                "orders_delivery",
                "refunds_returns",
                "technical_support",
                "general_inquiry",
                name="category",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "refund",
            sa.Enum(
                "made",
                "rejected",
                name="refund",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("solution", sa.Text(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "solution ~ '[^[:space:]]' AND char_length(solution) <= 5000",
            name=op.f("ck_case_memory_solution_length"),
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["cases.id"],
            name=op.f("fk_case_memory_case_id_cases"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_case_memory_customer_id_customers"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_case_memory")),
        sa.UniqueConstraint("case_id", name=op.f("uq_case_memory_case_id")),
    )
    op.create_index(
        op.f("ix_case_memory_customer_id_closed_at"),
        "case_memory",
        ["customer_id", "closed_at"],
        unique=False,
    )


def _history_loss_allowed() -> bool:
    return context.get_x_argument(as_dictionary=True).get(HISTORY_LOSS_FLAG) == "true"


_REFUND_RUNS = "SELECT id FROM draft_runs WHERE kind = 'refund'"
_REFUND_DRAFTS = f"SELECT id FROM drafts WHERE run_id IN ({_REFUND_RUNS})"  # noqa: S608
# In an order in which they can be deleted.
_LOST_ROWS = (
    ("draft_decisions", f"draft_id IN ({_REFUND_DRAFTS})"),
    ("draft_citations", f"draft_id IN ({_REFUND_DRAFTS})"),
    ("drafts", f"run_id IN ({_REFUND_RUNS})"),
    ("model_calls", f"run_id IN ({_REFUND_RUNS})"),
    ("draft_runs", "kind = 'refund'"),
)


def downgrade() -> None:
    # So that nothing is saved between counting and deleting.
    op.execute(
        "LOCK TABLE draft_runs, drafts, draft_citations, draft_decisions, model_calls, "
        "case_memory IN ACCESS EXCLUSIVE MODE"
    )
    runs, entries = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT (SELECT count(*) FROM draft_runs WHERE kind = 'refund'), "
                "(SELECT count(*) FROM case_memory)"
            )
        )
        .one()
    )
    if runs or entries:
        lost = (
            f"{runs} refund run(s) with their drafts, decisions and costs, "
            f"and {entries} memory entry(s)"
        )
        if not _history_loss_allowed():
            raise RuntimeError(
                f"Refusing to downgrade 0008: this destroys {lost}. Nothing was changed. To "
                f"accept the loss, run `alembic -x {HISTORY_LOSS_FLAG}=true downgrade 0007`."
            )
        message = f"Downgrading 0008 permanently destroys {lost}."
        log.warning(message)
        # env.py configures no logging, so tell the operator directly as well.
        print(f"WARNING: {message}", file=sys.stderr)  # noqa: T201
        for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            op.execute(
                f"DELETE FROM {table} "  # noqa: S608
                f"WHERE thread_id IN (SELECT id::text FROM ({_REFUND_RUNS}) AS runs)"
            )
        for table, condition in _LOST_ROWS:
            op.execute(f"ALTER TABLE {table} DISABLE TRIGGER {table}_guard")
            op.execute(f"DELETE FROM {table} WHERE {condition}")  # noqa: S608
            op.execute(f"ALTER TABLE {table} ENABLE TRIGGER {table}_guard")
    op.drop_table("case_memory")
    _set_guard(_GUARD_BEFORE)
    for name in (
        "approval_only_for_refunds",
        "waits_for_its_approval",
        "stopped_by_matches_status",
    ):
        op.drop_constraint(op.f(f"ck_draft_runs_{name}"), "draft_runs", type_="check")
    _set_values(with_new=False)
    for column in ("stopped_by_user_id", "approval_request_id", "kind"):
        op.drop_column("draft_runs", column)  # with its constraints
