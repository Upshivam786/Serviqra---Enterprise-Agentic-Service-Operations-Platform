"""Migration 0004 keeps existing data and never destroys approval records silently.

As for 0003, these tests commit their own rows and remove them again however
they end.
"""

import logging
from argparse import Namespace
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

SNAPSHOT_QUERIES = {
    "users": "SELECT to_jsonb(t) FROM users t WHERE id IN (:user_id, :manager_id) ORDER BY email",
    "customers": "SELECT to_jsonb(t) FROM customers t WHERE id = :customer_id",
    "orders": "SELECT to_jsonb(t) FROM orders t WHERE id = :order_id",
    "support_teams": "SELECT to_jsonb(t) FROM support_teams t WHERE id = :team_id",
    "cases": "SELECT to_jsonb(t) FROM cases t WHERE id = :case_id",
    "case_notes": "SELECT to_jsonb(t) FROM case_notes t WHERE case_id = :case_id ORDER BY seq",
    "case_events": "SELECT to_jsonb(t) FROM case_events t WHERE case_id = :case_id ORDER BY seq",
    "case_event_content": "SELECT to_jsonb(t) FROM case_event_content t WHERE case_id = :case_id",
    "audit_events": "SELECT to_jsonb(t) FROM audit_events t WHERE id = :audit_id",
}
PENDING_REQUEST = (
    "INSERT INTO approval_requests (id, order_id, case_id, action_type, action_payload, reason, "
    "amount, currency, outside_window, requested_by_user_id, overdue_after, expires_at) VALUES "
    "(:approval_id, :order_id, :case_id, 'create_refund_request', "
    "'{\"reason_code\": \"not_delivered\"}', 'Lost', 9.99, 'INR', false, :user_id, "
    "now() + interval '24 hours', now() + interval '72 hours')"
)

APPROVE_AND_START = (
    "UPDATE approval_requests SET status = 'approved', decided_by_user_id = :manager_id, "
    "decided_at = now(), start_by = now() + interval '24 hours' WHERE id = :approval_id",
    "UPDATE approval_requests SET status = 'executing', attempts = 1, "
    "claimed_until = now() + interval '5 minutes' WHERE id = :approval_id",
)


def _run(connection, sql, ids):
    return connection.execute(text(sql.replace('": "', '"\\: "')), ids)


def _snapshot(connection, ids):
    return {
        table: connection.scalars(text(query), ids).all()
        for table, query in SNAPSHOT_QUERIES.items()
    }


def _revision(connection):
    return connection.scalar(text("SELECT version_num FROM alembic_version"))


def _schema(connection):
    """Columns, constraints, indexes, triggers and functions of the whole schema."""
    return {
        name: sorted(map(str, connection.execute(text(query)).all()))
        for name, query in {
            "columns": (
                "SELECT table_name, column_name, data_type, is_nullable, column_default, "
                "character_maximum_length, numeric_precision, numeric_scale "
                "FROM information_schema.columns WHERE table_schema = 'public'"
            ),
            "constraints": (
                "SELECT conrelid::regclass, conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE connamespace = 'public'::regnamespace"
            ),
            "indexes": "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public'",
            "triggers": (
                "SELECT pg_get_triggerdef(oid), tgenabled FROM pg_trigger WHERE NOT tgisinternal"
            ),
            "functions": (
                "SELECT proname, prosrc FROM pg_proc WHERE pronamespace = 'public'::regnamespace"
            ),
        }.items()
    }


@pytest.fixture
def accepting_loss(settings):
    """The same configuration, run as `alembic -x allow_history_loss=true`."""
    config = Config(Path(__file__).parents[2] / "alembic.ini")
    config.attributes["settings"] = settings
    config.cmd_opts = Namespace(x=["allow_history_loss=true"])
    return config


