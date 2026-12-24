"""AI drafts

Adds the tables for drafts (Phase 5): the runs of the workflow, the drafts with
their citations and decisions, one row for each call to a model, and LangGraph's
own checkpoint tables. One column is new: `customers.is_sample`. It is false for
every existing customer, so run `seed` again to mark the synthetic ones.

Triggers keep saved drafts, decisions and finished calls from changing, allow only
the approved state changes, and refuse deletion.

Downgrade loses data: every run, draft and decision, what was spent, and which
customers are synthetic. It counts them and refuses unless run as
`alembic -x allow_history_loss=true downgrade 0006`. Replies that were accepted
are notes of their cases and are kept, like audit records.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-24 22:00:00.000000+00:00
"""

import logging
import sys

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

log = logging.getLogger(f"alembic.{__name__}")

HISTORY_LOSS_FLAG = "allow_history_loss"
# In an order in which they can be dropped.
TABLES = (
    "draft_decisions",
    "draft_citations",
    "model_calls",
    "drafts",
    "draft_runs",
    "checkpoint_writes",
    "checkpoint_blobs",
    "checkpoints",
    "checkpoint_migrations",
)
# The last of LangGraph's own schema changes that these tables include.
CHECKPOINT_SCHEMA = 9
_GUARDS = {
    "draft_runs": """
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
    """,
    # Texts can only be removed, once nobody can accept them any more.
    "drafts": """
        IF TG_OP = 'DELETE' THEN
            problem := 'drafts cannot be deleted';
        ELSIF TG_OP = 'INSERT' THEN
            IF NEW.status <> 'open' THEN
                problem := 'a draft starts as open';
            ELSIF NOT EXISTS (SELECT FROM draft_runs
                              WHERE id = NEW.run_id AND finished_at IS NOT NULL) THEN
                problem := 'a draft is saved when its run ends';
            END IF;
        ELSIF OLD.status <> 'open' AND NEW.status <> OLD.status THEN
            problem := 'a closed draft cannot change';
        ELSIF (NEW.id, NEW.run_id, NEW.category, NEW.priority, NEW.handover_reason,
               NEW.case_version, NEW.last_message_id, NEW.order_updated_at,
               NEW.messages_left_out, NEW.created_at)
              IS DISTINCT FROM
              (OLD.id, OLD.run_id, OLD.category, OLD.priority, OLD.handover_reason,
               OLD.case_version, OLD.last_message_id, OLD.order_updated_at,
               OLD.messages_left_out, OLD.created_at)
            OR NEW.category_reason <> OLD.category_reason
            OR NEW.priority_reason <> OLD.priority_reason
            OR NEW.summary <> OLD.summary
            OR NEW.reply <> OLD.reply
            OR (NEW.questions <> OLD.questions AND NEW.questions <> '[]'::jsonb)
            OR (OLD.category_reason IS NULL AND NEW.category_reason IS NOT NULL)
            OR (OLD.priority_reason IS NULL AND NEW.priority_reason IS NOT NULL)
            OR (OLD.summary IS NULL AND NEW.summary IS NOT NULL)
            OR (OLD.reply IS NULL AND NEW.reply IS NOT NULL)
        THEN
            problem := 'a saved draft cannot change';
        ELSIF OLD.status = 'open'
            AND (NEW.category_reason, NEW.priority_reason, NEW.summary, NEW.reply, NEW.questions)
                IS DISTINCT FROM
                (OLD.category_reason, OLD.priority_reason, OLD.summary, OLD.reply, OLD.questions)
        THEN
            problem := 'the texts of an open draft cannot be removed';
        END IF;
    """,
    "draft_citations": """
        IF TG_OP <> 'INSERT' THEN
            problem := 'citations cannot change';
        ELSIF NOT EXISTS (SELECT FROM document_chunks
                          WHERE id = NEW.chunk_id AND version_id = NEW.version_id) THEN
            problem := 'a citation names a passage of its version';
        END IF;
    """,
    "draft_decisions": """
        IF TG_OP <> 'INSERT' THEN
            problem := 'decisions cannot change';
        ELSIF NOT EXISTS (SELECT FROM drafts
                          WHERE id = NEW.draft_id AND status = 'open'
                          AND CASE NEW.part WHEN 'reply' THEN reply IS NOT NULL
                              ELSE category IS NOT NULL END
                          FOR SHARE) THEN
            problem := 'only a part of an open draft can be decided';
        END IF;
    """,
    "model_calls": """
        IF TG_OP = 'DELETE' THEN
            problem := 'model calls cannot be deleted';
        ELSIF TG_OP = 'UPDATE' THEN
            IF OLD.finished_at IS NOT NULL THEN
                problem := 'a finished model call cannot change';
            ELSIF (NEW.id, NEW.run_id, NEW.step, NEW.provider, NEW.model, NEW.started_at)
                  IS DISTINCT FROM
                  (OLD.id, OLD.run_id, OLD.step, OLD.provider, OLD.model, OLD.started_at)
            THEN
                problem := 'only the result of a model call can change';
            END IF;
        END IF;
    """,
}


