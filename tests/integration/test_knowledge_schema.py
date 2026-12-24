"""What the database itself refuses for documents, whatever the code does (migration 0006)."""

from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError

from app.models import (
    ChunkEmbedding,
    Document,
    DocumentChunk,
    DocumentReaders,
    DocumentRole,
    DocumentVersion,
    IndexState,
    MediaType,
    RoleName,
    SearchIndex,
    VersionIndexing,
    VersionStatus,
)

V = VersionStatus
FINAL = {V.FAILED, V.REPLACED, V.DISCARDED, V.REMOVED}
ALLOWED = {
    V.UPLOADED: {V.FAILED, V.IN_REVIEW, V.DISCARDED, V.REMOVED},
    V.IN_REVIEW: {V.INDEXING, V.DISCARDED, V.REMOVED},
    V.INDEXING: {V.PUBLISHED, V.DISCARDED, V.REMOVED},
    V.PUBLISHED: {V.REPLACED, V.REMOVED},
}
PATHS = {
    V.UPLOADED: [],
    V.FAILED: [V.FAILED],
    V.IN_REVIEW: [V.IN_REVIEW],
    V.INDEXING: [V.IN_REVIEW, V.INDEXING],
    V.PUBLISHED: [V.IN_REVIEW, V.INDEXING, V.PUBLISHED],
    V.REPLACED: [V.IN_REVIEW, V.INDEXING, V.PUBLISHED, V.REPLACED],
    V.DISCARDED: [V.DISCARDED],
    V.REMOVED: [V.REMOVED],
}


def make_document(session, user, title="Returns", readers=DocumentReaders.EVERYONE, roles=(), **kw):
    document = Document(
        title=title,
        readers=readers,
        created_by_user_id=user.id,
        reader_roles=[DocumentRole(role=role) for role in roles],
        **kw,
    )
    session.add(document)
    session.flush()
    return document


def move(session, version, status):
    """One step, with everything that this step also sets."""
    version.status = status
    if status is V.IN_REVIEW:
        version.extracted_text = "Some text"
    elif status is V.INDEXING:
        version.approved_by_user_id = version.uploaded_by_user_id
        version.approved_at = datetime.now(UTC)
    elif status is V.FAILED:
        version.failure_code = "file_unreadable"
    session.flush()


def make_version(session, document, user, status=V.UPLOADED, number=1, content=b"Some text"):
    version = DocumentVersion(
        document_id=document.id,
        number=number,
        media_type=MediaType.TEXT,
        size_bytes=len(content),
        sha256=sha256(content).hexdigest(),
        content=content,
        uploaded_by_user_id=user.id,
    )
    session.add(version)
    session.flush()
    for step in PATHS[status]:
        move(session, version, step)
    return version


@pytest.fixture
def admin(make_user):
    return make_user(RoleName.ADMINISTRATOR)


@pytest.fixture
def document(session, admin):
    return make_document(session, admin)


def refused(session, sql, message, **values):
    with pytest.raises(IntegrityError, match=message), session.begin_nested():
        session.execute(text(sql), values)


@pytest.mark.parametrize("old", V)
@pytest.mark.parametrize("new", V)
def test_only_the_approved_state_changes(session, document, admin, old, new):
    version = make_version(session, document, admin, old)
    if old is new:
        return
    if new in ALLOWED.get(old, set()):
        move(session, version, new)
        assert session.scalar(select(DocumentVersion.status)) is new
    else:
        with pytest.raises(IntegrityError):
            move(session, version, new)


@pytest.mark.parametrize("status", V)
@pytest.mark.parametrize(
    "change",
    [
        "content = 'other', size_bytes = 5",
        "sha256 = repeat('b', 64)",
        "media_type = 'application/pdf'",
        "number = 9",
        "created_at = now() - interval '1 year'",
    ],
)
def test_an_uploaded_file_never_changes(session, document, admin, status, change):
    version = make_version(session, document, admin, status)
    sql = f"UPDATE document_versions SET {change} WHERE id = :id"  # noqa: S608 (fixed text)
    refused(session, sql, "cannot change", id=version.id)


@pytest.mark.parametrize("status", [V.IN_REVIEW, V.INDEXING, V.PUBLISHED])
def test_what_was_reviewed_never_changes(session, document, admin, status):
    version = make_version(session, document, admin, status)
    for change in (
        "extracted_text = 'Other'",
        "pages_without_text = '{1}'",
        "pages_with_notes = '{1}'",
    ):
        sql = f"UPDATE document_versions SET {change} WHERE id = :id"  # noqa: S608 (fixed text)
        refused(session, sql, "text of a document version cannot change", id=version.id)
    chunk = (
        "INSERT INTO document_chunks (version_id, position, section, start_offset, end_offset, "
        "text) VALUES (:id, 0, 'Document', 0, 4, 'Some')"
    )
    refused(session, chunk, "saved before the review", id=version.id)


def test_passages_never_change(session, document, admin):
    version = make_version(session, document, admin)
    chunk = DocumentChunk(
        version_id=version.id,
        position=0,
        section="Document",
        start_offset=0,
        end_offset=4,
        text="Some",
    )
    session.add(chunk)
    session.flush()
    refused(session, "UPDATE document_chunks SET text = 'Other'", "passages cannot change")
    refused(session, "DELETE FROM document_chunks", "passages cannot change")


def test_nothing_can_be_deleted(session, document, admin):
    make_version(session, document, admin)
    refused(session, "DELETE FROM document_versions", "cannot be deleted")
    refused(session, "DELETE FROM documents", "cannot be deleted")