@pytest.fixture
def rows(engine, alembic_config, accepting_loss, password_hash):
    """One row in every table that exists at revision 0003, except approval_requests."""
    names = ("user", "manager", "customer", "order", "team", "case", "event", "approval", "audit")
    ids = {f"{name}_id": uuid4() for name in names}
    command.downgrade(alembic_config, "0003")
    try:
        with engine.begin() as connection:
            for sql in (
                "INSERT INTO users (id, email, full_name, password_hash) VALUES "
                "(:user_id, 'migration4@example.com', 'Migration Four', :hash), "
                "(:manager_id, 'migration4m@example.com', 'Manager Four', :hash)",
                "INSERT INTO customers (id, user_id, name, email) VALUES "
                "(:customer_id, :user_id, 'Migration Four', 'm4@example.com')",
                "INSERT INTO orders (id, order_number, customer_id, status, category, amount, "
                "currency) VALUES (:order_id, 'MIG-0004', :customer_id, 'in_transit', 'Books', "
                "9.99, 'INR')",
                "INSERT INTO support_teams (id, name) VALUES (:team_id, 'Migration team')",
                "INSERT INTO cases (id, customer_id, order_id, created_by_user_id, team_id, "
                "subject, description, category, status) VALUES (:case_id, :customer_id, "
                ":order_id, :user_id, :team_id, 'Lost book', 'Never came', "
                "'refunds_returns', 'escalated')",
                "INSERT INTO case_notes (case_id, author_user_id, visibility, body) VALUES "
                "(:case_id, :user_id, 'customer', 'Any news?')",
                "INSERT INTO case_events (id, case_id, event_type, visibility, to_status) VALUES "
                "(:event_id, :case_id, 'status_changed', 'customer', 'escalated')",
                "INSERT INTO case_event_content (event_id, case_id, event_type, to_status, kind, "
                "visibility, body) VALUES (:event_id, :case_id, 'status_changed', 'escalated', "
                "'escalation_reason', 'internal', 'Angry customer')",
                "INSERT INTO audit_events (id, actor_user_id, action, entity_type, entity_id) "
                "VALUES (:audit_id, :user_id, 'case.created', 'case', :case_id)",
            ):
                _run(connection, sql, ids | {"hash": password_hash})
        yield ids
    finally:
        # At 0002 nothing is immutable, so the rows can go.
        command.downgrade(accepting_loss, "0002")
        with engine.begin() as connection:
            for sql in (
                "DELETE FROM audit_events WHERE id = :audit_id",
                "DELETE FROM approval_requests WHERE id = :approval_id",
                "DELETE FROM case_events WHERE case_id = :case_id",
                "DELETE FROM case_notes WHERE case_id = :case_id",
                "DELETE FROM cases WHERE id = :case_id",
                "DELETE FROM support_teams WHERE id = :team_id",
                "DELETE FROM orders WHERE id = :order_id",
                "DELETE FROM customers WHERE id = :customer_id",
                "DELETE FROM users WHERE id IN (:user_id, :manager_id)",
            ):
                _run(connection, sql, ids)
        command.upgrade(alembic_config, "head")


def test_0004_preserves_data_up_down_and_up_again(engine, alembic_config, rows):
    with engine.connect() as connection:
        before, schema_0003 = _snapshot(connection, rows), _schema(connection)
    assert all(before.values()), "every table should hold a row"

    command.upgrade(alembic_config, "0004")
    with engine.connect() as connection:
        assert _revision(connection) == "0004"
        assert _snapshot(connection, rows) == before
        schema_0004 = _schema(connection)
    assert schema_0004 != schema_0003

    command.downgrade(alembic_config, "0003")  # nothing to lose yet, so no flag is needed
    with engine.connect() as connection:
        assert _revision(connection) == "0003"
        assert _snapshot(connection, rows) == before
        assert _schema(connection) == schema_0003

    command.upgrade(alembic_config, "0004")
    with engine.connect() as connection:
        assert _snapshot(connection, rows) == before
        assert _schema(connection) == schema_0004


