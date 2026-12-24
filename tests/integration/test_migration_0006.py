"""Migration 0006 keeps existing data and never destroys documents silently."""

import logging

import pytest
from alembic import command
from sqlalchemy import text

from tests.integration import test_migration_0004 as earlier
from tests.integration import test_migration_0005 as previous
from tests.integration.test_migration_0004 import _revision, _run, _schema

accepting_loss, rows, at_0004 = earlier.accepting_loss, earlier.rows, previous.at_0004
TABLES = {
    "documents",
    "document_roles",
    "document_versions",
    "document_chunks",
    "search_indexes",
    "chunk_embeddings",
    "version_indexing",
}
DOCUMENT = (
    "INSERT INTO documents (id, title, readers, created_by_user_id) VALUES "
    "(:event_id, 'Returns', 'roles', :user_id)",
    "INSERT INTO document_roles (document_id, role) VALUES (:event_id, 'manager')",
    "INSERT INTO document_versions (id, document_id, number, media_type, size_bytes, sha256, "
    "content, uploaded_by_user_id) VALUES (:case_id, :event_id, 1, 'text/plain', 2, "
    "repeat('a', 64), 'ab', :user_id)",
    "INSERT INTO document_chunks (id, version_id, position, section, start_offset, end_offset, "
    "text) VALUES (:order_id, :case_id, 0, 'Document', 0, 2, 'ab')",
    "INSERT INTO search_indexes (id, provider, model, dimensions, splitter_version, min_score, "
    "state) VALUES (:team_id, 'fake', 'words', 2, 1, 0.1, 'active')",
    "INSERT INTO chunk_embeddings (chunk_id, index_id, vector) VALUES "
    "(:order_id, :team_id, '{0.6,0.8}')",
    "INSERT INTO version_indexing (version_id, index_id) VALUES (:case_id, :team_id)",
)
LOST = (
    "1 document(s) with 1 uploaded file(s), their text and their embeddings, of which 0 published"
)


@pytest.fixture
def at_0005(engine, alembic_config, at_0004):
    """A row in every table of revision 0005."""
    command.upgrade(alembic_config, "0005")
    with engine.begin() as connection:
        _run(connection, previous.SAVED_CALL, at_0004)
    yield at_0004
    with engine.begin() as connection:
        if _revision(connection) == "0006":
            connection.execute(text("TRUNCATE documents, search_indexes CASCADE"))
    command.downgrade(alembic_config, "0005")  # `at_0004` removes the saved call there


def everything(connection, ids):
    calls = connection.execute(text("SELECT to_jsonb(t) FROM tool_calls t")).scalars().all()
    return previous.everything(connection, ids), calls


def tables(connection):
    names = connection.scalars(text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'"))
    return set(names)


def test_0006_preserves_data_up_down_and_up_again(engine, alembic_config, at_0005):
    with engine.connect() as connection:
        before, schema_0005 = everything(connection, at_0005), _schema(connection)
        tables_0005 = tables(connection)
    assert before[1] and all(before[0][0].values())

    command.upgrade(alembic_config, "0006")
    with engine.connect() as connection:
        assert _revision(connection) == "0006"
        assert everything(connection, at_0005) == before
        assert tables(connection) - tables_0005 == TABLES
        schema_0006 = _schema(connection)

    command.downgrade(alembic_config, "0005")  # nothing to lose, so no flag is needed
    with engine.connect() as connection:
        assert everything(connection, at_0005) == before
        assert _schema(connection) == schema_0005

    command.upgrade(alembic_config, "0006")
    with engine.connect() as connection:
        assert everything(connection, at_0005) == before
        assert _schema(connection) == schema_0006


def test_downgrade_refuses_to_destroy_documents_unless_accepted(
    engine, alembic_config, accepting_loss, at_0005, caplog, capsys
):
    command.upgrade(alembic_config, "0006")
    with engine.begin() as connection:
        for sql in DOCUMENT:
            _run(connection, sql, at_0005)
        before = everything(connection, at_0005)
    with pytest.raises(RuntimeError) as refusal:
        command.downgrade(alembic_config, "0005")
    assert f"Refusing to downgrade 0006: this destroys {LOST}" in str(refusal.value)
    assert "allow_history_loss=true downgrade 0005" in str(refusal.value)
    with engine.connect() as connection:
        assert _revision(connection) == "0006"
        for table in TABLES:
            count = f"SELECT count(*) FROM {table}"  # noqa: S608 (fixed names)
            assert connection.scalar(text(count)) == 1

    with caplog.at_level(logging.WARNING):
        command.downgrade(accepting_loss, "0005")
    assert f"permanently destroys {LOST}" in caplog.text
    assert f"permanently destroys {LOST}" in capsys.readouterr().err
    with engine.connect() as connection:
        assert _revision(connection) == "0005"
        assert not tables(connection) & TABLES
        assert everything(connection, at_0005) == before
