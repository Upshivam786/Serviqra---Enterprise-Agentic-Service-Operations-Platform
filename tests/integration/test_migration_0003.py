"""Migration 0003 keeps existing data and never loses case history silently.

Migrations cannot run inside the per-test rolled-back transaction, so these
tests commit their own rows at revision 0002 and remove them again, at 0002,
however they end.
"""

import logging
from argparse import Namespace
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

# Rows as JSON, without the columns 0003 replaces or adds.
SNAPSHOT_QUERIES = {
    "users": "SELECT to_jsonb(t) FROM users t WHERE id = :user_id",
    "customers": "SELECT to_jsonb(t) FROM customers t WHERE id = :customer_id",
    "orders": "SELECT to_jsonb(t) FROM orders t WHERE id = :order_id",
    "support_teams": "SELECT to_jsonb(t) FROM support_teams t WHERE id = :team_id",
    "cases": (
        "SELECT to_jsonb(t) - 'resolution_summary' - 'resolution_content_id' "
        "- 'resolution_content_kind' FROM cases t WHERE id = :case_id"
    ),
    "case_notes": "SELECT to_jsonb(t) FROM case_notes t WHERE case_id = :case_id ORDER BY seq",
    "case_events": "SELECT to_jsonb(t) FROM case_events t WHERE case_id = :case_id ORDER BY seq",
    "approval_requests": "SELECT to_jsonb(t) FROM approval_requests t WHERE id = :approval_id",
    "audit_events": "SELECT to_jsonb(t) FROM audit_events t WHERE id = :audit_id",
}


def _snapshot(connection, ids):
    return {
        table: connection.scalars(text(query), ids).all()
        for table, query in SNAPSHOT_QUERIES.items()
    }


def _revision(connection):
    return connection.scalar(text("SELECT version_num FROM alembic_version"))


def _columns(connection, table):
    return set(
        connection.scalars(
            text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"),
            {"t": table},
        )
    )