def test_only_the_uploader_can_be_the_approver(session, document, admin, make_user):  # D42
    version = make_version(session, document, admin, V.IN_REVIEW)
    other = make_user(RoleName.ADMINISTRATOR, email="other@example.com")
    approve = (
        "UPDATE document_versions SET status = 'indexing', approved_by_user_id = {who}, "
        "approved_at = {when} WHERE id = :id"
    )
    values = {"id": version.id, "other": other.id}
    refused(session, approve.format(who=":other", when="now()"), "by_the_uploader", **values)
    values.pop("other")
    refused(session, approve.format(who="NULL", when="NULL"), "approval_matches_status", **values)
    refused(
        session,
        approve.format(who="uploaded_by_user_id", when="NULL"),
        "approval_complete",
        **values,
    )


@pytest.mark.parametrize("status", [V.UPLOADED, V.IN_REVIEW, V.INDEXING])
def test_one_version_in_progress(session, document, admin, status):
    make_version(session, document, admin, status)
    with pytest.raises(IntegrityError, match="in_progress"):
        make_version(session, document, admin, number=2)


def test_one_published_version(session, document, admin):
    make_version(session, document, admin, V.PUBLISHED)
    second = make_version(session, document, admin, V.INDEXING, number=2)
    with pytest.raises(IntegrityError, match="published"):
        move(session, second, V.PUBLISHED)


@pytest.mark.parametrize("change", ["title = 'Other'", "is_sample = true"])
def test_what_a_document_is_never_changes(session, document, change):
    sql = f"UPDATE documents SET {change}"  # noqa: S608 (fixed text)
    refused(session, sql, "only the readers")


def test_a_removed_document_is_final_and_frees_its_title(session, document, admin):
    with pytest.raises(IntegrityError, match="title"), session.begin_nested():
        make_document(session, admin, title="RETURNS")
    document.removed_at, document.removed_by_user_id = func.now(), admin.id
    session.flush()
    refused(
        session,
        "UPDATE documents SET removed_at = NULL, removed_by_user_id = NULL",
        "removed document cannot change",
    )
    make_document(session, admin, title="RETURNS")


def test_the_roles_of_a_removed_document_are_final(session, admin):
    document = make_document(session, admin, "Pay", DocumentReaders.ROLES, [RoleName.MANAGER])
    document.removed_at, document.removed_by_user_id = func.now(), admin.id
    session.flush()
    add = "INSERT INTO document_roles VALUES (:id, 'customer')"
    refused(session, add, "removed document cannot change", id=document.id)
    for change in ("DELETE FROM document_roles", "UPDATE document_roles SET role = 'customer'"):
        refused(session, change, "removed document cannot change")


def test_other_impossible_values(session, document, admin):
    version = make_version(session, document, admin)
    for sql, constraint in (
        ("UPDATE documents SET readers = 'nobody'", "readers"),
        ("UPDATE documents SET removed_at = now()", "removal_complete"),
        ("INSERT INTO document_roles VALUES (:document, 'root')", "role"),
        ("UPDATE document_versions SET status = 'failed'", "failure_code"),
        ("UPDATE document_versions SET status = 'in_review'", "text_before_review"),
        (
            "INSERT INTO documents (title, readers, created_by_user_id) "
            "VALUES (' ', 'staff', :user)",
            "title_not_blank",
        ),
    ):
        values = {"document": document.id, "user": admin.id, "version": version.id}
        refused(session, sql, constraint, **{k: v for k, v in values.items() if f":{k}" in sql})


def test_one_active_index_and_one_being_built(session):
    def add(state):
        session.add(
            SearchIndex(
                provider="fake",
                model="words",
                dimensions=2,
                splitter_version=1,
                min_score=0.1,
                state=state,
            )
        )
        session.flush()

    for state in (IndexState.RETIRED, IndexState.RETIRED, IndexState.ACTIVE, IndexState.BUILDING):
        add(state)
    for state in (IndexState.ACTIVE, IndexState.BUILDING):
        with pytest.raises(IntegrityError, match=state.value), session.begin_nested():
            add(state)


def test_embeddings_and_indexing_belong_to_an_index(session, document, admin):
    version = make_version(session, document, admin)
    chunk = DocumentChunk(
        version_id=version.id,
        position=0,
        section="Document",
        start_offset=0,
        end_offset=4,
        text="Some",
    )
    index = SearchIndex(
        provider="fake",
        model="words",
        dimensions=2,
        splitter_version=1,
        min_score=0.1,
        state=IndexState.ACTIVE,
    )
    session.add_all([chunk, index])
    session.flush()
    session.add_all(
        [
            ChunkEmbedding(chunk_id=chunk.id, index_id=index.id, vector=[0.6, 0.8]),
            VersionIndexing(version_id=version.id, index_id=index.id),
        ]
    )
    session.flush()
    refused(session, "UPDATE chunk_embeddings SET vector = '{1}'", "embeddings cannot change")
    session.execute(text("DELETE FROM chunk_embeddings"))
    empty = "INSERT INTO chunk_embeddings VALUES (:chunk, :index, '{}')"
    refused(session, empty, "vector_not_empty", chunk=chunk.id, index=index.id)
    refused(
        session,
        "UPDATE version_indexing SET state = 'ready', next_attempt_at = now()",
        "schedule_only_while_pending",
    )


def test_the_file_is_loaded_only_when_asked_for(session, document, admin):
    make_version(session, document, admin)
    session.commit()
    session.expunge_all()
    version = session.scalars(select(DocumentVersion)).one()
    for name in ("content", "extracted_text"):
        with pytest.raises(InvalidRequestError):
            getattr(version, name)
