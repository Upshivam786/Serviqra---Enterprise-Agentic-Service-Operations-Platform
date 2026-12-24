"""Migration 0002 keeps Phase 1 data intact in both directions.

Migrations cannot run inside the per-test rolled-back transaction, so this
test commits its own rows and removes them again however it ends.
"""

from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import text

PHASE_2_TABLES = {"support_teams", "support_team_members", "cases", "case_notes", "case_events"}

# Phase 1 rows, as JSON, without anything 0002 adds.
SNAPSHOT_QUERIES = {
    "users": "SELECT to_jsonb(t) FROM users t WHERE id = :user_id",
    "user_roles": "SELECT to_jsonb(t) FROM user_roles t WHERE user_id = :user_id",
    "customers": "SELECT to_jsonb(t) FROM customers t WHERE id = :customer_id",
    "orders": "SELECT to_jsonb(t) FROM orders t WHERE id = :order_id",
    "approval_requests": (
        "SELECT to_jsonb(t) - 'case_id' FROM approval_requests t WHERE id = :approval_id"
    ),
    "audit_events": "SELECT to_jsonb(t) FROM audit_events t WHERE id = :audit_id",
}


def _snapshot(connection, ids):
    return {
        table: connection.scalars(text(query), ids).all()
        for table, query in SNAPSHOT_QUERIES.items()
    }


def _schema(connection):
    tables = set(
        connection.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
    )
    has_sequence = connection.scalar(
        text("SELECT count(*) FROM pg_sequences WHERE sequencename = 'case_number_seq'")
    )
    has_case_id = connection.scalar(
        text(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'approval_requests' AND column_name = 'case_id'"
        )
    )
    has_unique = connection.scalar(
        text("SELECT count(*) FROM pg_constraint WHERE conname = 'uq_orders_id_customer_id'")
    )
    return tables, bool(has_sequence), bool(has_case_id), bool(has_unique)


@pytest.fixture
def phase_1_rows(engine, alembic_config, password_hash):
    """Phase 1 data written at revision 0001, removed afterwards."""
    ids = {
        "user_id": uuid4(),
        "manager_id": uuid4(),
        "customer_id": uuid4(),
        "order_id": uuid4(),
        "approval_id": uuid4(),
        "audit_id": uuid4(),
    }
    command.downgrade(alembic_config, "0001")
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO users (id, email, full_name, password_hash) VALUES "
                    "(:user_id, 'migration-customer@example.com', 'Migration Customer', :hash), "
                    "(:manager_id, 'migration-manager@example.com', 'Migration Manager', :hash)"
                ),
                ids | {"hash": password_hash},
            )
            connection.execute(
                text(
                    "INSERT INTO user_roles (user_id, role_id) "
                    "SELECT :user_id, id FROM roles WHERE name = 'customer'"
                ),
                ids,
            )
            connection.execute(
                text(
                    "INSERT INTO customers (id, user_id, name, email) VALUES "
                    "(:customer_id, :user_id, 'Migration Customer', 'migration@example.com')"
                ),
                ids,
            )
            connection.execute(
                text(
                    "INSERT INTO orders (id, order_number, customer_id, status, category, "
                    "amount, currency) VALUES (:order_id, 'MIG-0001', :customer_id, "
                    "'in_transit', 'Books', 12.34, 'INR')"
                ),
                ids,
            )
            connection.execute(
                text(
                    "INSERT INTO approval_requests (id, order_id, action_type, action_payload, "
                    "requested_by_user_id) VALUES (:approval_id, :order_id, 'refund', "
                    '\'{"amount": "12.34"}\', :user_id)'
                ),
                ids,
            )
            connection.execute(
                text(
                    "INSERT INTO audit_events (id, actor_user_id, action, entity_type, entity_id) "
                    "VALUES (:audit_id, :manager_id, 'order.viewed', 'order', :order_id)"
                ),
                ids,
            )
        yield ids
    finally:
        # Not to head yet: 0004 refuses approval requests from before it.
        command.upgrade(alembic_config, "0003")
        with engine.begin() as connection:
            for sql in (
                "DELETE FROM audit_events WHERE id = :audit_id",
                "DELETE FROM approval_requests WHERE id = :approval_id",
                "DELETE FROM orders WHERE id = :order_id",
                "DELETE FROM customers WHERE id = :customer_id",
                "DELETE FROM user_roles WHERE user_id IN (:user_id, :manager_id)",
                "DELETE FROM users WHERE id IN (:user_id, :manager_id)",
            ):
                connection.execute(text(sql), ids)
        command.upgrade(alembic_config, "head")


def test_0002_preserves_phase_1_data_up_and_down(engine, alembic_config, phase_1_rows):
    with engine.connect() as connection:
        before = _snapshot(connection, phase_1_rows)
        tables, has_sequence, has_case_id, has_unique = _schema(connection)
    assert all(before.values()), "every Phase 1 table should hold a row"
    assert not tables & PHASE_2_TABLES and not (has_sequence or has_case_id or has_unique)

    command.upgrade(alembic_config, "0002")
    with engine.connect() as connection:
        assert _snapshot(connection, phase_1_rows) == before
        tables, has_sequence, has_case_id, has_unique = _schema(connection)
        assert PHASE_2_TABLES <= tables and has_sequence and has_case_id and has_unique
        case_id = connection.scalar(
            text("SELECT case_id FROM approval_requests WHERE id = :approval_id"), phase_1_rows
        )
        assert case_id is None

    command.downgrade(alembic_config, "0001")
    with engine.connect() as connection:
        assert _snapshot(connection, phase_1_rows) == before
        tables, has_sequence, has_case_id, has_unique = _schema(connection)
        assert not tables & PHASE_2_TABLES and not (has_sequence or has_case_id or has_unique)
