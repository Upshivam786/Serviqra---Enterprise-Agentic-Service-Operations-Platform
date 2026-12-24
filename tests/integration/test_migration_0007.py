"""Migration 0007 keeps existing data and never destroys drafts silently."""

import logging

import psycopg
import pytest
from alembic import command
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.base import MIGRATIONS
from sqlalchemy import text

from tests.integration import test_migration_0004 as earlier
from tests.integration import test_migration_0005 as before_previous
from tests.integration import test_migration_0006 as previous
from tests.integration.test_migration_0004 import _revision, _run, _schema

accepting_loss, rows = earlier.accepting_loss, earlier.rows
at_0004, at_0005 = before_previous.at_0004, previous.at_0005
CHECKPOINTS = {"checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations"}
OURS = {"draft_runs", "drafts", "draft_citations", "draft_decisions", "model_calls"}
DRAFT = (
    "INSERT INTO draft_runs (id, case_id, requested_by_user_id, provider, model, prompt_version) "
    "VALUES (:event_id, :case_id, :user_id, 'fake', 'fake-1', 1)",
    "UPDATE draft_runs SET status = 'running', attempts = 1 WHERE id = :event_id",
    "INSERT INTO model_calls (run_id, step, provider, model, cost, started_at) VALUES "
    "(:event_id, 'classify', 'fake', 'fake-1', 0.001, now())",
    "UPDATE draft_runs SET status = 'ready', finished_at = now() WHERE id = :event_id",
    "INSERT INTO drafts (id, run_id, category, priority, case_version) VALUES "
    "(:event_id, :event_id, 'general_inquiry', 'low', 1)",
    "INSERT INTO draft_decisions (draft_id, part, outcome, decided_by_user_id) VALUES "
    "(:event_id, 'classification', 'accepted', :user_id)",
    "UPDATE customers SET is_sample = true WHERE id = :customer_id",
)
LOST = (
    "1 draft run(s) with their costs, 1 draft(s), 1 decision(s), "
    "and the mark of 1 synthetic customer(s)"
)


@pytest.fixture
def at_0006(engine, alembic_config, at_0005):
    """A row in every table of revision 0006."""
    command.upgrade(alembic_config, "0006")
    with engine.begin() as connection:
        for sql in previous.DOCUMENT:
            _run(connection, sql, at_0005)
    yield at_0005
    with engine.begin() as connection:
        if _revision(connection) == "0007":
            connection.execute(text("TRUNCATE draft_runs CASCADE"))
            connection.execute(text("UPDATE customers SET is_sample = false"))
    command.downgrade(alembic_config, "0006")  # `at_0005` removes the documents there


def everything(connection, ids):
    """Every row of 0006. The new column is looked at separately."""
    (snapshot, requests), calls = previous.everything(connection, ids)
    for customer in snapshot["customers"]:
        customer.pop("is_sample", None)
    documents = [
        connection.scalars(text(f"SELECT to_jsonb(t) FROM {table} t")).all()  # noqa: S608
        for table in sorted(previous.TABLES)
    ]
    return snapshot, requests, calls, documents


def test_0007_preserves_data_up_down_and_up_again(engine, alembic_config, at_0006):
    with engine.connect() as connection:
        before, schema_0006 = everything(connection, at_0006), _schema(connection)
        tables_0006 = previous.tables(connection)
    assert all(before[0].values()) and before[1] and before[2] and all(before[3])

    command.upgrade(alembic_config, "0007")
    with engine.connect() as connection:
        assert everything(connection, at_0006) == before
        assert previous.tables(connection) - tables_0006 == OURS | CHECKPOINTS
        # No existing customer becomes a sample by itself.
        assert connection.scalars(text("SELECT DISTINCT is_sample FROM customers")).all() == [False]
        schema_0007 = _schema(connection)

    command.downgrade(alembic_config, "0006")  # nothing to lose, so no flag is needed
    with engine.connect() as connection:
        assert everything(connection, at_0006) == before
        assert _schema(connection) == schema_0006

    command.upgrade(alembic_config, "0007")
    with engine.connect() as connection:
        assert everything(connection, at_0006) == before
        assert _schema(connection) == schema_0007


def test_downgrade_refuses_to_destroy_drafts_unless_accepted(
    engine, alembic_config, accepting_loss, at_0006, caplog, capsys
):
    command.upgrade(alembic_config, "0007")
    with engine.begin() as connection:
        for sql in DRAFT:
            _run(connection, sql, at_0006)
        before = everything(connection, at_0006)
    with pytest.raises(RuntimeError) as refusal:
        command.downgrade(alembic_config, "0006")
    assert f"Refusing to downgrade 0007: this destroys {LOST}" in str(refusal.value)
    assert "allow_history_loss=true downgrade 0006" in str(refusal.value)
    with engine.connect() as connection:
        assert _revision(connection) == "0007"
        assert connection.scalar(text("SELECT count(*) FROM draft_decisions")) == 1

    with caplog.at_level(logging.WARNING):
        command.downgrade(accepting_loss, "0006")
    assert f"permanently destroys {LOST}" in caplog.text
    assert f"permanently destroys {LOST}" in capsys.readouterr().err
    with engine.connect() as connection:
        assert not previous.tables(connection) & (OURS | CHECKPOINTS)
        assert everything(connection, at_0006) == before


def test_marked_customers_alone_are_a_loss_too(engine, alembic_config, at_0006):
    command.upgrade(alembic_config, "0007")
    with engine.begin() as connection:
        _run(connection, DRAFT[-1], at_0006)
    with pytest.raises(RuntimeError, match="0 draft run.* mark of 1 synthetic customer"):
        command.downgrade(alembic_config, "0006")


def test_the_checkpoint_tables_are_those_langgraph_expects(engine):
    """An update of LangGraph that changes its tables needs a migration of ours."""
    columns = text(
        "SELECT table_name, column_name, data_type, is_nullable, column_default FROM "
        "information_schema.columns WHERE table_schema = :schema AND table_name = ANY(:tables)"
    )
    keys = text(
        "SELECT conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE contype = 'p' AND connamespace = CAST(:schema AS regnamespace) "
        "AND conrelid::regclass::text LIKE '%checkpoint%'"
    )

    def described(connection, schema):
        values = {"schema": schema, "tables": sorted(CHECKPOINTS)}
        found = connection.execute(keys, {"schema": schema}).all()
        return (
            set(connection.execute(columns, values).all()),
            {(table.removeprefix(f"{schema}."), key) for table, key in found},
        )

    url = engine.url.render_as_string(hide_password=False).replace("+psycopg", "")
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA langgraph_own"))
    try:
        with (
            psycopg.connect(url, autocommit=True, options="-c search_path=langgraph_own") as own,
            engine.connect() as connection,
        ):
            saver = PostgresSaver(own)
            saver.setup()
            assert described(connection, "langgraph_own") == described(connection, "public")
            applied = connection.scalars(text("SELECT v FROM checkpoint_migrations ORDER BY v"))
            assert applied.all() == list(range(len(MIGRATIONS)))
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA langgraph_own CASCADE"))
