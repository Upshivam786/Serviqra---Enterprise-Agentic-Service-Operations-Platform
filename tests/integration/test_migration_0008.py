"""Migration 0008 keeps existing drafts and never destroys refund runs silently."""

import logging

import pytest
from alembic import command
from sqlalchemy import text

from tests.integration import test_migration_0004 as earlier
from tests.integration import test_migration_0005 as in_0005
from tests.integration import test_migration_0006 as in_0006
from tests.integration import test_migration_0007 as previous
from tests.integration.test_migration_0004 import _revision, _run, _schema

accepting_loss, rows = earlier.accepting_loss, earlier.rows
at_0004, at_0005, at_0006 = in_0005.at_0004, in_0006.at_0005, previous.at_0006
NEW_COLUMNS = {"kind", "approval_request_id", "stopped_by_user_id"}
UNFINISHED = (
    "INSERT INTO draft_runs (case_id, requested_by_user_id, provider, model, prompt_version) "
    "VALUES (:case_id, :user_id, 'fake', 'fake-1', 1)"
)
REFUND = (
    "INSERT INTO draft_runs (id, case_id, requested_by_user_id, provider, model, prompt_version, "
    "kind) VALUES (:case_id, :case_id, :user_id, 'fake', 'fake-1', 1, 'refund')",
    "UPDATE draft_runs SET status = 'running', attempts = 1 WHERE kind = 'refund'",
    "INSERT INTO model_calls (run_id, step, provider, model, cost, started_at) VALUES "
    "(:case_id, 'understand', 'fake', 'fake-1', 0.001, now())",
    "INSERT INTO checkpoints (thread_id, checkpoint_id, checkpoint) VALUES "
    "(CAST(:case_id AS text), 'x', '{}')",
    "UPDATE draft_runs SET status = 'ready', finished_at = now() WHERE kind = 'refund'",
    "INSERT INTO drafts (id, run_id, reply, case_version) VALUES (:case_id, :case_id, 'Made', 1)",
    "INSERT INTO draft_decisions (draft_id, part, outcome, reason, decided_by_user_id) VALUES "
    "(:case_id, 'reply', 'rejected', 'not_needed', :user_id)",
    "INSERT INTO case_memory (case_id, customer_id, category, solution, closed_at) VALUES "
    "(:case_id, :customer_id, 'refunds_returns', 'Refunded', now())",
)
LOST = "1 refund run(s) with their drafts, decisions and costs, and 1 memory entry(s)"


@pytest.fixture
def at_0007(engine, alembic_config, at_0006):
    """A row in every table of revision 0007, and a second run that is not finished."""
    command.upgrade(alembic_config, "0007")
    with engine.begin() as connection:
        for sql in (*previous.DRAFT, UNFINISHED):
            _run(connection, sql, at_0006)
    yield at_0006
    with engine.begin() as connection:
        if _revision(connection) == "0008":
            connection.execute(text("TRUNCATE draft_runs, case_memory CASCADE"))
    command.downgrade(alembic_config, "0007")  # `at_0006` removes the drafts there


def everything(connection, ids):
    """Every row of 0007. The new columns are looked at separately."""
    found = [previous.everything(connection, ids)]
    for table in sorted(previous.OURS):
        saved = connection.scalars(
            text(f"SELECT to_jsonb(t) FROM {table} t ORDER BY id")  # noqa: S608
        ).all()
        found.append([{k: v for k, v in row.items() if k not in NEW_COLUMNS} for row in saved])
    return found


def test_0008_preserves_data_up_down_and_up_again(engine, alembic_config, at_0007):
    with engine.connect() as connection:
        before, schema_0007 = everything(connection, at_0007), _schema(connection)
        tables_0007 = in_0006.tables(connection)
    assert len(before[sorted(previous.OURS).index("draft_runs") + 1]) == 2

    command.upgrade(alembic_config, "0008")
    with engine.connect() as connection:
        assert everything(connection, at_0007) == before
        assert in_0006.tables(connection) - tables_0007 == {"case_memory"}
        # What was there is a draft, and asked for nothing.
        new = "SELECT DISTINCT kind, approval_request_id, stopped_by_user_id FROM draft_runs"
        assert connection.execute(text(new)).all() == [("draft", None, None)]
        schema_0008 = _schema(connection)

    command.downgrade(alembic_config, "0007")  # nothing to lose, so no flag is needed
    with engine.connect() as connection:
        assert everything(connection, at_0007) == before
        assert _schema(connection) == schema_0007

    command.upgrade(alembic_config, "0008")
    with engine.connect() as connection:
        assert everything(connection, at_0007) == before
        assert _schema(connection) == schema_0008


def test_downgrade_refuses_to_destroy_refund_runs_unless_accepted(
    engine, alembic_config, accepting_loss, at_0007, caplog, capsys
):
    finish = "UPDATE draft_runs SET status = 'failed', failure_code = 'x', finished_at = now() "
    with engine.begin() as connection:
        connection.execute(text(finish + "WHERE status = 'queued'"))
        before = everything(connection, at_0007)
    command.upgrade(alembic_config, "0008")
    with engine.begin() as connection:
        for sql in REFUND:
            _run(connection, sql, at_0007)
    with pytest.raises(RuntimeError) as refusal:
        command.downgrade(alembic_config, "0007")
    assert f"Refusing to downgrade 0008: this destroys {LOST}" in str(refusal.value)
    assert "allow_history_loss=true downgrade 0007" in str(refusal.value)
    with engine.connect() as connection:
        assert _revision(connection) == "0008"
        assert connection.scalar(text("SELECT count(*) FROM case_memory")) == 1

    with caplog.at_level(logging.WARNING):
        command.downgrade(accepting_loss, "0007")
    assert f"permanently destroys {LOST}" in caplog.text + capsys.readouterr().err
    with engine.begin() as connection:
        assert everything(connection, at_0007) == before  # the drafts of 0007 are all there
        assert connection.scalar(text("SELECT count(*) FROM checkpoints")) == 0
        # And they are guarded again.
        with pytest.raises(Exception, match="cannot be deleted"), connection.begin_nested():
            connection.execute(text("DELETE FROM draft_runs"))
