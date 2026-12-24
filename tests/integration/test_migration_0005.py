"""Migration 0005 keeps existing data and never destroys saved tool calls silently."""

import logging

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text

from app.models import Base
from tests.integration import test_migration_0004 as earlier
from tests.integration.test_migration_0004 import _revision, _run, _schema, _snapshot

accepting_loss, rows = earlier.accepting_loss, earlier.rows
SAVED_CALL = (
    "INSERT INTO tool_calls (user_id, request_id, input_hash, result) VALUES "
    "(:user_id, :case_id, repeat('a', 64), jsonb_build_object('version', 2))"
)
LOST = "1 saved tool call(s), after which a repeated call would be applied a second time"


@pytest.fixture
def at_0004(engine, alembic_config, rows):
    """A row in every table of revision 0004, including an approval request."""
    command.upgrade(alembic_config, "0004")
    with engine.begin() as connection:
        _run(connection, earlier.PENDING_REQUEST, rows)
    yield rows
    with engine.begin() as connection:  # `rows` downgrades further and removes the rest
        if _revision(connection) == "0005":
            connection.execute(text("DELETE FROM tool_calls"))


def everything(connection, ids):
    request = "SELECT to_jsonb(t) FROM approval_requests t WHERE id = :approval_id"
    return _snapshot(connection, ids), _run(connection, request, ids).scalars().all()


def test_0005_preserves_data_up_down_and_up_again(engine, alembic_config, at_0004):
    with engine.connect() as connection:
        before, schema_0004 = everything(connection, at_0004), _schema(connection)
    assert all(before[0].values()) and before[1]

    command.upgrade(alembic_config, "0005")
    with engine.connect() as connection:
        assert _revision(connection) == "0005"
        assert everything(connection, at_0004) == before
        schema_0005 = _schema(connection)
    assert schema_0005 != schema_0004

    command.downgrade(alembic_config, "0004")  # nothing to lose, so no flag is needed
    with engine.connect() as connection:
        assert everything(connection, at_0004) == before
        assert _schema(connection) == schema_0004

    command.upgrade(alembic_config, "0005")
    with engine.connect() as connection:
        assert everything(connection, at_0004) == before
        assert _schema(connection) == schema_0005


def test_downgrade_refuses_to_destroy_calls_unless_accepted(
    engine, alembic_config, accepting_loss, at_0004, caplog, capsys
):
    command.upgrade(alembic_config, "0005")
    with engine.begin() as connection:
        _run(connection, SAVED_CALL, at_0004)
        before = everything(connection, at_0004)
    with pytest.raises(RuntimeError) as refusal:
        command.downgrade(alembic_config, "0004")
    assert f"Refusing to downgrade 0005: this destroys {LOST}" in str(refusal.value)
    assert "allow_history_loss=true downgrade 0004" in str(refusal.value)
    with engine.connect() as connection:
        assert _revision(connection) == "0005"
        assert connection.scalar(text("SELECT count(*) FROM tool_calls")) == 1

    with caplog.at_level(logging.WARNING):
        command.downgrade(accepting_loss, "0004")
    assert f"permanently destroys {LOST}" in caplog.text
    assert f"permanently destroys {LOST}" in capsys.readouterr().err
    with engine.connect() as connection:
        assert _revision(connection) == "0004"
        assert everything(connection, at_0004) == before


def test_the_models_match_the_migrated_schema(engine):
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_server_default": False})
        assert compare_metadata(context, Base.metadata) == []
