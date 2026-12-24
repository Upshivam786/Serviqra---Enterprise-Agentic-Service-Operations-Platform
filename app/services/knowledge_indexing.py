"""Approving a version and making it searchable (Phase 4 design, section 6).

An approval only changes the status. The knowledge worker then does the rest,
in steps that can each be repeated:

1. make the missing embeddings and save them in PostgreSQL;
2. copy them to Qdrant and wait until they are applied;
3. publish the version and replace the old one, in one transaction;
4. delete the points of versions that are no longer needed.

What may be found is decided by the status in PostgreSQL alone. So a crash
anywhere leaves at most points that no search includes, or a version that is not
published yet.
"""

import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    DocumentVersion,
    IndexingState,
    IndexState,
    SearchIndex,
    VersionIndexing,
    VersionStatus,
)
from app.repositories import cases as case_repository
from app.repositories import documents as document_repository
from app.repositories import knowledge_index as index_repository
from app.services import audit, knowledge_policy
from app.services.case_assignment import case_change
from app.services.case_policy import CallerContext
from app.services.documents import VersionView, changing_version, record_version, version_view
from app.services.embeddings import Embedder, EmbeddingError, may_embed
from app.services.errors import KnowledgeSearchOffError
from app.services.knowledge_policy import MAX_ATTEMPTS, DocumentFacts, VersionFacts
from app.services.text_splitter import SPLITTER_VERSION
from app.services.vector_store import VectorStore, VectorStoreError

logger = logging.getLogger(__name__)

BATCH_SIZE = 100
# One attempt belongs to one worker for this long after its last progress.
CLAIM = timedelta(minutes=5)
RETRY_DELAYS = tuple(timedelta(seconds=seconds) for seconds in (30, 120, 600, 1800))


class IndexMismatchError(Exception):
    """The settings ask for other embeddings than those of the active index."""


class _ClaimLostError(Exception):
    """The version was given up, or another worker took over."""


@dataclass
class _Claim:
    """Belongs to this attempt while the row still holds the time it wrote last."""

    version_id: UUID
    index: SearchIndex
    until: datetime

    def lock(self, session: Session) -> tuple[DocumentVersion, VersionIndexing]:
        version = document_repository.lock_version(session, self.version_id)
        work = index_repository.get_work(session, self.version_id, self.index.id)
        if work is None or work.next_attempt_at != self.until:
            raise _ClaimLostError
        return version, work


# --- For administrators ---------------------------------------------------------


def approve_version(
    session: Session,
    caller: CallerContext,
    document_id: UUID,
    number: int,
    *,
    embeddings_on: bool,
) -> VersionView:
    """Allow a reviewed version to be published. Only its uploader can (D42)."""
    with changing_version(session, caller, document_id, number) as (caller, document, version):
        denial = knowledge_policy.deny_approve(
            caller, DocumentFacts.of(document), VersionFacts.of(version)
        )
        if denial:
            raise denial
        if not embeddings_on:
            raise KnowledgeSearchOffError  # it would wait for ever
        version.status = VersionStatus.INDEXING
        version.approved_by_user_id = caller.user_id
        version.approved_at = case_repository.clock(session)
        record_version(session, caller.user_id, "document.version_approved", version)
    return version_view(version, None, version.approved_at)


def retry_version(
    session: Session,
    caller: CallerContext,
    document_id: UUID,
    number: int,
    *,
    embeddings_on: bool,
) -> VersionView:
    """Start the attempts again, after every one of them failed."""
    with changing_version(session, caller, document_id, number) as (caller, _, version):
        now = case_repository.clock(session)
        work = index_repository.lock_work(session, version.id)
        stuck = work is not None and knowledge_policy.needs_attention(
            work.state, work.attempts, work.next_attempt_at, now
        )
        denial = knowledge_policy.deny_retry(
            caller, VersionFacts.of(version), needs_attention=stuck
        )
        if denial:
            raise denial
        if not embeddings_on:
            raise KnowledgeSearchOffError
        work.attempts, work.next_attempt_at, work.failure_code = 0, None, None
        record_version(session, caller.user_id, "document.version_retried", version)
    return version_view(version, work, now)


# --- For the knowledge worker ---------------------------------------------------


def open_index(session: Session, embedder: Embedder) -> SearchIndex:
    """The active index, created the first time. Never one with other embeddings."""
    index = index_repository.active(session)
    if index is None:
        try:
            with case_change(session):
                index = SearchIndex(
                    provider=embedder.provider,
                    model=embedder.model,
                    dimensions=embedder.dimensions,
                    splitter_version=SPLITTER_VERSION,
                    min_score=embedder.min_score,
                    state=IndexState.ACTIVE,
                )
                session.add(index)
                session.flush()
                audit.record(
                    session,
                    action="knowledge.index_activated",
                    entity_type="search_index",
                    entity_id=index.id,
                    details={
                        "provider": index.provider,
                        "model": index.model,
                        "dimensions": index.dimensions,
                    },
                )
        except IntegrityError:  # another worker was faster
            index = index_repository.active(session)
    wanted = (embedder.provider, embedder.model, embedder.dimensions, SPLITTER_VERSION)
    if (index.provider, index.model, index.dimensions, index.splitter_version) != wanted:
        raise IndexMismatchError
    return index


