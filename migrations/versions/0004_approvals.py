"""approval requests and simulated refunds

Turns the Phase 1 foundation of `approval_requests` into the approval workflow:

- the states cancelled, expired, executing, executed and failed, and the
  columns and checks they need. The rule against self-approval is unchanged;
- unique indexes: one open or successful request per order, and one open
  request per case;
- a trigger that fixes what a request asks for, allows only the approved state
  changes and refuses deletion;
- `simulated_refunds`, the records of the simulated payment provider;
- three new case event types.

Upgrade refuses to run while `approval_requests` holds rows. No released code
has written any, and their amounts and deadlines could only be guessed.

Downgrade loses data. Revision 0003 cannot represent approval requests, their
history or simulated refunds. Downgrade counts them and refuses unless run as
`alembic -x allow_history_loss=true downgrade 0003`. Cases that are waiting for
approval then return to in progress, since nothing could release them later.
Audit events and `orders.refunded` are kept.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-24 09:00:00.000000+00:00
"""

import logging
import sys

import sqlalchemy as sa
from alembic import context, op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

log = logging.getLogger(f"alembic.{__name__}")

OLD_STATUSES = ("pending", "approved", "rejected")
STATUSES = (
    "pending",
    "approved",
    "executing",
    "executed",
    "rejected",
    "cancelled",
    "expired",
    "failed",
)
OLD_EVENT_TYPES = (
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
APPROVAL_EVENT_TYPES = ("approval_requested", "approval_decided", "approval_finished")
EVENT_TABLES = ("case_events", "case_event_content")
HISTORY_LOSS_FLAG = "allow_history_loss"

NEW_CHECKS = {
    "action_type": "action_type = 'create_refund_request'",
    "action_payload": (
        """action_payload IN ('{"reason_code": "not_delivered"}'::jsonb, """
        """'{"reason_code": "return"}'::jsonb, """
        """'{"reason_code": "damaged_or_incorrect"}'::jsonb)"""
    ),
    "reason_length": "reason ~ '[^[:space:]]' AND char_length(reason) <= 1000",
    "amount_positive": "amount > 0",
    "currency_format": "currency ~ '^[A-Z]{3}$'",
    "deadlines_ordered": "created_at < overdue_after AND overdue_after < expires_at",
    "decision_note_length": (
        "decision_note IS NULL OR (decided_at IS NOT NULL "
        "AND decision_note ~ '[^[:space:]]' AND char_length(decision_note) <= 1000)"
    ),
    "decision_note_required": (
        "decision_note IS NOT NULL OR (status <> 'rejected' "
        "AND NOT (outside_window AND decided_at IS NOT NULL))"
    ),
    "start_by_matches_approval": (
        "(start_by IS NOT NULL) = (decided_at IS NOT NULL AND status <> 'rejected')"
    ),
    "cancelled_by_matches_status": "(status = 'cancelled') = (cancelled_by_user_id IS NOT NULL)",
    "finished_at_matches_status": (
        "(status IN ('executed', 'rejected', 'cancelled', 'expired', 'failed')) "
        "= (finished_at IS NOT NULL)"
    ),
    "attempts_match_status": (
        "attempts >= 0 AND (attempts > 0 OR status NOT IN ('executing', 'executed'))"
    ),
    "schedule_only_while_executing": (
        "status = 'executing' OR (next_attempt_at IS NULL AND claimed_until IS NULL)"
    ),
    "failure_code_matches_status": "(status = 'failed') = (failure_code IS NOT NULL)",
    "provider_reference_matches_status": (
        "(status = 'executed') = (provider_reference IS NOT NULL)"
    ),
}
OLD_DECISION_COMPLETE = (
    "(status = 'pending' AND decided_by_user_id IS NULL AND decided_at IS NULL) OR "
    "(status <> 'pending' AND decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL)"
)
DECISION_COMPLETE = (
    "CASE WHEN status IN ('pending', 'cancelled') "
    "THEN decided_by_user_id IS NULL AND decided_at IS NULL "
    "WHEN status = 'expired' "
    "THEN (decided_by_user_id IS NULL) = (decided_at IS NULL) "
    "ELSE decided_by_user_id IS NOT NULL AND decided_at IS NOT NULL END"
)


def _timestamp(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _new_columns() -> list[sa.Column]:
    return [
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("outside_window", sa.Boolean(), nullable=False),
        _timestamp("overdue_after", nullable=False),
        _timestamp("expires_at", nullable=False),
        _timestamp("overdue_recorded_at"),
        _timestamp("start_by"),
        sa.Column("cancelled_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        _timestamp("next_attempt_at"),
        _timestamp("claimed_until"),
        sa.Column("provider_reference", sa.String(length=64), nullable=True),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        _timestamp("finished_at"),
    ]


def _replace_check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
    op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, condition)


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def upgrade() -> None:
    existing = op.get_bind().scalar(sa.text("SELECT count(*) FROM approval_requests"))
    if existing:
        raise RuntimeError(
            f"Refusing to upgrade to 0004: approval_requests holds {existing} row(s) without "
            "an amount or a deadline, and these cannot be guessed. Nothing was changed."
        )

    for column in _new_columns():
        op.add_column("approval_requests", column)
    for name in ("case_id", "order_id", "reason"):
        op.alter_column("approval_requests", name, nullable=False)
    _replace_check("approval_requests", "status", _one_of("status", STATUSES))
    _replace_check("approval_requests", "decision_complete", DECISION_COMPLETE)
    for name, condition in NEW_CHECKS.items():
        op.create_check_constraint(
            op.f(f"ck_approval_requests_{name}"), "approval_requests", condition
        )
    op.create_foreign_key(
        op.f("fk_approval_requests_cancelled_by_user_id_users"),
        "approval_requests",
        "users",
        ["cancelled_by_user_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        op.f("ix_approval_requests_cancelled_by_user_id"),
        "approval_requests",
        ["cancelled_by_user_id"],
        unique=False,
    )
    op.create_index(
        "uq_approval_requests_order_id_open_or_executed",
        "approval_requests",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'approved', 'executing', 'executed')"),
    )
    op.create_index(
        "uq_approval_requests_case_id_open",
        "approval_requests",
        ["case_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending', 'approved', 'executing')"),
    )

    op.execute(
        """
        CREATE FUNCTION guard_approval_request() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            problem text;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                problem := 'approval requests cannot be deleted';
            ELSIF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'pending' THEN
                    problem := 'an approval request starts as pending';
                END IF;
            ELSIF OLD.status IN ('executed', 'rejected', 'cancelled', 'expired', 'failed') THEN
                problem := 'a finished approval request cannot change';
            ELSIF (NEW.id, NEW.action_type, NEW.action_payload, NEW.case_id, NEW.order_id,
                   NEW.amount, NEW.currency, NEW.reason, NEW.outside_window,
                   NEW.requested_by_user_id, NEW.created_at, NEW.overdue_after, NEW.expires_at)
                  IS DISTINCT FROM
                  (OLD.id, OLD.action_type, OLD.action_payload, OLD.case_id, OLD.order_id,
                   OLD.amount, OLD.currency, OLD.reason, OLD.outside_window,
                   OLD.requested_by_user_id, OLD.created_at, OLD.overdue_after, OLD.expires_at)
            THEN
                problem := 'what an approval request asks for cannot change';
            ELSIF OLD.status <> 'pending'
                  AND (NEW.decided_by_user_id, NEW.decided_at, NEW.decision_note, NEW.start_by)
                      IS DISTINCT FROM
                      (OLD.decided_by_user_id, OLD.decided_at, OLD.decision_note, OLD.start_by)
            THEN
                problem := 'a decision cannot change';
            ELSIF NEW.status <> OLD.status
                  AND (OLD.status, NEW.status) NOT IN (
                      ('pending', 'approved'), ('pending', 'rejected'),
                      ('pending', 'cancelled'), ('pending', 'expired'),
                      ('approved', 'executing'), ('approved', 'expired'),
                      ('approved', 'failed'),
                      ('executing', 'executed'), ('executing', 'failed'))
            THEN
                problem := format('an approval request cannot go from %s to %s',
                                  OLD.status, NEW.status);
            END IF;
            IF problem IS NOT NULL THEN
                RAISE EXCEPTION '%', problem USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER approval_requests_guard BEFORE INSERT OR UPDATE OR DELETE "
        "ON approval_requests FOR EACH ROW EXECUTE FUNCTION guard_approval_request()"
    )

    op.create_table(
        "simulated_refunds",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_simulated_refunds_amount_positive")),
        sa.CheckConstraint(
            "currency ~ '^[A-Z]{3}$'", name=op.f("ck_simulated_refunds_currency_format")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_simulated_refunds")),
        sa.UniqueConstraint("idempotency_key", name=op.f("uq_simulated_refunds_idempotency_key")),
    )
    for table in EVENT_TABLES:
        _replace_check(
            table, "event_type", _one_of("event_type", OLD_EVENT_TYPES + APPROVAL_EVENT_TYPES)
        )


def _history_loss_allowed() -> bool:
    return context.get_x_argument(as_dictionary=True).get(HISTORY_LOSS_FLAG) == "true"


def downgrade() -> None:
    requests, events, refunds, unresolved = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT (SELECT count(*) FROM approval_requests), "
                "(SELECT count(*) FROM case_events WHERE event_type IN "
                "('approval_requested', 'approval_decided', 'approval_finished')), "
                "(SELECT count(*) FROM simulated_refunds), "
                "(SELECT count(*) FROM approval_requests WHERE status = 'executing')"
            )
        )
        .one()
    )
    if requests or events or refunds:
        counts = (
            f"{requests} approval request(s), {events} approval entry(ies) in case history and "
            f"{refunds} simulated refund(s)"
        )
        if unresolved:
            counts += (
                f", including {unresolved} refund(s) still being made, which may have been paid "
                "and could then be paid a second time"
            )
        if not _history_loss_allowed():
            raise RuntimeError(
                f"Refusing to downgrade 0004: {counts} cannot be represented in revision 0003 "
                "and would be destroyed. Nothing was changed. To accept the loss, run "
                f"`alembic -x {HISTORY_LOSS_FLAG}=true downgrade 0003`."
            )
        message = f"Downgrading 0004 permanently destroys {counts}."
        log.warning(message)
        # env.py configures no logging, so tell the operator directly as well.
        print(f"WARNING: {message}", file=sys.stderr)  # noqa: T201
        _release_waiting_cases()

    op.execute("DROP TRIGGER approval_requests_guard ON approval_requests")
    op.execute("DROP FUNCTION guard_approval_request()")
    op.execute("DELETE FROM approval_requests")
    # History is immutable, so the trigger must step aside for these entries only.
    op.execute("ALTER TABLE case_events DISABLE TRIGGER case_events_immutable")
    op.execute(
        "DELETE FROM case_events WHERE event_type IN "
        "('approval_requested', 'approval_decided', 'approval_finished')"
    )
    op.execute("ALTER TABLE case_events ENABLE TRIGGER case_events_immutable")

    for table in EVENT_TABLES:
        _replace_check(table, "event_type", _one_of("event_type", OLD_EVENT_TYPES))
    op.drop_table("simulated_refunds")

    op.drop_index("uq_approval_requests_case_id_open", table_name="approval_requests")
    op.drop_index("uq_approval_requests_order_id_open_or_executed", table_name="approval_requests")
    op.drop_index(op.f("ix_approval_requests_cancelled_by_user_id"), table_name="approval_requests")
    op.drop_constraint(
        op.f("fk_approval_requests_cancelled_by_user_id_users"),
        "approval_requests",
        type_="foreignkey",
    )
    for name in NEW_CHECKS:
        op.drop_constraint(op.f(f"ck_approval_requests_{name}"), "approval_requests", type_="check")
    _replace_check("approval_requests", "decision_complete", OLD_DECISION_COMPLETE)
    _replace_check("approval_requests", "status", _one_of("status", OLD_STATUSES))
    for name in ("case_id", "order_id", "reason"):
        op.alter_column("approval_requests", name, nullable=True)
    for column in reversed(_new_columns()):
        op.drop_column("approval_requests", column.name)


def _release_waiting_cases() -> None:
    """Return cases to work that only their approval request could have released."""
    op.execute(
        "WITH released AS (UPDATE cases SET status = 'in_progress', version = version + 1, "
        "updated_at = now() WHERE status = 'waiting_for_approval' RETURNING id) "
        "INSERT INTO case_events (case_id, event_type, visibility, from_status, to_status) "
        "SELECT id, 'status_changed', 'customer', 'waiting_for_approval', 'in_progress' "
        "FROM released"
    )
    # Run deferred checks now: a further downgrade in this transaction alters `cases`.
    op.execute("SET CONSTRAINTS ALL IMMEDIATE")
