"""Rebuilding and repairing Qdrant (Phase 4, slice 7). Real commits and a real Qdrant."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import cli, knowledge_worker
from app.models import (
    ChunkEmbedding,
    IndexState,
    RoleName,
    SearchIndex,
    User,
    VersionIndexing,
)
from app.repositories.users import get_role
from app.services import documents, knowledge_indexing, knowledge_rebuild, knowledge_search
from app.services.embeddings import EmbeddingError, FakeEmbedder
from app.services.errors import ConcurrentUpdateError, SearchUnavailableError
from app.services.knowledge_rebuild import RebuildError
from app.services.knowledge_search import SearchEngine
from app.services.search_limit import SearchLimits
from app.services.vector_store import VectorStore
from tests.integration import test_knowledge_worker as base
from tests.integration.test_knowledge_schema import V, make_version
from tests.integration.test_knowledge_schema import make_document as make_real_document
from tests.integration.test_refunds import CrashError

# The fixtures of the worker's tests.
qdrant, store, small_batches = base.qdrant, base.store, base.small_batches
people, do, make_worker, make_document = base.people, base.do, base.make_worker, base.make_document
upload, approve, later, away = base.upload, base.approve, base.later, base.away
Dying, statuses, passages, audited = base.Dying, base.statuses, base.passages, base.audited


class NoEmbeddings(FakeEmbedder):
    """The same model, but every new embedding is an error."""

    def embed_passages(self, texts):
        raise AssertionError("embeddings are kept in PostgreSQL")


class OtherModel(FakeEmbedder):
    model = "another-model"


@pytest.fixture
def library(make_document, upload, approve, make_worker):
    """Three published documents."""
    versions = []
    for name in ("Alpha", "Beta", "Gamma"):
        version = upload(make_document(name), f"# {name}\nThe {name} rule.\n# More\nMore {name}.")
        approve(version)
        versions.append(version)
    make_worker().run_once()
    return versions


@pytest.fixture
def rebuild(engine, store):
    def rebuild(embedder=None, store=store):
        with Session(engine, expire_on_commit=False) as session:
            return knowledge_rebuild.rebuild(session, embedder or FakeEmbedder(), store)

    return rebuild


@pytest.fixture
def find(engine, store, people, do):
    def find(question="The Alpha rule", embedder=None, user=None):
        limits = SearchLimits(per_minute=1000)  # some tests look at every step
        search_engine = SearchEngine(embedder or FakeEmbedder(), store, limits)
        found = do(user or people.other, knowledge_search.search, search_engine, question)
        return [passage.document.title for passage in found]

    return find


def indexes(engine):
    with Session(engine) as session:
        rows = session.scalars(select(SearchIndex).order_by(SearchIndex.created_at)).all()
        return {
            state: [row for row in rows if row.state is state]
            for state in (IndexState.BUILDING, IndexState.ACTIVE, IndexState.RETIRED)
        }


def points(engine, qdrant):
    """{version ID: passage IDs} of the active collection."""
    (index,) = indexes(engine)[IndexState.ACTIVE]
    found = {}
    for point in qdrant.scroll(index.collection, limit=1000)[0]:
        found.setdefault(point.payload["version_id"], set()).add(point.id)
    return found


def expected(engine, versions):
    return {str(version.id): passages(engine, version) for version in versions}


def assert_only_the_active_index_is_left(engine, qdrant):
    states = indexes(engine)
    assert len(states[IndexState.ACTIVE]) == 1 and not states[IndexState.BUILDING]
    for old in states[IndexState.RETIRED]:
        assert not qdrant.collection_exists(old.collection)
    with Session(engine) as session:
        for model in (ChunkEmbedding, VersionIndexing):
            used = set(session.scalars(select(model.index_id)))
            assert used <= {states[IndexState.ACTIVE][0].id}


# --- Rebuilding -----------------------------------------------------------------


def test_a_rebuild_needs_no_new_embeddings(engine, qdrant, library, rebuild, find):
    (old,) = indexes(engine)[IndexState.ACTIVE]
    assert rebuild(NoEmbeddings()) == 3
    states = indexes(engine)
    assert [row.id for row in states[IndexState.RETIRED]] == [old.id]
    assert points(engine, qdrant) == expected(engine, library)
    assert_only_the_active_index_is_left(engine, qdrant)
    assert find()[0] == "Alpha"
    assert len(audited(engine, "knowledge.index_activated")) == 2


def test_a_rebuild_can_be_repeated(engine, qdrant, library, rebuild, find):
    for _ in range(3):
        assert rebuild(NoEmbeddings()) == 3
    assert points(engine, qdrant) == expected(engine, library)
    assert_only_the_active_index_is_left(engine, qdrant)
    assert find()[0] == "Alpha"


def test_a_rebuild_of_nothing(engine, qdrant, store, people, rebuild):
    assert rebuild() == 0
    assert points(engine, qdrant) == {}


def test_another_model_needs_a_rebuild(engine, qdrant, library, rebuild, make_worker, find):
    """Until then the worker and the search refuse to mix them."""
    with pytest.raises(knowledge_indexing.IndexMismatchError):
        make_worker(OtherModel()).run_once()
    with pytest.raises(SearchUnavailableError):
        find(embedder=OtherModel())
    assert rebuild(OtherModel()) == 3
    assert indexes(engine)[IndexState.ACTIVE][0].model == "another-model"
    assert find(embedder=OtherModel())[0] == "Alpha"
    with pytest.raises(SearchUnavailableError):
        find()  # and now the old model is refused
    make_worker(OtherModel()).run_once()
    assert_only_the_active_index_is_left(engine, qdrant)


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize(
    ("part", "method", "call"),
    [
        ("embedder", "embed_passages", 2),
        ("store", "create_collection", 1),
        ("store", "upsert", 1),
        ("store", "upsert", 3),
        ("store", "count", 3),
        ("store", "delete_collection", 1),
    ],
)
def test_a_rebuild_interrupted_partway(
    engine, qdrant, store, library, rebuild, find, part, method, moment, call
):
    """Searches go on, and the next rebuild finishes the work at once."""
    parts = {"embedder": OtherModel(), "store": store}
    parts[part] = Dying(parts[part], method, moment, call)
    with pytest.raises(CrashError):
        rebuild(**parts)
    is_swapped = method == "delete_collection"
    assert find(embedder=OtherModel() if is_swapped else FakeEmbedder())[0] == "Alpha"
    assert indexes(engine)[IndexState.ACTIVE][0].model == (
        "another-model" if is_swapped else FakeEmbedder.model
    )

    assert rebuild(OtherModel()) == 3
    assert points(engine, qdrant) == expected(engine, library)
    assert_only_the_active_index_is_left(engine, qdrant)
    assert find(embedder=OtherModel())[0] == "Alpha"


def test_an_interrupted_rebuild_keeps_its_embeddings(library, store, rebuild):
    made = []

    class Counting(OtherModel):
        def embed_passages(self, texts):
            made.append(len(texts))
            return super().embed_passages(texts)

    with pytest.raises(CrashError):
        rebuild(Counting(), Dying(store, "count", "before", 2))
    assert made == [2, 2]
    rebuild(Counting())
    assert made == [2, 2, 2]


def test_a_rebuild_whose_collection_was_lost_starts_again(
    engine, qdrant, store, library, rebuild, find
):
    with pytest.raises(CrashError):
        rebuild(store=Dying(store, "count", "after", 2))
    qdrant.delete_collection(indexes(engine)[IndexState.BUILDING][0].collection)
    assert rebuild() == 3
    assert points(engine, qdrant) == expected(engine, library)
    assert_only_the_active_index_is_left(engine, qdrant)


def test_an_interrupted_rebuild_copies_everything_again(engine, qdrant, store, library, rebuild):
    """Qdrant may have lost what an earlier attempt had already finished."""
    with pytest.raises(CrashError):
        rebuild(store=Dying(store, "count", "after", 3))
    (building,) = indexes(engine)[IndexState.BUILDING]
    for version in library:
        store.delete(building.collection, version.id)
    assert rebuild(NoEmbeddings()) == 3
    assert indexes(engine)[IndexState.ACTIVE][0].id == building.id
    assert points(engine, qdrant) == expected(engine, library)


def test_a_rebuild_may_fail_any_number_of_times(engine, qdrant, store, library, rebuild):
    """The five attempts are a rule for uploads, not for a rebuild."""
    for _ in range(knowledge_indexing.MAX_ATTEMPTS + 1):
        with pytest.raises(CrashError):
            rebuild(store=Dying(store, "upsert", "before", 1))
    assert rebuild() == 3
    assert points(engine, qdrant) == expected(engine, library)


def test_a_rebuild_uses_the_lowest_score_of_the_settings(engine, store, library, rebuild):
    """Also one that stopped before the setting was changed."""

    class Stricter(FakeEmbedder):
        min_score = 0.9

    with pytest.raises(CrashError):
        rebuild(store=Dying(store, "count", "after", 2))
    rebuild(Stricter())
    assert indexes(engine)[IndexState.ACTIVE][0].min_score == 0.9


def test_a_rebuild_keeps_the_embeddings_of_waiting_versions(
    engine, store, library, rebuild, make_worker, make_document, upload, approve, later
):
    version = upload(make_document("Delta"))
    approve(version)
    with pytest.raises(CrashError):
        make_worker(store=Dying(store, "upsert", "before", 1)).run_once()
    rebuild()
    later(timedelta(hours=1))
    make_worker(NoEmbeddings()).run_once()
    with Session(engine) as session:
        assert session.get(base.DocumentVersion, version.id).status is V.PUBLISHED


def test_a_rebuild_that_has_to_wait_too_long(library, rebuild, monkeypatch):
    def busy(*_):
        raise ConcurrentUpdateError

    monkeypatch.setattr(knowledge_rebuild, "_activate", busy)
    with pytest.raises(RebuildError) as error:
        rebuild()
    assert error.value.code == "busy"


def test_a_running_worker_uses_the_new_index(
    engine, qdrant, library, rebuild, make_worker, make_document, upload, approve
):
    worker = make_worker()
    worker.run_once()
    rebuild()
    version = upload(make_document("Delta"))
    approve(version)
    worker.run_once()
    assert points(engine, qdrant) == expected(engine, [*library, version])


@pytest.mark.parametrize("kind", ["qdrant", "embeddings"])
def test_a_rebuild_that_fails_leaves_the_old_index_in_use(
    engine, library, rebuild, find, away, kind
):
    class Failing(OtherModel):
        def embed_passages(self, texts):
            raise EmbeddingError

    options, code = {
        "qdrant": ({"store": away}, "search_index_unavailable"),
        "embeddings": ({"embedder": Failing()}, "embedding_unavailable"),
    }[kind]
    with pytest.raises(RebuildError) as error:
        rebuild(**options)
    assert error.value.code == code
    assert find()[0] == "Alpha"


def test_two_rebuilds_at_once(engine, qdrant, store, library, rebuild):
    refused = []

    class Second(VectorStore):
        def upsert(self, *args):
            super().upsert(*args)
            if not refused:
                with pytest.raises(RebuildError) as error:
                    rebuild()
                refused.append(error.value.code)

    assert rebuild(store=Second(qdrant)) == 3
    assert refused == ["already_running"]
    assert points(engine, qdrant) == expected(engine, library)


def during_the_rebuild(qdrant, change, method="upsert"):
    """A store that does something once, when the first passages have been copied."""
    done = []

    class Changing(VectorStore):
        def __getattribute__(self, name):
            real = super().__getattribute__(name)
            if name != method:
                return real

            def call(*args):
                result = real(*args)
                if not done:
                    done.append(True)
                    change()
                return result

            return call

    return Changing(qdrant)


@pytest.mark.parametrize("position", [0, 2])
def test_a_removal_during_a_rebuild(
    engine, qdrant, library, rebuild, make_worker, do, people, find, position
):
    """Of the document being copied, and of one that is not copied yet."""
    gone = library[position]
    title = ["Alpha", "Beta", "Gamma"][position]

    def remove():
        do(people.other, documents.remove_document, gone.document_id)
        assert title not in find(f"The {title} rule")  # at once, in the old index

    assert rebuild(store=during_the_rebuild(qdrant, remove)) == 2
    assert title not in find(f"The {title} rule")
    make_worker().run_once()
    rest = [version for version in library if version is not gone]
    assert points(engine, qdrant) == expected(engine, rest)
    assert_only_the_active_index_is_left(engine, qdrant)


def test_a_new_version_published_during_a_rebuild(
    engine, qdrant, store, library, rebuild, make_worker, upload, approve, find
):
    first = library[0]

    def replace():
        second.append(upload(first.document_id, "# Alpha\nThe Alpha rule is new."))
        approve(second[0])
        make_worker(store=VectorStore(qdrant)).run_once()
        assert find()[0] == "Alpha"

    second = []
    assert rebuild(store=during_the_rebuild(qdrant, replace)) == 3
    assert find()[0] == "Alpha"
    make_worker().run_once()
    assert points(engine, qdrant) == expected(engine, [second[0], *library[1:]])
    assert_only_the_active_index_is_left(engine, qdrant)


@pytest.mark.parametrize("old_is_deleted", [True, False])
def test_an_upload_that_is_indexed_when_the_index_is_replaced(
    engine,
    qdrant,
    library,
    rebuild,
    make_worker,
    make_document,
    upload,
    approve,
    monkeypatch,
    old_is_deleted,
):
    """The worker must not publish it into the old index: it would never be found."""
    version = upload(make_document("Delta"))
    approve(version)

    class Slow(VectorStore):
        def count(self, *args):
            result = super().count(*args)
            if not rebuilt:
                rebuilt.append(True)
                with monkeypatch.context() as patch:
                    if not old_is_deleted:  # the moment before, or a Qdrant that is away
                        patch.setattr(knowledge_rebuild, "drop_retired", lambda *_: None)
                    rebuild(store=VectorStore(qdrant))
            return result

    rebuilt = []
    make_worker(store=Slow(qdrant)).run_once()
    with Session(engine) as session:
        assert session.get(base.DocumentVersion, version.id).status is V.INDEXING
    make_worker().run_once()
    assert points(engine, qdrant) == expected(engine, [*library, version])
    assert_only_the_active_index_is_left(engine, qdrant)


def test_nobody_finds_more_while_a_rebuild_runs(
    engine, qdrant, library, rebuild, make_worker, find, password_hash, do, people
):
    """A customer, while documents for staff are copied, at every step."""
    with Session(engine, expire_on_commit=False) as session:
        customer = User(
            email="c@example.com",
            full_name="C",
            password_hash=password_hash,
            roles=[get_role(session, RoleName.CUSTOMER)],
        )
        session.add(customer)
        session.commit()
    seen = []

    class Watching(VectorStore):
        def __getattribute__(self, name):
            if name in ("create_collection", "upsert", "count", "delete_collection"):
                seen.append((find(user=customer), find(user=people.other)[0]))
            return super().__getattribute__(name)

    rebuild(store=Watching(qdrant))
    assert len(seen) > 6 and all(found == ([], "Alpha") for found in seen)


def test_a_rebuild_never_sends_real_documents_out(engine, store, people, library, rebuild):  # D41
    with Session(engine) as session:
        document = make_real_document(session, people.uploader, "Real")
        make_version(session, document, people.uploader, V.PUBLISHED)
        session.commit()
    sent = []

    class Outside(OtherModel):
        leaves_our_systems = True

        def embed_passages(self, texts):
            sent.extend(texts)
            return super().embed_passages(texts)

    with pytest.raises(RebuildError) as error:
        rebuild(Outside())
    assert error.value.code == "real_data_not_allowed"
    assert not [text for text in sent if "Real" in text]


# --- Repairing ------------------------------------------------------------------


def test_the_worker_puts_back_what_qdrant_lost(engine, qdrant, store, library, make_worker, find):
    (index,) = indexes(engine)[IndexState.ACTIVE]
    store.delete(index.collection, library[0].id)
    lost_one = next(iter(passages(engine, library[1])))
    qdrant.delete(index.collection, [lost_one], wait=True)
    assert "Alpha" not in find()
    make_worker(NoEmbeddings()).run_once()
    assert points(engine, qdrant) == expected(engine, library)
    assert find()[0] == "Alpha"


def test_the_worker_deletes_what_does_not_belong_there(
    engine, qdrant, store, library, make_worker, do, people
):
    (index,) = indexes(engine)[IndexState.ACTIVE]
    do(people.other, documents.remove_document, library[2].document_id)
    make_worker().run_once()
    vector = FakeEmbedder().embed_question("The Alpha rule")
    # Points of a removed version, of one nobody knows, and unknown ones of a known one.
    for version_id in (library[2].id, uuid4(), library[0].id):
        store.upsert(index.collection, version_id, [(uuid4(), vector)])
    make_worker().run_once()
    assert points(engine, qdrant) == expected(engine, library[:2])


def test_the_worker_rebuilds_an_index_that_was_lost(engine, qdrant, library, make_worker, find):
    (index,) = indexes(engine)[IndexState.ACTIVE]
    qdrant.delete_collection(index.collection)
    with pytest.raises(SearchUnavailableError):
        find()
    make_worker(NoEmbeddings()).run_once()
    assert points(engine, qdrant) == expected(engine, library)
    assert_only_the_active_index_is_left(engine, qdrant)
    assert find()[0] == "Alpha"


def test_a_lost_index_never_looks_complete_while_it_is_filled(
    engine, qdrant, library, make_worker, find
):
    qdrant.delete_collection(indexes(engine)[IndexState.ACTIVE][0].collection)
    answers = []

    def look():
        with pytest.raises(SearchUnavailableError):
            find()
        answers.append(True)

    make_worker(store=during_the_rebuild(qdrant, look)).run_once()
    assert answers == [True] and find()[0] == "Alpha"


def test_the_comparison_runs_after_a_start_and_then_every_hour(
    engine, qdrant, store, library, make_worker, later, away, monkeypatch
):
    (index,) = indexes(engine)[IndexState.ACTIVE]
    worker = make_worker()
    worker.run_once()
    store.delete(index.collection, library[0].id)
    worker.run_once()
    assert str(library[0].id) not in points(engine, qdrant)
    later(knowledge_worker.REPAIR_EVERY - timedelta(minutes=1))
    worker.run_once()
    assert str(library[0].id) not in points(engine, qdrant)
    later(timedelta(minutes=1))
    worker.run_once()
    assert points(engine, qdrant) == expected(engine, library)


def test_a_comparison_that_fails_is_tried_again_soon(
    engine, qdrant, store, library, make_worker, away, monkeypatch
):
    monkeypatch.setattr("app.worker.SKIP_SECONDS", 0)
    store.delete(indexes(engine)[IndexState.ACTIVE][0].collection, library[0].id)
    worker = make_worker(store=away)
    worker.run_once()
    worker._store = store  # Qdrant is back
    worker.run_once()
    assert points(engine, qdrant) == expected(engine, library)


def test_a_document_removed_while_it_is_put_back(
    engine, qdrant, store, library, make_worker, do, people, find
):
    (index,) = indexes(engine)[IndexState.ACTIVE]
    store.delete(index.collection, library[0].id)

    def remove():
        do(people.other, documents.remove_document, library[0].document_id)
        make_worker(store=VectorStore(qdrant)).run_once()  # and its points are cleaned up

    make_worker(store=during_the_rebuild(qdrant, remove)).run_once()
    assert "Alpha" not in find()
    make_worker().run_once()
    assert points(engine, qdrant) == expected(engine, library[1:])


# --- The command ----------------------------------------------------------------


@pytest.fixture
def run_command(engine, monkeypatch, capsys, store):
    monkeypatch.setattr(cli, "build_engine", lambda _: engine)

    def run(settings):
        monkeypatch.setattr(cli, "get_settings", lambda: settings)
        monkeypatch.setattr("sys.argv", ["app.cli", "rebuild-index"])
        cli.main()
        return capsys.readouterr().out

    return run


def test_the_command(engine, qdrant, library, run_command):
    assert "holds 3 documents" in run_command(base.search_settings())
    assert points(engine, qdrant) == expected(engine, library)


def test_the_command_says_why_it_stopped(library, run_command):
    with pytest.raises(SystemExit, match="Embeddings are off"):
        run_command(base.make_settings())
    with pytest.raises(SystemExit, match="search_index_unavailable.*Run this again"):
        run_command(base.search_settings(qdrant_url="http://127.0.0.1:1"))
