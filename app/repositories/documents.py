"""Document queries. Services check permissions first.

`lock_*` functions lock the row until the transaction ends. Every transaction
takes the document before its version, which prevents deadlocks.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer, undefer

from app.models import Document, DocumentChunk, DocumentVersion, VersionStatus


def get(session: Session, document_id: UUID) -> Document | None:
    return session.get(Document, document_id)


def lock(session: Session, document_id: UUID) -> Document | None:
    return session.scalar(
        select(Document)
        .where(Document.id == document_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def is_title_taken(session: Session, title: str) -> bool:
    query = select(Document.id).where(
        func.lower(Document.title) == func.lower(title), Document.removed_at.is_(None)
    )
    return session.scalar(query) is not None


def list_page(session: Session, limit: int, offset: int) -> tuple[Sequence[Document], int]:
    """One page of every document, removed ones last, and the total."""
    documents = session.scalars(
        select(Document)
        .order_by(Document.removed_at.is_not(None), func.lower(Document.title), Document.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return documents, session.scalar(select(func.count()).select_from(Document)) or 0


def versions_of(session: Session, document_ids: Collection[UUID]) -> Sequence[DocumentVersion]:
    """Their versions, newest first, without files and texts."""
    return session.scalars(
        select(DocumentVersion)
        .where(DocumentVersion.document_id.in_(document_ids))
        .order_by(DocumentVersion.number.desc())
    ).all()


def get_version(
    session: Session, document_id: UUID, number: int, *, with_text: bool = False
) -> DocumentVersion | None:
    query = select(DocumentVersion).where(
        DocumentVersion.document_id == document_id, DocumentVersion.number == number
    )
    if with_text:
        query = query.options(undefer(DocumentVersion.extracted_text))
    return session.scalar(query.execution_options(populate_existing=True))


def lock_version(session: Session, version_id: UUID) -> DocumentVersion | None:
    return session.scalar(
        select(DocumentVersion)
        .where(DocumentVersion.id == version_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def published_version(session: Session, document_id: UUID) -> DocumentVersion | None:
    return session.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.document_id == document_id,
            DocumentVersion.status == VersionStatus.PUBLISHED,
        )
        .execution_options(populate_existing=True)
    )


def title_of(session: Session, version_id: UUID) -> str:
    """The title of the version's document."""
    query = select(Document.title).join(DocumentVersion, DocumentVersion.document_id == Document.id)
    return session.scalars(query.where(DocumentVersion.id == version_id)).one()


def content(session: Session, version_id: UUID) -> bytes | None:
    return session.scalar(select(DocumentVersion.content).where(DocumentVersion.id == version_id))


def chunks(session: Session, version_id: UUID) -> Sequence[DocumentChunk]:
    """Where the passages are. Their text is part of the version's."""
    return session.scalars(
        select(DocumentChunk)
        .options(defer(DocumentChunk.text, raiseload=True))
        .where(DocumentChunk.version_id == version_id)
        .order_by(DocumentChunk.position)
    ).all()


def unread(session: Session, limit: int, skip: Collection[UUID]) -> Sequence[UUID]:
    """Uploaded versions whose files were not read yet, oldest first."""
    return session.scalars(
        select(DocumentVersion.id)
        .where(DocumentVersion.status == VersionStatus.UPLOADED, DocumentVersion.id.not_in(skip))
        .order_by(DocumentVersion.created_at, DocumentVersion.id)
        .limit(limit)
    ).all()
