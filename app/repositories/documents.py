"""Document queries. Services check permissions first.

`lock_*` functions lock the row until the transaction ends. Every transaction
takes the document before its version, which prevents deadlocks.
"""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import ColumnElement, Row, and_, func, or_, select
from sqlalchemy.orm import Session, defer, undefer

from app.models import (
    Document,
    DocumentChunk,
    DocumentReaders,
    DocumentRole,
    DocumentVersion,
    RoleName,
    VersionStatus,
)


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


def by_title(session: Session, title: str) -> Document | None:
    """The document with this title that is not removed."""
    return session.scalar(
        select(Document).where(
            func.lower(Document.title) == func.lower(title), Document.removed_at.is_(None)
        )
    )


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


def lock_shared(session: Session, version_ids: Collection[UUID]) -> None:
    """Keep these versions and who may read them as they are, until the transaction ends."""
    of_versions = select(DocumentVersion.document_id).where(DocumentVersion.id.in_(version_ids))
    for query in (
        select(Document.id).where(Document.id.in_(of_versions)).order_by(Document.id),
        select(DocumentVersion.id)
        .where(DocumentVersion.id.in_(version_ids))
        .order_by(DocumentVersion.id),
    ):
        session.execute(query.with_for_update(read=True)).all()


def published_version(session: Session, document_id: UUID) -> DocumentVersion | None:
    return session.scalar(
        select(DocumentVersion)
        .where(
            DocumentVersion.document_id == document_id,
            DocumentVersion.status == VersionStatus.PUBLISHED,
        )
        .execution_options(populate_existing=True)
    )


def _is_for(
    readers: Collection[DocumentReaders], roles: Collection[RoleName]
) -> ColumnElement[bool]:
    names_a_role = (
        select(DocumentRole.document_id)
        .where(DocumentRole.document_id == Document.id, DocumentRole.role.in_(roles))
        .exists()
    )
    return or_(
        Document.readers.in_(readers),
        and_(Document.readers == DocumentReaders.ROLES, names_a_role),
    )


def readable_versions(
    session: Session,
    scopes: Collection[tuple[Collection[DocumentReaders], Collection[RoleName]]],
    limit: int,
) -> Sequence[UUID]:
    """Published versions, at most `limit`, that are in every one of these scopes.

    A document is in a scope if it is for one of the readers, or names one of the roles.
    """
    if not scopes:
        return []
    return session.scalars(
        select(DocumentVersion.id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(
            DocumentVersion.status == VersionStatus.PUBLISHED,
            Document.removed_at.is_(None),
            *(_is_for(readers, roles) for readers, roles in scopes),
        )
        .limit(limit)
    ).all()


def passages(
    session: Session, chunk_ids: Collection[UUID]
) -> Sequence[Row[tuple[DocumentChunk, DocumentVersion, Document]]]:
    """Passages with their version and document, as they are now. Unknown IDs are left out."""
    return session.execute(
        select(DocumentChunk, DocumentVersion, Document)
        .join(DocumentVersion, DocumentVersion.id == DocumentChunk.version_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(DocumentChunk.id.in_(chunk_ids))
        .execution_options(populate_existing=True)
    ).all()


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