def test_upgrade_refuses_requests_it_would_have_to_guess_about(engine, alembic_config, rows):
    with engine.begin() as connection:
        _run(
            connection,
            "INSERT INTO approval_requests (id, order_id, case_id, action_type, action_payload, "
            "requested_by_user_id) VALUES (:approval_id, :order_id, :case_id, 'refund', '{}', "
            ":user_id)",
            rows,
        )
        before, schema = _snapshot(connection, rows), _schema(connection)

    with pytest.raises(RuntimeError, match=r"Refusing to upgrade to 0004: .* holds 1 row\(s\)"):
        command.upgrade(alembic_config, "0004")

    with engine.connect() as connection:
        assert _revision(connection) == "0003"
        assert _snapshot(connection, rows) == before
        assert _schema(connection) == schema
        kept = connection.scalar(text("SELECT count(*) FROM approval_requests"))
    assert kept == 1


@pytest.mark.parametrize("target", ["0003", "0002"])
def test_downgrade_refuses_to_destroy_approvals_unless_accepted(
    engine, alembic_config, accepting_loss, rows, caplog, capsys, target
):
    command.upgrade(alembic_config, "0004")
    with engine.begin() as connection:
        _run(connection, PENDING_REQUEST, rows)
        for sql in (
            "UPDATE cases SET status = 'waiting_for_approval' WHERE id = :case_id",
            "INSERT INTO case_events (case_id, event_type, visibility) VALUES "
            "(:case_id, 'approval_requested', 'internal')",
            "INSERT INTO simulated_refunds (idempotency_key, amount, currency) VALUES "
            "(:approval_id, 9.99, 'INR')",
        ):
            _run(connection, sql, rows)
        before = _snapshot(connection, rows)

    lost = "1 approval request(s), 1 approval entry(ies) in case history and 1 simulated refund(s)"
    with pytest.raises(RuntimeError) as refusal:
        command.downgrade(alembic_config, target)
    assert f"Refusing to downgrade 0004: {lost}" in str(refusal.value)
    assert "allow_history_loss=true downgrade 0003" in str(refusal.value)
    with engine.connect() as connection:
        assert _revision(connection) == "0004"
        assert _snapshot(connection, rows) == before
        assert connection.scalar(text("SELECT count(*) FROM approval_requests")) == 1

    with caplog.at_level(logging.WARNING):
        command.downgrade(accepting_loss, target)
    assert f"permanently destroys {lost}" in caplog.text
    assert f"permanently destroys {lost}" in capsys.readouterr().err
    with engine.connect() as connection:
        assert _revision(connection) == target
        assert connection.scalar(text("SELECT count(*) FROM approval_requests")) == 0
        # The case is not left waiting for an approval that no longer exists.
        status = connection.scalar(text("SELECT status FROM cases WHERE id = :case_id"), rows)
        assert status == "in_progress"
        events = connection.execute(
            text(
                "SELECT event_type, from_status, to_status FROM case_events "
                "WHERE case_id = :case_id ORDER BY seq"
            ),
            rows,
        ).all()
        assert [tuple(event) for event in events] == [
            ("status_changed", None, "escalated"),
            ("status_changed", "waiting_for_approval", "in_progress"),
        ]
        assert connection.scalar(text("SELECT count(*) FROM audit_events")) == 1
        if target == "0003":
            enabled = connection.scalar(
                text("SELECT tgenabled FROM pg_trigger WHERE tgname = 'case_events_immutable'")
            )
            assert enabled == "O", "case history must be immutable again"


def test_downgrade_warns_about_refunds_still_being_made(engine, alembic_config, rows):
    command.upgrade(alembic_config, "0004")
    with engine.begin() as connection:
        _run(connection, PENDING_REQUEST, rows)
        for sql in APPROVE_AND_START:
            _run(connection, sql, rows)
    with pytest.raises(RuntimeError, match=r"1 refund\(s\) still being made.*paid a second time"):
        command.downgrade(alembic_config, "0003")
    with engine.connect() as connection:
        assert _revision(connection) == "0004"