def upgrade() -> None:
    op.create_table(
        "checkpoint_blobs",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_ns", sa.Text(), server_default=sa.text("''::text"), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("blob", sa.LargeBinary(), nullable=True),
        sa.PrimaryKeyConstraint(
            "thread_id", "checkpoint_ns", "channel", "version", name=op.f("pk_checkpoint_blobs")
        ),
    )
    op.create_index(
        "checkpoint_blobs_thread_id_idx", "checkpoint_blobs", ["thread_id"], unique=False
    )
    op.create_table(
        "checkpoint_migrations",
        sa.Column("v", sa.Integer(), autoincrement=False, nullable=False),
        sa.PrimaryKeyConstraint("v", name=op.f("pk_checkpoint_migrations")),
    )
    op.create_table(
        "checkpoint_writes",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_ns", sa.Text(), server_default=sa.text("''::text"), nullable=False),
        sa.Column("checkpoint_id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("idx", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=True),
        sa.Column("blob", sa.LargeBinary(), nullable=False),
        sa.Column("task_path", sa.Text(), server_default=sa.text("''::text"), nullable=False),
        sa.PrimaryKeyConstraint(
            "thread_id",
            "checkpoint_ns",
            "checkpoint_id",
            "task_id",
            "idx",
            name=op.f("pk_checkpoint_writes"),
        ),
    )
    op.create_index(
        "checkpoint_writes_thread_id_idx", "checkpoint_writes", ["thread_id"], unique=False
    )
    op.create_table(
        "checkpoints",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("checkpoint_ns", sa.Text(), server_default=sa.text("''::text"), nullable=False),
        sa.Column("checkpoint_id", sa.Text(), nullable=False),
        sa.Column("parent_checkpoint_id", sa.Text(), nullable=True),
        sa.Column("type", sa.Text(), nullable=True),
        sa.Column("checkpoint", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "thread_id", "checkpoint_ns", "checkpoint_id", name=op.f("pk_checkpoints")
        ),
    )
    op.create_index("checkpoints_thread_id_idx", "checkpoints", ["thread_id"], unique=False)
    op.create_table(
        "draft_runs",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("case_id", sa.Uuid(), nullable=False),
        sa.Column("requested_by_user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "running",
                "ready",
                "handed_over",
                "failed",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="queued",
            nullable=False,
        ),
        sa.Column(
            "step",
            sa.Enum(
                "load",
                "classify",
                "summarize",
                "questions",
                "search",
                "check_sources",
                "draft_reply",
                "check_reply",
                "save",
                name="step",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("worked_ms", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.Integer(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (failure_code IS NOT NULL)",
            name=op.f("ck_draft_runs_failure_code_matches_status"),
        ),
        sa.CheckConstraint(
            "(status IN ('queued', 'running')) = (finished_at IS NULL)",
            name=op.f("ck_draft_runs_finished_at_matches_status"),
        ),
        sa.CheckConstraint(
            "attempts >= 0 AND (attempts > 0 OR status <> 'running')",
            name=op.f("ck_draft_runs_attempts_match_status"),
        ),
        sa.CheckConstraint(
            "next_attempt_at IS NULL OR status IN ('queued', 'running')",
            name=op.f("ck_draft_runs_schedule_only_while_unfinished"),
        ),
        sa.CheckConstraint("worked_ms >= 0", name=op.f("ck_draft_runs_worked_ms_not_negative")),
        sa.ForeignKeyConstraint(
            ["case_id"], ["cases.id"], name=op.f("fk_draft_runs_case_id_cases"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_user_id"],
            ["users.id"],
            name=op.f("fk_draft_runs_requested_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_draft_runs")),
    )
    op.create_index(
        op.f("ix_draft_runs_case_id_created_at"),
        "draft_runs",
        ["case_id", "created_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_draft_runs_requested_by_user_id_created_at"),
        "draft_runs",
        ["requested_by_user_id", "created_at"],
        unique=False,
    )
    op.create_index(op.f("ix_draft_runs_status"), "draft_runs", ["status"], unique=False)
    op.create_index(
        "uq_draft_runs_case_id_unfinished",
        "draft_runs",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_table(
        "drafts",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "open",
                "decided",
                "outdated",
                "expired",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            server_default="open",
            nullable=False,
        ),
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
            nullable=True,
        ),
        sa.Column("category_reason", sa.Text(), nullable=True),
        sa.Column(
            "priority",
            sa.Enum(
                "low",
                "medium",
                "high",
                "critical",
                name="priority",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("priority_reason", sa.Text(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column(
            "questions",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("reply", sa.Text(), nullable=True),
        sa.Column(
            "handover_reason",
            sa.Enum(
                "no_policy_question",
                "not_answered",
                "not_supported",
                "no_answer",
                name="handover_reason",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("case_version", sa.Integer(), nullable=False),
        sa.Column("last_message_id", sa.Uuid(), nullable=True),
        sa.Column("order_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("messages_left_out", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(status = 'open') = (closed_at IS NULL)",
            name=op.f("ck_drafts_closed_at_matches_status"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(questions) = 'array'", name=op.f("ck_drafts_questions_is_array")
        ),
        sa.CheckConstraint(
            "reply ~ '[^[:space:]]' AND char_length(reply) <= 5000",
            name=op.f("ck_drafts_reply_length"),
        ),
        sa.CheckConstraint(
            "summary ~ '[^[:space:]]' AND char_length(summary) <= 2000",
            name=op.f("ck_drafts_summary_length"),
        ),
        sa.CheckConstraint(
            "(category IS NULL) = (priority IS NULL)",
            name=op.f("ck_drafts_category_and_priority_together"),
        ),
        sa.CheckConstraint(
            "char_length(category_reason) <= 300 AND char_length(priority_reason) <= 300",
            name=op.f("ck_drafts_reason_length"),
        ),
        sa.CheckConstraint(
            "handover_reason IS NULL OR reply IS NULL",
            name=op.f("ck_drafts_no_reply_when_handed_over"),
        ),
        sa.ForeignKeyConstraint(
            ["last_message_id"],
            ["case_notes.id"],
            name=op.f("fk_drafts_last_message_id_case_notes"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["draft_runs.id"],
            name=op.f("fk_drafts_run_id_draft_runs"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_drafts")),
        sa.UniqueConstraint("run_id", name=op.f("uq_drafts_run_id")),
    )
    op.create_index(op.f("ix_drafts_status"), "drafts", ["status"], unique=False)
    op.create_table(
        "model_calls",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column(
            "step",
            sa.Enum(
                "load",
                "classify",
                "summarize",
                "questions",
                "search",
                "check_sources",
                "draft_reply",
                "check_reply",
                "save",
                name="step",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("model", sa.String(length=64), nullable=False),
        sa.Column("cost", sa.Numeric(precision=12, scale=8), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("outcome", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(outcome IS NULL) = (finished_at IS NULL)",
            name=op.f("ck_model_calls_finished_at_matches_outcome"),
        ),
        sa.CheckConstraint("cost >= 0", name=op.f("ck_model_calls_cost_not_negative")),
        sa.CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND duration_ms >= 0",
            name=op.f("ck_model_calls_numbers_not_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["draft_runs.id"],
            name=op.f("fk_model_calls_run_id_draft_runs"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_model_calls")),
    )
    op.create_index(op.f("ix_model_calls_run_id"), "model_calls", ["run_id"], unique=False)
    op.create_index(op.f("ix_model_calls_started_at"), "model_calls", ["started_at"], unique=False)
    op.create_table(
        "draft_citations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("draft_id", sa.Uuid(), nullable=False),
        sa.Column("question", sa.Integer(), nullable=False),
        sa.Column("sentence", sa.Integer(), nullable=True),
        sa.Column("chunk_id", sa.Uuid(), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("quotation", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "char_length(quotation) BETWEEN 20 AND 400",
            name=op.f("ck_draft_citations_quotation_length"),
        ),
        sa.CheckConstraint("question >= 0", name=op.f("ck_draft_citations_question_not_negative")),
        sa.CheckConstraint("sentence >= 0", name=op.f("ck_draft_citations_sentence_not_negative")),
        sa.ForeignKeyConstraint(
            ["chunk_id"],
            ["document_chunks.id"],
            name=op.f("fk_draft_citations_chunk_id_document_chunks"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["draft_id"],
            ["drafts.id"],
            name=op.f("fk_draft_citations_draft_id_drafts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["document_versions.id"],
            name=op.f("fk_draft_citations_version_id_document_versions"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_draft_citations")),
    )
    op.create_index(
        op.f("ix_draft_citations_draft_id"), "draft_citations", ["draft_id"], unique=False
    )
    op.create_index(
        op.f("ix_draft_citations_version_id"), "draft_citations", ["version_id"], unique=False
    )
    op.create_table(
        "draft_decisions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("draft_id", sa.Uuid(), nullable=False),
        sa.Column(
            "part",
            sa.Enum(
                "classification",
                "reply",
                name="part",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "outcome",
            sa.Enum(
                "accepted",
                "edited",
                "rejected",
                name="outcome",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "reason",
            sa.Enum(
                "wrong_facts",
                "wrong_source",
                "misses_question",
                "wrong_tone",
                "not_needed",
                name="reason",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("changed_share", sa.Numeric(precision=4, scale=3), nullable=True),
        sa.Column("decided_by_user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "decided_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("note_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "(outcome = 'edited') = (changed_share IS NOT NULL)",
            name=op.f("ck_draft_decisions_share_matches_outcome"),
        ),
        sa.CheckConstraint(
            "(outcome = 'rejected') = (reason IS NOT NULL)",
            name=op.f("ck_draft_decisions_reason_matches_outcome"),
        ),
        sa.CheckConstraint(
            "(part = 'reply' AND outcome <> 'rejected') = (note_id IS NOT NULL)",
            name=op.f("ck_draft_decisions_note_matches_outcome"),
        ),
        sa.CheckConstraint(
            "changed_share BETWEEN 0 AND 1", name=op.f("ck_draft_decisions_share_range")
        ),
        sa.ForeignKeyConstraint(
            ["decided_by_user_id"],
            ["users.id"],
            name=op.f("fk_draft_decisions_decided_by_user_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["draft_id"],
            ["drafts.id"],
            name=op.f("fk_draft_decisions_draft_id_drafts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["note_id"],
            ["case_notes.id"],
            name=op.f("fk_draft_decisions_note_id_case_notes"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_draft_decisions")),
        sa.UniqueConstraint("draft_id", "part", name=op.f("uq_draft_decisions_draft_id_part")),
        sa.UniqueConstraint("note_id", name=op.f("uq_draft_decisions_note_id")),
    )
    op.add_column(
        "customers", sa.Column("is_sample", sa.Boolean(), server_default="false", nullable=False)
    )
    for v in range(CHECKPOINT_SCHEMA + 1):
        op.execute(f"INSERT INTO checkpoint_migrations (v) VALUES ({v})")  # noqa: S608
    for table, body in _GUARDS.items():
        op.execute(
            f"CREATE FUNCTION guard_{table}() RETURNS trigger LANGUAGE plpgsql AS $$ "
            f"DECLARE problem text; BEGIN {body} "
            "IF problem IS NOT NULL THEN "
            "RAISE EXCEPTION '%', problem USING ERRCODE = 'restrict_violation'; "
            "END IF; "
            "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END $$"
        )
        op.execute(
            f"CREATE TRIGGER {table}_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION guard_{table}()"
        )


def _history_loss_allowed() -> bool:
    return context.get_x_argument(as_dictionary=True).get(HISTORY_LOSS_FLAG) == "true"


def downgrade() -> None:
    # So that nothing is saved between counting and dropping.
    op.execute("LOCK TABLE customers, draft_runs, drafts, draft_decisions IN ACCESS EXCLUSIVE MODE")
    runs, drafts, decisions, samples = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT (SELECT count(*) FROM draft_runs), (SELECT count(*) FROM drafts), "
                "(SELECT count(*) FROM draft_decisions), "
                "(SELECT count(*) FROM customers WHERE is_sample)"
            )
        )
        .one()
    )
    if runs or samples:
        lost = (
            f"{runs} draft run(s) with their costs, {drafts} draft(s), {decisions} decision(s), "
            f"and the mark of {samples} synthetic customer(s)"
        )
        if not _history_loss_allowed():
            raise RuntimeError(
                f"Refusing to downgrade 0007: this destroys {lost}. Nothing was changed. To "
                f"accept the loss, run `alembic -x {HISTORY_LOSS_FLAG}=true downgrade 0006`."
            )
        message = f"Downgrading 0007 permanently destroys {lost}."
        log.warning(message)
        # env.py configures no logging, so tell the operator directly as well.
        print(f"WARNING: {message}", file=sys.stderr)  # noqa: T201
    for table in TABLES:
        op.drop_table(table)  # with its trigger
    for table in _GUARDS:
        op.execute(f"DROP FUNCTION guard_{table}()")
    op.drop_column("customers", "is_sample")