def index_version(
    session: Session,
    embedder: Embedder,
    store: VectorStore,
    index: SearchIndex,
    version_id: UUID,
    *,
    on_progress: Callable[[], None] = lambda: None,
) -> None:
    """One attempt at steps 1 to 3 for an approved version."""
    claim = _claim(session, embedder, index, version_id)
    if claim is None:
        return

    def progress() -> None:
        _extend(session, claim)
        on_progress()

    try:
        _embed(session, embedder, index, version_id, progress)
        _copy(session, store, index, version_id, progress)
        _publish(session, claim)
    except _ClaimLostError:
        _release(session, claim)
    except EmbeddingError:
        _fail(session, claim, "embedding_unavailable")
    except VectorStoreError:
        _fail(session, claim, "search_index_unavailable")


def delete_points(
    session: Session, store: VectorStore, index: SearchIndex, version_id: UUID
) -> None:
    """Step 4. The row goes last, so a crash before that only repeats the deletion."""
    store.delete(index.collection, version_id)
    with case_change(session):
        # Checked again by the query: nobody may have started working on it.
        index_repository.delete_finished_work(
            session, version_id, index.id, case_repository.clock(session)
        )


def _claim(
    session: Session, embedder: Embedder, index: SearchIndex, version_id: UUID
) -> _Claim | None:
    with case_change(session):
        version = document_repository.lock_version(session, version_id)
        if version is None or version.status is not VersionStatus.INDEXING:
            return None
        now = case_repository.clock(session)
        work = index_repository.start_work(session, version_id, index.id)
        waits = work.next_attempt_at is not None and work.next_attempt_at > now
        if work.state is IndexingState.READY or waits or work.attempts >= MAX_ATTEMPTS:
            return None
        document = document_repository.get(session, version.document_id)
        if not may_embed(embedder, is_sample=document.is_sample):
            work.attempts, work.next_attempt_at = MAX_ATTEMPTS, None
            work.failure_code = "real_data_not_allowed"
            return None
        work.attempts += 1
        work.next_attempt_at, work.failure_code = now + CLAIM, None
    return _Claim(version_id, index, now + CLAIM)


def _extend(session: Session, claim: _Claim) -> None:
    """Before each slow call. It commits, so no transaction is open during one."""
    with case_change(session):
        version, work = claim.lock(session)
        if version.status is not VersionStatus.INDEXING:
            raise _ClaimLostError
        until = case_repository.clock(session) + CLAIM
        work.next_attempt_at = until
    claim.until = until


def _embed(
    session: Session,
    embedder: Embedder,
    index: SearchIndex,
    version_id: UUID,
    progress: Callable[[], None],
) -> None:
    title = document_repository.title_of(session, version_id)
    after = -1
    while chunks := index_repository.not_embedded_after(
        session, version_id, index.id, after, BATCH_SIZE
    ):
        after = chunks[-1].position
        progress()
        # With title and section, so that "30 days" is found under "Return window".
        vectors = embedder.embed_passages(
            [f"{title}\n{chunk.section}\n{chunk.text}" for chunk in chunks]
        )
        if [len(vector) for vector in vectors] != [index.dimensions] * len(chunks):
            raise EmbeddingError
        with case_change(session):
            index_repository.save_embeddings(
                session, index.id, {c.id: v for c, v in zip(chunks, vectors, strict=True)}
            )


def _copy(
    session: Session,
    store: VectorStore,
    index: SearchIndex,
    version_id: UUID,
    progress: Callable[[], None],
) -> None:
    progress()
    if not store.has_collection(index.collection):
        if index_repository.has_ready_versions(session, index.id):
            # Qdrant lost its data. An index with this version alone would look
            # complete, so it stays missing until everything is put back.
            raise VectorStoreError
        progress()
    # Also when it exists: a crash may have come before its last part.
    store.create_collection(index.collection, index.dimensions)
    copied, after = 0, -1
    while batch := index_repository.embedded_after(
        session, version_id, index.id, after, BATCH_SIZE
    ):
        progress()
        store.upsert(index.collection, version_id, [(id_, vector) for id_, _, vector in batch])
        copied, after = copied + len(batch), batch[-1][1]
    progress()
    if copied == 0 or store.count(index.collection, version_id) != copied:
        raise VectorStoreError


def _publish(session: Session, claim: _Claim) -> None:
    version_id = claim.version_id
    with case_change(session):
        document_id = session.get_one(DocumentVersion, version_id).document_id
        document = document_repository.lock(session, document_id)
        version, work = claim.lock(session)
        if not knowledge_policy.may_publish(DocumentFacts.of(document), version.status):
            raise _ClaimLostError  # removed or discarded at the last moment
        old = document_repository.published_version(session, document_id)
        if old is not None:
            old.status = VersionStatus.REPLACED
            session.flush()  # there is never more than one published version
        version.status = VersionStatus.PUBLISHED
        work.state, work.next_attempt_at, work.failure_code = IndexingState.READY, None, None
        replaced = {"replaced_version": old.number if old else None}
        record_version(session, None, "document.version_published", version, replaced)
    logger.info("document version published", extra={"version_id": str(version_id)})


def _release(session: Session, claim: _Claim) -> None:
    """Let the points be deleted now, instead of once the claim has run out."""
    with suppress(_ClaimLostError), case_change(session):
        _, work = claim.lock(session)
        work.next_attempt_at = None


def _fail(session: Session, claim: _Claim, code: str) -> None:
    try:
        with case_change(session):
            _, work = claim.lock(session)
            work.failure_code = code
            work.next_attempt_at = _next_attempt(work.attempts, case_repository.clock(session))
            attempts = work.attempts
    except _ClaimLostError:
        return  # another worker is on it
    logger.warning(
        "document version not indexed",
        extra={"version_id": str(claim.version_id), "failure_code": code, "attempts": attempts},
    )


def _next_attempt(attempts: int, now: datetime) -> datetime | None:
    return None if attempts >= MAX_ATTEMPTS else now + RETRY_DELAYS[attempts - 1]
