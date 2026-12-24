"""Approving documents and making them searchable (Phase 4, slice 5).

Real commits and a real Qdrant: what matters is what both hold after a crash.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import EmbeddingProvider
from app.core.logging import JsonFormatter
from app.knowledge_worker import KnowledgeWorker
from app.models import (
    AuditEvent,
    ChunkEmbedding,
    DocumentChunk,
    DocumentReaders,
    DocumentVersion,
    MediaType,
    RoleName,
    SearchIndex,
    User,
    VersionIndexing,
)
from app.repositories import cases as case_repository
from app.repositories.users import get_role
from app.services import documents, knowledge_indexing, vector_store
from app.services.embeddings import FakeEmbedder
from app.services.errors import (
    KnowledgeSearchOffError,
    NotUploaderError,
    VersionStateError,
)
from app.services.knowledge_indexing import CLAIM, IndexMismatchError
from app.services.vector_store import VectorStore, build_vector_store, connect
from tests.conftest import make_settings
from tests.integration.test_case_assignment import outcome, run_together
from tests.integration.test_case_lifecycle import in_own_session
from tests.integration.test_documents import DOCUMENTS
from tests.integration.test_knowledge_schema import V, make_version
from tests.integration.test_knowledge_schema import make_document as make_real_document
from tests.integration.test_refunds import CrashError
from tests.integration.test_worker import until

QDRANT_URL = os.environ.get("TEST_QDRANT_URL", "http://127.0.0.1:6335")
KEY = "synthetic-test-key"
TITLE = "Return window"
FIRST = "\n".join(f"# Part {n}\nOld rule number {n} about returning items." for n in range(5))
SECOND = "\n".join(f"# Part {n}\nNew rule number {n} about returning items." for n in range(7))


def search_settings(**overrides):
    values = {"embedding_provider": "fake", "qdrant_url": QDRANT_URL, "qdrant_api_key": KEY}
    return make_settings(**values | overrides)


@pytest.fixture(scope="module")
def qdrant():
    client = connect(QDRANT_URL, KEY)
    yield client
    client.close()


@pytest.fixture
def store(engine, qdrant):
    yield VectorStore(qdrant)
    # Only this test's own collections: other runs may use the same Qdrant.
    with Session(engine) as session:
        for index in session.scalars(select(SearchIndex)):
            qdrant.delete_collection(index.collection)
        # `engine` has already made certain that this is the test database.
        session.execute(text("TRUNCATE search_indexes CASCADE"))
        session.commit()


@pytest.fixture(autouse=True)
def small_batches(monkeypatch):
    monkeypatch.setattr(knowledge_indexing, "BATCH_SIZE", 2)


@pytest.fixture
def people(engine, password_hash):
    """Two committed administrators."""
    try:
        with Session(engine, expire_on_commit=False) as session:
            users = [
                User(
                    email=f"{name}@example.com",
                    full_name=name,
                    password_hash=password_hash,
                    roles=[get_role(session, RoleName.ADMINISTRATOR)],
                )
                for name in ("uploader", "other")
            ]
            session.add_all(users)
            session.commit()
        yield SimpleNamespace(uploader=users[0], other=users[1])
    finally:
        # `engine` has already made certain that this is the test database.
        with engine.begin() as connection:
            connection.execute(text("TRUNCATE users CASCADE"))


@pytest.fixture
def do(engine):
    """Run a service as a user, in a session of its own."""

    def do(user, operation, *args, **kwargs):
        return in_own_session(engine, user, operation, *args, **kwargs)()

    return do


@pytest.fixture
def make_worker(engine, store, tmp_path):
    def make(embedder=None, store=store, settings=None):
        return KnowledgeWorker(
            sessionmaker(engine, expire_on_commit=False),
            settings or search_settings(),
            embedder or FakeEmbedder(),
            store,
            poll_seconds=0.01,
            stop=threading.Event(),
            heartbeat=tmp_path / "heartbeat",
        )

    return make


@pytest.fixture
def make_document(do, people):
    def make(title=TITLE):
        view = do(
            people.uploader,
            documents.create_document,
            title=title,
            readers=DocumentReaders.STAFF,
            roles=[],
            is_sample=True,
        )
        return view.document.id

    return make


@pytest.fixture
def upload(do, people, make_worker):
    """Upload a version, and let the worker read it."""

    def upload(document_id, content=FIRST):
        version = do(
            people.uploader,
            documents.upload_version,
            document_id,
            media_type=MediaType.MARKDOWN,
            content=content.encode(),
        ).version
        make_worker().run_once()
        return version

    return upload


@pytest.fixture
def approve(do, people):
    def approve(version, user=None):
        return do(
            user or people.uploader,
            knowledge_indexing.approve_version,
            version.document_id,
            version.number,
            embeddings_on=True,
        )

    return approve


@pytest.fixture
def later(monkeypatch):
    """Move the clock that the services and the worker read."""
    real, moved = case_repository.clock, []
    monkeypatch.setattr(
        case_repository, "clock", lambda session: real(session) + sum(moved, timedelta())
    )
    return moved.append


@pytest.fixture
def replacing(make_document, upload, approve, make_worker):
    """A published first version, and an approved second one."""
    document_id = make_document()
    first = upload(document_id)
    approve(first)
    make_worker().run_once()
    second = upload(document_id, SECOND)
    approve(second)
    return SimpleNamespace(document_id=document_id, first=first, second=second)


def statuses(engine):
    with Session(engine) as session:
        rows = session.execute(select(DocumentVersion.number, DocumentVersion.status))
        return dict(rows.all())


def work(engine, version):
    with Session(engine) as session:
        return session.scalar(
            select(VersionIndexing).where(VersionIndexing.version_id == version.id)
        )


def points(engine, qdrant):
    """{version ID: [passage ID]} of everything in the active collection."""
    with Session(engine) as session:
        name = session.scalars(select(SearchIndex)).one().collection
    if not qdrant.collection_exists(name):
        return {}
    found = {}
    for point in qdrant.scroll(name, limit=1000)[0]:
        assert set(point.payload) == {"version_id"}  # no text, title or reader
        found.setdefault(point.payload["version_id"], set()).add(point.id)
    return found


def passages(engine, version):
    with Session(engine) as session:
        query = select(DocumentChunk.id).where(DocumentChunk.version_id == version.id)
        return {str(id_) for id_ in session.scalars(query)}


def audited(engine, action):
    with Session(engine) as session:
        return session.scalars(select(AuditEvent).where(AuditEvent.action == action)).all()


def assert_replaced(engine, qdrant, case):
    assert statuses(engine) == {1: V.REPLACED, 2: V.PUBLISHED}
    assert points(engine, qdrant) == {str(case.second.id): passages(engine, case.second)}
    assert work(engine, case.first) is None
    assert work(engine, case.second).state == "ready"
    assert len(audited(engine, "document.version_published")) == 2


# --- From upload to published ---------------------------------------------------


def test_a_version_becomes_searchable(engine, qdrant, make_document, upload, approve, make_worker):
    version = upload(make_document())
    assert statuses(engine) == {1: V.IN_REVIEW}
    assert points(engine, qdrant) == {}  # nothing before the approval
    view = approve(version)
    assert view.version.status is V.INDEXING and view.version.approved_at
    make_worker().run_once()
    assert statuses(engine) == {1: V.PUBLISHED}
    assert points(engine, qdrant) == {str(version.id): passages(engine, version)}
    assert len(passages(engine, version)) == 5
    row = work(engine, version)
    assert (row.state, row.attempts, row.next_attempt_at) == ("ready", 1, None)
    (index,) = audited(engine, "knowledge.index_activated")
    assert index.details == {"provider": "fake", "model": "hashed-words-1", "dimensions": 768}
    (published,) = audited(engine, "document.version_published")
    assert published.actor_user_id is None and published.details["replaced_version"] is None


def test_a_new_version_replaces_the_old_one(engine, qdrant, replacing, make_worker):
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}
    make_worker().run_once()
    assert_replaced(engine, qdrant, replacing)
    assert audited(engine, "document.version_published")[1].details["replaced_version"] == 1
    # The old version keeps its file, text and embeddings (D44).
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(ChunkEmbedding)) == 12


def test_the_title_and_section_are_embedded_with_each_passage(
    make_document, upload, approve, make_worker
):
    seen = []

    class Watching(FakeEmbedder):
        def embed_passages(self, texts):
            seen.extend(texts)
            return super().embed_passages(texts)

    approve(upload(make_document()))
    make_worker(Watching()).run_once()
    assert seen[0] == f"{TITLE}\nPart 0\nOld rule number 0 about returning items."
    assert len(seen) == 5


# --- A crash at each step -------------------------------------------------------


class Dying:
    """Passes calls on, but dies before or after one of them."""

    def __init__(self, real, method, moment, call=1):
        self._real, self._method, self._moment, self._left = real, method, moment, call

    def __getattr__(self, name):
        attribute = getattr(self._real, name)
        if name != self._method:
            return attribute

        def call(*args, **kwargs):
            self._left -= 1
            if self._left == 0 and self._moment == "before":
                raise CrashError
            result = attribute(*args, **kwargs)
            if self._left == 0:
                raise CrashError
            return result

        return call


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize(
    ("part", "method", "call"),
    [
        ("embedder", "embed_passages", 1),
        ("embedder", "embed_passages", 3),
        ("store", "create_collection", 1),
        ("store", "upsert", 1),
        ("store", "upsert", 3),
        ("store", "count", 1),
        ("store", "delete", 1),
    ],
)
def test_a_crash_between_postgresql_and_qdrant(
    engine, qdrant, store, replacing, make_worker, later, part, method, moment, call
):
    parts = {"embedder": FakeEmbedder(), "store": store}
    parts[part] = Dying(parts[part], method, moment, call)
    with pytest.raises(CrashError):
        make_worker(**parts).run_once()
    # One version is searchable at any time, whole and the right one.
    after_publishing = method == "delete"
    current = replacing.second if after_publishing else replacing.first
    assert statuses(engine) == (
        {1: V.REPLACED, 2: V.PUBLISHED} if after_publishing else {1: V.PUBLISHED, 2: V.INDEXING}
    )
    assert points(engine, qdrant)[str(current.id)] == passages(engine, current)

    if not after_publishing:
        make_worker().run_once()  # the dead worker's claim still counts
        assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}
        later(CLAIM)
    make_worker().run_once()
    assert_replaced(engine, qdrant, replacing)


@pytest.mark.parametrize("step", ["old", "published"])
def test_a_crash_while_publishing(engine, qdrant, replacing, make_worker, later, monkeypatch, step):
    """Everything of the last step is one transaction."""

    def die(*_args, **_kwargs):
        raise CrashError

    with monkeypatch.context() as patch:
        if step == "old":
            patch.setattr(knowledge_indexing.document_repository, "published_version", die)
        else:
            patch.setattr(knowledge_indexing, "record_version", die)
        with pytest.raises(CrashError):
            make_worker().run_once()
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}
    assert work(engine, replacing.second).state == "pending"
    later(CLAIM)
    make_worker().run_once()
    assert_replaced(engine, qdrant, replacing)


def test_saved_embeddings_are_not_made_again(engine, replacing, make_worker, later):
    made = []

    class Counting(FakeEmbedder):
        def embed_passages(self, texts):
            made.append(len(texts))
            return super().embed_passages(texts)

    with pytest.raises(CrashError):
        make_worker(Dying(FakeEmbedder(), "embed_passages", "before", 3)).run_once()
    later(CLAIM)
    make_worker(Counting()).run_once()
    assert made == [2, 1]  # 4 of 7 were saved


# --- Qdrant or the embeddings away ----------------------------------------------


@pytest.fixture
def away():
    return build_vector_store(search_settings(qdrant_url="http://127.0.0.1:1"))


def test_qdrant_away(engine, qdrant, replacing, make_worker, away, later, do, people):
    delays = []
    for attempt in range(1, 6):
        make_worker(store=away).run_once()
        row = work(engine, replacing.second)
        assert (row.attempts, row.failure_code) == (attempt, "search_index_unavailable")
        assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}
        if attempt < 5:
            view = do(people.other, documents.get_document, replacing.document_id)
            assert not view.versions[0].needs_attention
            assert view.versions[0].indexing_failure_code == "search_index_unavailable"
            make_worker(store=away).run_once()  # not before the delay is over
            assert work(engine, replacing.second).attempts == attempt
            delays.append(knowledge_indexing.RETRY_DELAYS[attempt - 1])
            later(delays[-1])
    assert delays == sorted(delays) and row.next_attempt_at is None

    later(timedelta(days=1))
    make_worker().run_once()  # Qdrant is back, but five attempts were enough
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}
    view = do(people.other, documents.get_document, replacing.document_id)
    assert [v.needs_attention for v in view.versions] == [True, False]

    retry = (knowledge_indexing.retry_version, replacing.document_id, 2)
    with pytest.raises(KnowledgeSearchOffError):  # it would wait for ever, without a warning
        do(people.other, *retry, embeddings_on=False)
    assert not do(people.other, *retry, embeddings_on=True).needs_attention  # any administrator
    with pytest.raises(VersionStateError):
        do(people.other, *retry, embeddings_on=True)
    make_worker().run_once()
    assert_replaced(engine, qdrant, replacing)
    assert len(audited(engine, "document.version_retried")) == 1


def test_qdrant_comes_back(engine, qdrant, replacing, make_worker, away, later):
    make_worker(store=away).run_once()
    later(knowledge_indexing.RETRY_DELAYS[0])
    make_worker().run_once()
    assert_replaced(engine, qdrant, replacing)


def test_old_points_are_deleted_once_qdrant_is_back(
    engine, qdrant, store, replacing, make_worker, away
):
    class DeletesFail(VectorStore):
        def delete(self, *args):
            away.delete(*args)

    worker = make_worker(store=DeletesFail(qdrant))
    worker.run_once()
    assert statuses(engine) == {1: V.REPLACED, 2: V.PUBLISHED}
    assert set(points(engine, qdrant)) == {str(replacing.first.id), str(replacing.second.id)}
    make_worker().run_once()
    assert_replaced(engine, qdrant, replacing)


def test_a_wrong_key_is_a_failure_too(engine, replacing, make_worker, caplog):
    wrong = build_vector_store(search_settings(qdrant_api_key="some-other-key"))
    make_worker(store=wrong).run_once()
    assert work(engine, replacing.second).failure_code == "search_index_unavailable"
    logs = "".join(JsonFormatter().format(record) for record in caplog.records)
    assert "some-other-key" not in logs


def test_an_index_that_lost_its_data_is_not_started_again_half_empty(
    engine, qdrant, replacing, make_worker, monkeypatch
):
    """Not even if it cannot be rebuilt first."""
    monkeypatch.setattr(KnowledgeWorker, "_repair", lambda *_: None)
    with Session(engine) as session:
        name = session.scalars(select(SearchIndex)).one().collection
    qdrant.delete_collection(name)
    make_worker().run_once()
    assert not qdrant.collection_exists(name)
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}
    assert work(engine, replacing.second).failure_code == "search_index_unavailable"


def test_points_that_did_not_all_arrive(engine, qdrant, replacing, make_worker):
    class Loses(VectorStore):
        def upsert(self, collection, version_id, points):
            super().upsert(collection, version_id, points[:1])

    make_worker(store=Loses(qdrant)).run_once()
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}


@pytest.mark.parametrize("kind", ["error", "too few", "wrong size"])
def test_embeddings_that_fail(engine, replacing, make_worker, kind):
    class Failing(FakeEmbedder):
        def embed_passages(self, texts):
            if kind == "error":
                raise knowledge_indexing.EmbeddingError
            vectors = super().embed_passages(texts)
            return vectors[1:] if kind == "too few" else [vector[1:] for vector in vectors]

    make_worker(Failing()).run_once()
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}
    assert work(engine, replacing.second).failure_code == "embedding_unavailable"
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(ChunkEmbedding)) == 5


@pytest.mark.parametrize("is_temporary", [True, False])
def test_only_temporary_failures_are_tried_again(
    engine, replacing, make_worker, later, do, people, is_temporary
):
    class Failing(FakeEmbedder):
        def embed_passages(self, texts):
            asked.append(texts)
            raise knowledge_indexing.EmbeddingError("embedding_x", is_temporary=is_temporary)

    asked = []
    for _ in range(3):
        make_worker(Failing()).run_once()
        later(timedelta(hours=1))
    assert len(asked) == (3 if is_temporary else 1)
    view = do(people.other, documents.get_document, replacing.document_id).versions[0]
    assert (view.needs_attention, view.indexing_failure_code) == (not is_temporary, "embedding_x")
    retry = (knowledge_indexing.retry_version, replacing.document_id, 2)
    if not is_temporary:
        do(people.other, *retry, embeddings_on=True)
        make_worker().run_once()
        assert statuses(engine) == {1: V.REPLACED, 2: V.PUBLISHED}


def test_an_unexpected_error_leaves_the_others_alone(
    engine, make_document, upload, approve, make_worker, caplog
):
    class Broken(FakeEmbedder):
        def embed_passages(self, texts):
            if "Bad" in texts[0]:
                raise ValueError(texts[0])
            return super().embed_passages(texts)

    bad, good = upload(make_document("Bad")), upload(make_document("Good"))
    approve(bad)
    approve(good)
    make_worker(Broken()).run_once()
    with Session(engine) as session:
        assert session.get(DocumentVersion, bad.id).status is V.INDEXING
        assert session.get(DocumentVersion, good.id).status is V.PUBLISHED
    (error,) = [r for r in caplog.records if r.message == "worker job failed"]
    assert (error.version_id, error.error_type) == (str(bad.id), "ValueError")
    assert "Old rule" not in JsonFormatter().format(error)


# --- Changes while it is being indexed ------------------------------------------


@pytest.mark.parametrize("change", ["discarded", "removed"])
@pytest.mark.parametrize("moment", ["embedding", "copying", "publishing"])
def test_given_up_while_being_indexed(
    engine, qdrant, store, replacing, make_worker, do, people, change, moment, monkeypatch
):
    done = []

    def give_up():
        if done:
            return
        done.append(True)
        if change == "discarded":
            do(people.other, documents.discard_version, replacing.document_id, 2)
            return
        do(people.other, documents.remove_document, replacing.document_id)

    class Embedder(FakeEmbedder):
        def embed_passages(self, texts):
            if moment == "embedding":
                give_up()
            return super().embed_passages(texts)

    class Store(VectorStore):
        def upsert(self, *args):
            super().upsert(*args)
            if moment == "copying":
                give_up()

        def count(self, *args):
            result = super().count(*args)
            if moment == "publishing":
                give_up()
            return result

    make_worker(Embedder(), Store(qdrant)).run_once()
    if change == "discarded":
        assert statuses(engine) == {1: V.PUBLISHED, 2: V.DISCARDED}
        assert points(engine, qdrant) == {
            str(replacing.first.id): passages(engine, replacing.first)
        }
    else:
        assert statuses(engine) == {1: V.REMOVED, 2: V.REMOVED}
        assert points(engine, qdrant) == {}
    assert work(engine, replacing.second) is None
    assert len(audited(engine, "document.version_published")) == 1


def test_two_workers_at_once(engine, qdrant, replacing, make_worker):
    run_together(*(make_worker().run_once for _ in range(4)))
    make_worker().run_once()
    assert_replaced(engine, qdrant, replacing)
    assert work(engine, replacing.second).attempts == 1


def test_two_workers_on_the_same_version(engine, qdrant, replacing, make_worker, later):
    """The first is so slow that its claim runs out, and a second one takes over."""

    class Slow(FakeEmbedder):
        def embed_passages(self, texts):
            if not started:
                started.append(True)
                later(CLAIM)
                make_worker().run_once()
                assert statuses(engine)[2] is V.PUBLISHED
            return super().embed_passages(texts)

    started = []
    make_worker(Slow()).run_once()
    assert_replaced(engine, qdrant, replacing)


@pytest.mark.parametrize("then", ["fails", "goes on"])
def test_a_worker_that_was_overtaken_leaves_the_claim_alone(
    engine, replacing, make_worker, later, then
):
    """Otherwise it could end the claim of the one that took over."""
    claims = []

    class SlowThenLate(FakeEmbedder):
        def embed_passages(self, texts):
            later(CLAIM)
            with pytest.raises(CrashError):  # the second one is still at it, as far as we know
                make_worker(Dying(FakeEmbedder(), "embed_passages", "after")).run_once()
            claims.append(work(engine, replacing.second))
            if then == "fails":
                raise knowledge_indexing.EmbeddingError
            return super().embed_passages(texts)

    make_worker(SlowThenLate()).run_once()
    (claim,), row = claims, work(engine, replacing.second)
    assert (row.attempts, row.next_attempt_at) == (2, claim.next_attempt_at)
    assert row.failure_code is None
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}


def test_the_claim_is_extended_and_the_heart_beats_while_working(
    engine, qdrant, replacing, make_worker, later, tmp_path
):
    heartbeat = tmp_path / "heartbeat"

    class Long(FakeEmbedder):
        def embed_passages(self, texts):
            assert heartbeat.exists()
            heartbeat.unlink()
            later(CLAIM * 0.6)  # longer than one claim in all
            make_worker(store=VectorStore(qdrant)).run_once()  # finds nothing to do
            assert statuses(engine)[2] is V.INDEXING
            return super().embed_passages(texts)

    make_worker(Long()).run_once()
    assert_replaced(engine, qdrant, replacing)
    assert work(engine, replacing.second).attempts == 1


def test_no_transaction_is_open_during_slow_calls(engine, qdrant, store, replacing, make_worker):
    calls = []

    class Watched:
        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            attribute = getattr(self._real, name)
            if not callable(attribute):
                return attribute

            def call(*args, **kwargs):
                with engine.connect() as connection:
                    idle = connection.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE state = "
                            "'idle in transaction' AND datname = current_database()"
                        )
                    )
                calls.append((name, idle))
                return attribute(*args, **kwargs)

            return call

    make_worker(Watched(FakeEmbedder()), Watched(store)).run_once()
    assert {name for name, _ in calls} == {
        "chunk_ids",
        "version_ids",
        "delete_others",
        "embed_passages",
        "has_collection",
        "create_collection",
        "upsert",
        "count",
        "delete",
    }
    assert [name for name, idle in calls if idle] == []


def test_points_are_kept_while_somebody_works_on_them(
    engine, qdrant, store, replacing, make_worker, do, people, later
):
    with pytest.raises(CrashError):
        make_worker(store=Dying(store, "count", "before")).run_once()
    do(people.other, documents.discard_version, replacing.document_id, 2)
    make_worker().run_once()  # that worker may still be alive
    assert str(replacing.second.id) in points(engine, qdrant)
    with Session(engine, expire_on_commit=False) as session:
        index = session.scalars(select(SearchIndex)).one()
        knowledge_indexing.delete_points(session, store, index, replacing.second.id)
    assert work(engine, replacing.second) is not None  # so it is done again later
    later(CLAIM)
    make_worker().run_once()
    assert set(points(engine, qdrant)) == {str(replacing.first.id)}
    assert work(engine, replacing.second) is None


def test_the_first_index_is_created_once(engine, make_worker):
    run_together(*(make_worker().run_once for _ in range(4)))
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(SearchIndex)) == 1
    assert len(audited(engine, "knowledge.index_activated")) == 1


# --- Approving ------------------------------------------------------------------


def test_only_the_uploader_approves(engine, make_document, upload, approve, people):  # D42
    version = upload(make_document())
    with pytest.raises(NotUploaderError):
        approve(version, people.other)
    assert statuses(engine) == {1: V.IN_REVIEW}
    approve(version)
    (event,) = audited(engine, "document.version_approved")
    assert event.actor_user_id == people.uploader.id
    with Session(engine) as session:
        row = session.scalars(select(DocumentVersion)).one()
        assert row.approved_by_user_id == people.uploader.id


@pytest.mark.parametrize("second", ["uploader", "other"])
def test_two_approvals_at_once(engine, make_document, upload, approve, people, second):
    version = upload(make_document())
    results = run_together(
        lambda: approve(version), lambda: approve(version, getattr(people, second))
    )
    refused = [type(r) for r in results if isinstance(r, Exception)]
    assert refused == [VersionStateError if second == "uploader" else NotUploaderError]
    assert statuses(engine) == {1: V.INDEXING}
    assert len(audited(engine, "document.version_approved")) == 1


def test_approved_and_discarded_at_once(engine, make_document, upload, approve, people, do):
    version = upload(make_document())
    run_together(
        lambda: approve(version),
        lambda: do(people.other, documents.discard_version, version.document_id, 1),
    )
    # Discarding wins either way: before the approval, or after it.
    assert statuses(engine) == {1: V.DISCARDED}


def test_an_uploader_who_lost_the_role(engine, make_document, upload, people):
    version = upload(make_document())
    with Session(engine, expire_on_commit=False) as session:
        caller = documents.reload_caller_context(
            session, SimpleNamespace(user_id=people.uploader.id)
        )
        with Session(engine) as other:
            other.execute(
                text("DELETE FROM user_roles WHERE user_id = :id"), {"id": caller.user_id}
            )
            other.commit()
        with pytest.raises(documents.DocumentPermissionError):
            knowledge_indexing.approve_version(
                session, caller, version.document_id, 1, embeddings_on=True
            )
    assert statuses(engine) == {1: V.IN_REVIEW}


def test_nothing_is_approved_while_the_search_is_off(engine, make_document, upload, people, do):
    version = upload(make_document())
    with pytest.raises(KnowledgeSearchOffError):
        do(
            people.uploader,
            knowledge_indexing.approve_version,
            version.document_id,
            1,
            embeddings_on=False,
        )
    assert statuses(engine) == {1: V.IN_REVIEW}


def test_through_the_api(engine, settings, people, make_document, upload, make_worker, auth):
    from fastapi.testclient import TestClient

    from app.main import create_app

    version = upload(make_document())
    app = create_app(settings)
    path = f"{DOCUMENTS}/{version.document_id}/versions/1"
    uploader, other = auth(people.uploader), auth(people.other)
    with TestClient(app) as client:
        assert outcome(client.post(f"{path}/approve", headers=uploader)) == (
            409,
            "knowledge_search_off",  # the default
        )
        app.state.settings = settings.model_copy(
            update={"embedding_provider": EmbeddingProvider.FAKE}
        )
        assert outcome(client.post(f"{path}/approve", headers=other)) == (403, "not_uploader")
        response = client.post(f"{path}/approve", headers=uploader)
        assert (response.status_code, response.json()["status"]) == (202, "indexing")
        assert outcome(client.post(f"{path}/approve", headers=uploader)) == (409, "version_state")
        assert outcome(client.post(f"{path}/retry", headers=other)) == (409, "version_state")
        make_worker().run_once()
        shown = client.get(f"{DOCUMENTS}/{version.document_id}", headers=other).json()
        assert shown["versions"][0]["status"] == "published"
        assert shown["versions"][0]["needs_attention"] is False


# --- What is never sent, mixed or logged ----------------------------------------


def test_real_documents_never_go_to_an_outside_provider(  # D41
    engine, make_document, upload, approve, make_worker, do, people
):
    sent = []

    class Outside(FakeEmbedder):
        leaves_our_systems = True

        def embed_passages(self, texts):
            sent.extend(texts)
            return super().embed_passages(texts)

    sample = upload(make_document("Sample"))
    with Session(engine, expire_on_commit=False) as session:
        # The services refuse one (D55), so put it there without them.
        document = make_real_document(session, people.uploader, "Real")
        real = make_version(session, document, people.uploader, V.INDEXING)
        session.commit()
    approve(sample)
    make_worker(Outside()).run_once()
    assert len(sent) == 5 and all(text.startswith("Sample") for text in sent)
    (view,) = do(people.uploader, documents.get_document, real.document_id).versions
    assert (view.version.status, view.needs_attention, view.indexing_failure_code) == (
        V.INDEXING,
        True,
        "real_data_not_allowed",
    )


def test_other_embeddings_never_enter_the_index(engine, qdrant, replacing, make_worker, upload):
    class Other(FakeEmbedder):
        model = "another-model"

    before = points(engine, qdrant)
    with pytest.raises(IndexMismatchError):
        make_worker(Other()).run_once()
    assert points(engine, qdrant) == before
    assert statuses(engine) == {1: V.PUBLISHED, 2: V.INDEXING}


def test_without_embeddings_files_are_still_read(engine, tmp_path, make_document, do, people):
    document_id = make_document()
    options = {"media_type": MediaType.MARKDOWN, "content": FIRST.encode()}
    do(people.uploader, documents.upload_version, document_id, **options)
    KnowledgeWorker(
        sessionmaker(engine, expire_on_commit=False),
        make_settings(),
        None,
        None,
        poll_seconds=0.01,
        stop=threading.Event(),
        heartbeat=tmp_path / "heartbeat",
    ).run_once()
    assert statuses(engine) == {1: V.IN_REVIEW}
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(SearchIndex)) == 0


def test_texts_stay_out_of_logs_and_audit(engine, replacing, make_worker, away, later, caplog):
    caplog.set_level(logging.DEBUG)
    make_worker(store=away).run_once()
    later(knowledge_indexing.RETRY_DELAYS[0])
    make_worker().run_once()
    logs = "".join(JsonFormatter().format(record) for record in caplog.records)
    assert "document version published" in logs and "document version not indexed" in logs
    with Session(engine) as session:
        logs += json.dumps(session.scalars(select(AuditEvent.details)).all())
    for private in ("rule number", "Part 1", TITLE, KEY):
        assert private not in logs


def test_the_settings_reach_qdrant_with_the_key(engine):
    assert build_vector_store(search_settings()).has_collection("none") is False
    with pytest.raises(vector_store.VectorStoreError) as error:
        build_vector_store(search_settings(qdrant_api_key="wrong-key")).has_collection("none")
    assert str(error.value) == ""


# --- As a process ---------------------------------------------------------------


def test_the_worker_process(engine, qdrant, store, make_document, do, people, approve, tmp_path):
    settings = search_settings()
    environment = os.environ | {
        "TMPDIR": str(tmp_path),
        "ENVIRONMENT": "test",
        "POSTGRES_HOST": settings.postgres_host,
        "POSTGRES_PORT": str(settings.postgres_port),
        "POSTGRES_DB": settings.postgres_db,
        "POSTGRES_USER": settings.postgres_user,
        "POSTGRES_PASSWORD": settings.postgres_password.get_secret_value(),
        "JWT_SECRET_KEY": settings.jwt_secret_key.get_secret_value(),
        "EMBEDDING_PROVIDER": "fake",
        "QDRANT_URL": QDRANT_URL,
        "QDRANT_API_KEY": KEY,
        "WORKER_POLL_SECONDS": "1",
    }

    def command(name):
        return [sys.executable, "-m", "app.cli", name]

    def health():
        run = subprocess.run(  # noqa: S603
            command("knowledge-worker-health"), env=environment, capture_output=True
        )
        return run.returncode

    assert health() == 1
    process = subprocess.Popen(  # noqa: S603
        command("knowledge-worker"),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        version = do(
            people.uploader,
            documents.upload_version,
            make_document(),
            media_type=MediaType.MARKDOWN,
            content=FIRST.encode(),
        ).version
        until(lambda: statuses(engine) == {1: V.IN_REVIEW}, seconds=20)
        approve(version)
        until(lambda: statuses(engine) == {1: V.PUBLISHED}, seconds=20)
        assert health() == 0
        if os.getuid() != 0:  # the reader of files runs as the same user
            with pytest.raises(PermissionError):
                Path(f"/proc/{process.pid}/environ").read_bytes()
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=10)
    finally:
        process.kill()
    assert process.returncode == 0
    lines = [json.loads(line) for line in output.decode().splitlines()]
    assert lines[0]["message"] == "knowledge worker started"
    assert lines[-1]["message"] == "knowledge worker stopped"
    assert points(engine, qdrant) == {str(version.id): passages(engine, version)}
    for private in ("rule number", TITLE, KEY):
        assert private not in output.decode()
