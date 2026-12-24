"""Queries on search indexes, embeddings and the work of indexing versions."""

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import Row, and_, delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import (
    ChunkEmbedding,
    DocumentChunk,
    DocumentVersion,
    IndexingState,
    IndexState,
    SearchIndex,
    VersionIndexing,
    VersionStatus,
)

_NEEDED = (VersionStatus.INDEXING, VersionStatus.PUBLISHED)


def active(session: Session) -> SearchIndex | None:
    return session.scalar(select(SearchIndex).where(SearchIndex.state == IndexState.ACTIVE))


def get_work(session: Session, version_id: UUID, index_id: UUID) -> VersionIndexing | None:
    return session.get(VersionIndexing, (version_id, index_id), populate_existing=True)


def lock_work(session: Session, version_id: UUID) -> VersionIndexing | None:
    """The version's work for the active index."""
    return session.scalar(
        select(VersionIndexing)
        .join(SearchIndex, SearchIndex.id == VersionIndexing.index_id)
        .where(VersionIndexing.version_id == version_id, SearchIndex.state == IndexState.ACTIVE)
        .with_for_update(of=VersionIndexing)
        .execution_options(populate_existing=True)
    )


def work_of(session: Session, version_ids: Collection[UUID]) -> Mapping[UUID, VersionIndexing]:
    """By version, for the active index."""
    rows = session.scalars(
        select(VersionIndexing)
        .join(SearchIndex, SearchIndex.id == VersionIndexing.index_id)
        .where(VersionIndexing.version_id.in_(version_ids), SearchIndex.state == IndexState.ACTIVE)
        .execution_options(populate_existing=True)
    )
    return {row.version_id: row for row in rows}


def start_work(session: Session, version_id: UUID, index_id: UUID) -> VersionIndexing:
    """The row for this version and index, new or not. The version must be locked."""
    session.execute(
        insert(VersionIndexing)
        .values(version_id=version_id, index_id=index_id)
        .on_conflict_do_nothing()
    )
    return session.get_one(VersionIndexing, (version_id, index_id), populate_existing=True)


def waiting(
    session: Session,
    index_id: UUID,
    now: datetime,
    max_attempts: int,
    limit: int,
    skip: Collection[UUID],
) -> Sequence[UUID]:
    """Approved versions that can be indexed now, in the order of their approval."""
    is_due = or_(VersionIndexing.next_attempt_at.is_(None), VersionIndexing.next_attempt_at <= now)
    return session.scalars(
        select(DocumentVersion.id)
        .outerjoin(
            VersionIndexing,
            and_(
                VersionIndexing.version_id == DocumentVersion.id,
                VersionIndexing.index_id == index_id,
            ),
        )
        .where(
            DocumentVersion.status == VersionStatus.INDEXING,
            DocumentVersion.id.not_in(skip),
            or_(
                VersionIndexing.version_id.is_(None),
                and_(VersionIndexing.attempts < max_attempts, is_due),
            ),
        )
        .order_by(DocumentVersion.approved_at, DocumentVersion.id)
        .limit(limit)
    ).all()


def _is_finished(index_id: UUID, now: datetime) -> tuple:
    """Work for a version that is not needed any more, and that nobody is doing."""
    is_needed = exists().where(
        DocumentVersion.id == VersionIndexing.version_id, DocumentVersion.status.in_(_NEEDED)
    )
    return (
        VersionIndexing.index_id == index_id,
        ~is_needed,
        or_(VersionIndexing.next_attempt_at.is_(None), VersionIndexing.next_attempt_at <= now),
    )


def finished(
    session: Session, index_id: UUID, now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    """Versions whose points can be deleted."""
    return session.scalars(
        select(VersionIndexing.version_id)
        .where(*_is_finished(index_id, now), VersionIndexing.version_id.not_in(skip))
        .order_by(VersionIndexing.version_id)
        .limit(limit)
    ).all()


def delete_finished_work(session: Session, version_id: UUID, index_id: UUID, now: datetime) -> None:
    session.execute(
        delete(VersionIndexing)
        .where(VersionIndexing.version_id == version_id, *_is_finished(index_id, now))
        .execution_options(synchronize_session=False)
    )


def has_ready_versions(session: Session, index_id: UUID) -> bool:
    query = select(
        exists().where(
            VersionIndexing.index_id == index_id, VersionIndexing.state == IndexingState.READY
        )
    )
    return bool(session.scalar(query))


def not_embedded_after(
    session: Session, version_id: UUID, index_id: UUID, position: int, limit: int
) -> Sequence[DocumentChunk]:
    has_embedding = exists().where(
        ChunkEmbedding.chunk_id == DocumentChunk.id, ChunkEmbedding.index_id == index_id
    )
    return session.scalars(
        select(DocumentChunk)
        .where(
            DocumentChunk.version_id == version_id,
            DocumentChunk.position > position,
            ~has_embedding,
        )
        .order_by(DocumentChunk.position)
        .limit(limit)
    ).all()


def save_embeddings(session: Session, index_id: UUID, vectors: Mapping[UUID, list[float]]) -> None:
    """Those another worker saved first are kept."""
    rows = [
        {"chunk_id": chunk_id, "index_id": index_id, "vector": vector}
        for chunk_id, vector in vectors.items()
    ]
    session.execute(insert(ChunkEmbedding).values(rows).on_conflict_do_nothing())


def embedded_after(
    session: Session, version_id: UUID, index_id: UUID, position: int, limit: int
) -> Sequence[Row[tuple[UUID, int, list[float]]]]:
    """The next passages as (ID, position, vector)."""
    return session.execute(
        select(DocumentChunk.id, DocumentChunk.position, ChunkEmbedding.vector)
        .join(ChunkEmbedding, ChunkEmbedding.chunk_id == DocumentChunk.id)
        .where(
            DocumentChunk.version_id == version_id,
            ChunkEmbedding.index_id == index_id,
            DocumentChunk.position > position,
        )
        .order_by(DocumentChunk.position)
        .limit(limit)
    ).all()
