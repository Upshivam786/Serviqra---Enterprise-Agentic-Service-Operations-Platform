"""Rebuilding and repairing the copies in Qdrant (Phase 4 design, section 6).

A rebuild fills a new collection from PostgreSQL while searches use the old one,
and swaps them in one transaction once every published version is in it. Nobody
can find more than before at any moment: PostgreSQL alone decides that.
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import DocumentVersion, IndexState, SearchIndex
from app.repositories import documents as document_repository
from app.repositories import knowledge_index as index_repository
from app.services import knowledge_indexing
from app.services.case_assignment import case_change
from app.services.embeddings import Embedder, describes, may_embed
from app.services.errors import ConcurrentUpdateError
from app.services.vector_store import VectorStore, VectorStoreError

logger = logging.getLogger(__name__)

_LOCK = 4_606_001  # any fixed number that nothing else uses as an advisory lock


class RebuildError(Exception):
    """The rebuild stopped, and the old index is still in use. It can be run again."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _nothing() -> None:
    return None


def rebuild(
    session: Session,
    embedder: Embedder,
    store: VectorStore,
    *,
    on_progress: Callable[[], None] = _nothing,
) -> int:
    """Replace the active index by a new one. Returns the number of versions in it.

    Run again after a crash or an error, it goes on with the embeddings it has.
    """
    with _alone(session):
        try:
            index = _start(session, embedder, store)
            while not _activate(session, index):
                for version_id in index_repository.published_not_ready(session, index.id):
                    _check_allowed(session, embedder, version_id)
                    failure = knowledge_indexing.refill_version(
                        session, embedder, store, index, version_id, on_progress=on_progress
                    )
                    if failure:
                        raise RebuildError(failure)
        except VectorStoreError:
            raise RebuildError("search_index_unavailable") from None
        except ConcurrentUpdateError:
            raise RebuildError("busy") from None
        count = len(index_repository.published(session))
        session.commit()
        logger.info("search index rebuilt", extra={"index_id": str(index.id), "versions": count})
        try:
            drop_retired(session, store)
        except VectorStoreError:
            # The new index works. The knowledge worker tries this again.
            logger.warning("old search index not deleted yet")
    return count


def repair(
    session: Session,
    embedder: Embedder,
    store: VectorStore,
    index: SearchIndex,
    *,
    on_progress: Callable[[], None] = _nothing,
) -> None:
    """Compare Qdrant with PostgreSQL, put back what is missing and delete what is not needed."""
    session.commit()
    if not store.has_collection(index.collection):
        if index_repository.has_ready_versions(session, index.id):
            # Filled again step by step, it would look complete before it is.
            rebuild(session, embedder, store, on_progress=on_progress)
        return
    repaired = 0
    for version_id in index_repository.published(session):
        expected = index_repository.chunk_ids(session, version_id)
        session.commit()
        on_progress()
        if store.chunk_ids(index.collection, version_id) != expected:
            knowledge_indexing.copy_points(
                session, store, index, version_id, lambda: (session.commit(), on_progress())
            )
            repaired += 1
    # Read first, then checked: nobody starts to work on a version that has ended.
    present = store.version_ids(index.collection)
    leftover = index_repository.without_need(session, index.id, present)
    session.commit()
    for version_id in leftover:
        store.delete(index.collection, version_id)
        on_progress()
    drop_retired(session, store)
    if repaired or leftover:
        logger.warning(
            "search index repaired", extra={"refilled": repaired, "deleted": len(leftover)}
        )


def drop_retired(session: Session, store: VectorStore) -> None:
    """Delete what is left of indexes that are not used any more. Safe to repeat."""
    retired = index_repository.retired(session)
    session.commit()
    for index in retired:
        store.delete_collection(index.collection)
        with case_change(session):
            active = index_repository.active(session)
            if active is not None:
                # What still waits to be published need not be paid for again.
                for version_id in index_repository.not_published_yet(session):
                    index_repository.reuse_embeddings(session, version_id, active)
            index_repository.clear(session, index.id)


def _start(session: Session, embedder: Embedder, store: VectorStore) -> SearchIndex:
    """The index to fill: that of a rebuild that stopped, if it fits, or a new one."""
    index = index_repository.building(session)
    session.commit()
    if index and describes(embedder, index) and store.has_collection(index.collection):
        with case_change(session):
            # Qdrant may have lost something since. Copying again costs little.
            index_repository.forget_progress(session, index.id)
            index.min_score = embedder.min_score  # may have been changed since
        return index
    with case_change(session):
        if index:
            index.state = IndexState.RETIRED
            session.flush()
        index = knowledge_indexing.new_index(session, embedder, IndexState.BUILDING)
    store.create_collection(index.collection, index.dimensions)
    return index


def _activate(session: Session, index: SearchIndex) -> bool:
    """Swap the indexes, unless a published version is still missing in the new one."""
    with case_change(session):
        # Nothing can be published into the old index from here on.
        in_use = index_repository.lock_in_use(session)
        building = in_use.get(IndexState.BUILDING)
        if building is None or building.id != index.id:
            raise RebuildError("superseded")
        if index_repository.published_not_ready(session, index.id):
            return False
        old = in_use.get(IndexState.ACTIVE)
        if old is not None:
            old.state = IndexState.RETIRED
            session.flush()  # there is never more than one active index
        building.state = IndexState.ACTIVE
        knowledge_indexing.record_activation(session, building)
    return True


def _check_allowed(session: Session, embedder: Embedder, version_id: UUID) -> None:
    version = session.get_one(DocumentVersion, version_id)
    document = document_repository.get(session, version.document_id)
    if not may_embed(embedder, is_sample=document.is_sample):
        raise RebuildError("real_data_not_allowed")


@contextmanager
def _alone(session: Session) -> Iterator[None]:
    """Only one rebuild at a time. The lock ends with its connection, so also with a crash."""
    with session.get_bind().connect() as connection:
        connection = connection.execution_options(isolation_level="AUTOCOMMIT")
        if not connection.scalar(select(func.pg_try_advisory_lock(_LOCK))):
            raise RebuildError("already_running")
        try:
            yield
        finally:
            connection.execute(select(func.pg_advisory_unlock(_LOCK)))