def _has_table(connection, table):
    return connection.scalar(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": table})


@pytest.fixture
def accepting_loss(settings):
    """The same configuration, run as `alembic -x allow_history_loss=true`."""
    config = Config(Path(__file__).parents[2] / "alembic.ini")
    config.attributes["settings"] = settings
    config.cmd_opts = Namespace(x=["allow_history_loss=true"])
    return config


@pytest.fixture
def rows(engine, alembic_config, accepting_loss, password_hash):
    """Phase 1 and 0002 rows committed at revision 0002, removed afterwards."""
    ids = {name: uuid4() for name in ("user_id", "customer_id", "order_id", "team_id")}
    ids |= {"case_id": uuid4(), "approval_id": uuid4(), "audit_id": uuid4()}
    command.downgrade(alembic_config, "0002")
    try:
        with engine.begin() as connection:
            for sql in (
                "INSERT INTO users (id, email, full_name, password_hash) VALUES "
                "(:user_id, 'migration3@example.com', 'Migration Three', :hash)",
                "INSERT INTO customers (id, user_id, name, email) VALUES "
                "(:customer_id, :user_id, 'Migration Three', 'm3@example.com')",
                "INSERT INTO orders (id, order_number, customer_id, status, category, amount, "
                "currency) VALUES (:order_id, 'MIG-0003', :customer_id, 'in_transit', 'Books', "
                "9.99, 'INR')",
                "INSERT INTO support_teams (id, name) VALUES (:team_id, 'Migration team')",
                "INSERT INTO cases (id, customer_id, order_id, created_by_user_id, team_id, "
                "subject, description, category, status) VALUES (:case_id, :customer_id, "
                ":order_id, :user_id, :team_id, 'Damaged book', 'Cover torn', "
                "'orders_delivery', 'in_progress')",
                "INSERT INTO case_notes (case_id, author_user_id, visibility, body) VALUES "
                "(:case_id, :user_id, 'customer', 'Photo attached')",
                "INSERT INTO case_events (case_id, actor_user_id, event_type, visibility, "
                "to_status, details) VALUES (:case_id, :user_id, 'created', 'customer', 'open', "
                '\'{"order_id": "x"}\')',
                "INSERT INTO approval_requests (id, order_id, case_id, action_type, "
                "action_payload, requested_by_user_id) VALUES (:approval_id, :order_id, "
                ":case_id, 'refund', '{}', :user_id)",
                "INSERT INTO audit_events (id, actor_user_id, action, entity_type, entity_id) "
                "VALUES (:audit_id, :user_id, 'case.created', 'case', :case_id)",
            ):
                connection.execute(text(sql), ids | {"hash": password_hash})
        yield ids
    finally:
        # Back at 0002 there are no immutability triggers, so the rows can go.
        command.downgrade(accepting_loss, "0002")
        with engine.begin() as connection:
            for sql in (
                "DELETE FROM audit_events WHERE id = :audit_id",
                "DELETE FROM approval_requests WHERE id = :approval_id",
                "DELETE FROM case_events WHERE case_id = :case_id",
                "DELETE FROM case_notes WHERE case_id = :case_id",
                "DELETE FROM cases WHERE customer_id = :customer_id",
                "DELETE FROM support_teams WHERE id = :team_id",
                "DELETE FROM orders WHERE id = :order_id",
                "DELETE FROM customers WHERE id = :customer_id",
                "DELETE FROM users WHERE id = :user_id",
            ):
                connection.execute(text(sql), ids)
        command.upgrade(alembic_config, "head")


def _add_event(connection, ids, event_type, to_status, visibility="customer"):
    return connection.scalar(
        text(
            "INSERT INTO case_events (case_id, event_type, visibility, to_status) "
            "VALUES (:case_id, :event_type, :visibility, :to_status) RETURNING id"
        ),
        ids | {"event_type": event_type, "visibility": visibility, "to_status": to_status},
    )


def _add_content(connection, ids, event_id, event_type, to_status, kind, body):
    visibility = "customer" if kind == "resolution_summary" else "internal"
    return connection.scalar(
        text(
            "INSERT INTO case_event_content (event_id, case_id, event_type, to_status, kind, "
            "visibility, body) VALUES (:event_id, :case_id, :event_type, :to_status, :kind, "
            ":visibility, :body) RETURNING id"
        ),
        ids
        | {
            "event_id": event_id,
            "event_type": event_type,
            "to_status": to_status,
            "kind": kind,
            "visibility": visibility,
            "body": body,
        },
    )


def _resolve(connection, ids, body):
    event_id = _add_event(connection, ids, "status_changed", "resolved")
    content_id = _add_content(
        connection, ids, event_id, "status_changed", "resolved", "resolution_summary", body
    )
    connection.execute(
        text(
            "UPDATE cases SET status = 'resolved', resolved_at = now(), "
            "resolution_content_id = :content_id, resolution_content_kind = 'resolution_summary' "
            "WHERE id = :case_id"
        ),
        ids | {"content_id": content_id},
    )


def _reopen_with_reason(connection, ids, reason):
    event_id = _add_event(connection, ids, "reopened", "in_progress")
    _add_content(connection, ids, event_id, "reopened", "in_progress", "reopen_reason", reason)
    connection.execute(
        text(
            "UPDATE cases SET status = 'in_progress', resolved_at = NULL, closed_at = NULL, "
            "resolution_content_id = NULL, resolution_content_kind = NULL WHERE id = :case_id"
        ),
        ids,
    )


def test_0003_preserves_data_up_and_down(engine, alembic_config, rows):
    with engine.connect() as connection:
        before = _snapshot(connection, rows)
    assert all(before.values()), "every table should hold a row"

    command.upgrade(alembic_config, "0003")
    with engine.connect() as connection:
        assert _revision(connection) == "0003"
        assert _snapshot(connection, rows) == before
        assert "resolution_summary" not in _columns(connection, "cases")

    # Nothing to lose yet, so no flag is needed.
    command.downgrade(alembic_config, "0002")
    with engine.connect() as connection:
        assert _revision(connection) == "0002"
        assert _snapshot(connection, rows) == before
        assert not _has_table(connection, "case_event_content")
        assert "resolution_content_id" not in _columns(connection, "cases")


@pytest.mark.parametrize(
    "case_change",
    [
        "UPDATE cases SET status = 'resolved', resolved_at = now(), "
        "resolution_summary = 'Refunded' WHERE id = :case_id",
        "UPDATE cases SET status = 'closed', resolved_at = now(), closed_at = now(), "
        "resolution_summary = 'Refunded' WHERE id = :case_id",
        # Text with no place to go: a summary left on a case that is not resolved.
        "UPDATE cases SET resolution_summary = 'Draft answer' WHERE id = :case_id",
    ],
)
def test_upgrade_refuses_cases_with_a_summary_it_cannot_place(
    engine, alembic_config, rows, case_change
):
    with engine.begin() as connection:
        connection.execute(text(case_change), rows)
        before = _snapshot(connection, rows)

    with pytest.raises(RuntimeError, match=r"Refusing to upgrade to 0003: 1 case\(s\)"):
        command.upgrade(alembic_config, "0003")

    with engine.connect() as connection:
        assert _revision(connection) == "0002"
        assert _snapshot(connection, rows) == before
        assert "resolution_summary" in _columns(connection, "cases")


def test_downgrade_keeps_the_current_summary_without_a_flag(engine, alembic_config, rows):
    command.upgrade(alembic_config, "0003")
    with engine.begin() as connection:
        _resolve(connection, rows, "Replacement shipped")

    command.downgrade(alembic_config, "0002")
    with engine.connect() as connection:
        assert _revision(connection) == "0002"
        status, summary = connection.execute(
            text("SELECT status, resolution_summary FROM cases WHERE id = :case_id"), rows
        ).one()
    assert (status, summary) == ("resolved", "Replacement shipped")


def test_downgrade_refuses_to_lose_history_unless_accepted(
    engine, alembic_config, accepting_loss, rows, caplog, capsys
):
    command.upgrade(alembic_config, "0003")
    with engine.begin() as connection:
        event_id = _add_event(connection, rows, "status_changed", "escalated", "customer")
        _add_content(
            connection, rows, event_id, "status_changed", "escalated", "escalation_reason", "Why"
        )
        _resolve(connection, rows, "First answer")
        connection.execute(
            text("UPDATE cases SET status = 'closed', closed_at = now() WHERE id = :case_id"),
            rows,
        )
        _reopen_with_reason(connection, rows, "Customer wrote back")
        _resolve(connection, rows, "Second answer")
    with engine.connect() as connection:
        before = _snapshot(connection, rows)
        content_count = connection.scalar(text("SELECT count(*) FROM case_event_content"))
    assert content_count == 4

    expected = (
        r"Refusing to downgrade 0003: 2 escalation/reopening reason\(s\) and "
        r"1 earlier resolution summary\(ies\)"
    )
    with pytest.raises(RuntimeError, match=expected):
        command.downgrade(alembic_config, "0002")
    with engine.connect() as connection:
        assert _revision(connection) == "0003"
        assert _snapshot(connection, rows) == before
        assert connection.scalar(text("SELECT count(*) FROM case_event_content")) == 4

    with caplog.at_level(logging.WARNING):
        command.downgrade(accepting_loss, "0002")
    lost = "permanently destroys 2 escalation/reopening reason(s)"
    assert lost in caplog.text
    assert lost in capsys.readouterr().err
    with engine.connect() as connection:
        assert _revision(connection) == "0002"
        summary = connection.scalar(
            text("SELECT resolution_summary FROM cases WHERE id = :case_id"), rows
        )
        after = _snapshot(connection, rows)
    assert summary == "Second answer"
    # Every other row survives, including all the case events.
    assert after == before
