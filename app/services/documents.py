"""Documents for knowledge search: create, upload, read, review and discard (Phase 4).

knowledge_policy decides; this module reads the facts under row locks and saves
each change with its audit record in one transaction. Titles, texts and file
contents never go into the audit records or the logs.
"""

import logging
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import Settings
from app.models import (
    Document,
    DocumentChunk,
    DocumentReaders,
    DocumentRole,
    DocumentVersion,
    MediaType,
    RoleName,
    VersionIndexing,
    VersionStatus,
)
from app.models.knowledge import MAX_TITLE_LENGTH
from app.repositories import cases as case_repository
from app.repositories import documents as document_repository
from app.repositories import knowledge_index as index_repository
from app.services import audit, document_files, knowledge_policy, text_splitter
from app.services.caller import reload_caller_context
from app.services.case_assignment import case_change
from app.services.case_policy import CallerContext
from app.services.document_files import UnreadableFileError
from app.services.errors import (
    DocumentNotFoundError,
    DocumentPermissionError,
    DuplicateVersionError,
    InvalidReadersError,
    InvalidTitleError,
    StaleDocumentError,
    TitleTakenError,
    VersionInProgressError,
)
from app.services.knowledge_policy import DocumentFacts, VersionFacts

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VersionView:
    version: DocumentVersion
    needs_attention: bool  # every attempt to index it failed
    indexing_failure_code: str | None  # of the last attempt


@dataclass(frozen=True)
class DocumentView:
    document: Document
    versions: Sequence[VersionView]  # newest first


@dataclass(frozen=True)
class DocumentPage:
    documents: Sequence[DocumentView]
    total: int


@dataclass(frozen=True)
class VersionReview:
    document: Document
    version: VersionView
    text: str | None  # until the file was read, or if it could not be
    passages: Sequence[DocumentChunk]


# --- Creating and uploading -----------------------------------------------------


def create_document(
    session: Session,
    caller: CallerContext,
    *,
    title: str,
    readers: DocumentReaders,
    roles: Collection[RoleName],
    is_sample: bool,
) -> DocumentView:
    _refuse_if(knowledge_policy.deny_manage(caller))
    _refuse_if(knowledge_policy.deny_real_data(is_sample=is_sample))
    title = title.strip()
    # Nothing invisible: two titles that look the same must be the same.
    is_one_clean_line = document_files.clean(title) == title and "\n" not in title
    if not title or len(title) > MAX_TITLE_LENGTH or not is_one_clean_line:
        raise InvalidTitleError
    if not knowledge_policy.are_valid_readers(readers, roles):
        raise InvalidReadersError
    try:
        with case_change(session):
            caller = _reload(session, caller)
            if document_repository.is_title_taken(session, title):
                raise TitleTakenError
            document = Document(
                title=title,
                readers=readers,
                is_sample=is_sample,
                created_by_user_id=caller.user_id,
                reader_roles=[DocumentRole(role=role) for role in sorted(set(roles))],
            )
            session.add(document)
            session.flush()
            details = {
                "readers": readers.value,
                "roles": sorted(set(roles)),
                "is_sample": is_sample,
            }
            _record(session, caller.user_id, "document.created", document.id, details)
    except IntegrityError as exc:
        if "uq_documents_title_not_removed" in str(exc.orig):  # created at the same moment
            raise TitleTakenError from None
        raise
    return DocumentView(document=document, versions=[])


def check_upload(session: Session, caller: CallerContext, document_id: UUID) -> None:
    """Whether a file may be sent. Called before any of it is received."""
    _refuse_if(knowledge_policy.deny_manage(caller))
    document = document_repository.get(session, document_id)
    if document is None:
        raise DocumentNotFoundError
    _refuse_if(knowledge_policy.deny_upload(caller, DocumentFacts.of(document)))
    # A slow upload must not keep a database connection busy.
    session.commit()


def upload_version(
    session: Session,
    caller: CallerContext,
    document_id: UUID,
    *,
    media_type: MediaType,
    content: bytes,
) -> VersionView:
    """Save a file as the document's next version. The knowledge worker reads it later."""
    _refuse_if(knowledge_policy.deny_manage(caller))
    document_files.check_type(media_type, content)
    digest = sha256(content).hexdigest()
    with case_change(session):
        document = document_repository.lock(session, document_id)
        caller = _reload(session, caller)
        if document is None:
            raise DocumentNotFoundError
        _refuse_if(knowledge_policy.deny_upload(caller, DocumentFacts.of(document)))
        versions = document_repository.versions_of(session, [document_id])
        if any(version.status in knowledge_policy.IN_PROGRESS for version in versions):
            raise VersionInProgressError
        if any(v.status is VersionStatus.PUBLISHED and v.sha256 == digest for v in versions):
            raise DuplicateVersionError
        version = DocumentVersion(
            document_id=document_id,
            number=versions[0].number + 1 if versions else 1,
            media_type=media_type,
            size_bytes=len(content),
            sha256=digest,
            content=content,
            uploaded_by_user_id=caller.user_id,
        )
        session.add(version)
        session.flush()
        record_version(session, caller.user_id, "document.version_uploaded", version)
    return VersionView(version, needs_attention=False, indexing_failure_code=None)


def read_version(session: Session, settings: Settings, version_id: UUID) -> None:
    """Take the text out of an uploaded file, for the review. Run by the knowledge worker.

    Safe to repeat, and to run twice at once: only the first result is saved.
    """
    row = session.get(DocumentVersion, version_id, populate_existing=True)
    if row is None or row.status is not VersionStatus.UPLOADED:
        session.rollback()
        return
    media_type = row.media_type
    content = document_repository.content(session, version_id)
    session.rollback()  # reading takes long, so nothing is locked meanwhile

    failure, extracted, passages = None, None, []
    try:
        extracted = document_files.extract(media_type, content, settings)
        passages = text_splitter.split(extracted.text, media_type)
        # Thousands of tiny sections would keep the worker busy for very long.
        if len(passages) > settings.knowledge_max_passages:
            raise UnreadableFileError("file_too_long")
    except UnreadableFileError as exc:
        failure = exc.code

    with case_change(session):
        version = document_repository.lock_version(session, version_id)
        if version.status is not VersionStatus.UPLOADED:
            return  # discarded or removed meanwhile, or read by another worker
        if failure:
            version.status, version.failure_code = VersionStatus.FAILED, failure
            record_version(session, None, "document.version_failed", version)
        else:
            session.add_all(
                DocumentChunk(
                    version_id=version_id,
                    position=position,
                    section=passage.section,
                    page=passage.page,
                    start_offset=passage.start,
                    end_offset=passage.end,
                    text=passage.text,
                )
                for position, passage in enumerate(passages)
            )
            session.flush()  # the passages first: they are refused once in review
            version.status = VersionStatus.IN_REVIEW
            version.extracted_text = extracted.text
            version.pages_without_text = extracted.pages_without_text
            version.pages_with_notes = extracted.pages_with_notes
    logger.info(
        "document version read",
        extra={"version_id": str(version_id), "failure_code": failure, "passages": len(passages)},
    )


def discard_version(
    session: Session, caller: CallerContext, document_id: UUID, number: int
) -> VersionView:
    """Give up a version that is not published yet, whoever uploaded it."""
    with changing_version(session, caller, document_id, number) as (caller, _, version):
        _refuse_if(knowledge_policy.deny_discard(caller, VersionFacts.of(version)))
        version.status = VersionStatus.DISCARDED
        record_version(session, caller.user_id, "document.version_discarded", version)
    return VersionView(version, needs_attention=False, indexing_failure_code=None)


def change_readers(
    session: Session,
    caller: CallerContext,
    document_id: UUID,
    *,
    row_version: int,
    readers: DocumentReaders,
    roles: Collection[RoleName],
) -> DocumentView:
    """Who may find the document, from the next search on."""
    _refuse_if(knowledge_policy.deny_manage(caller))
    if not knowledge_policy.are_valid_readers(readers, roles):
        raise InvalidReadersError
    wanted = set(roles)
    with _changing_document(session, caller, document_id) as (caller, document):
        if document.version != row_version:
            raise StaleDocumentError
        before = _readers_of(document)
        kept = [row for row in document.reader_roles if row.role in wanted]
        new = wanted - {row.role for row in kept}
        document.readers = readers
        document.reader_roles = kept + [DocumentRole(role=role) for role in sorted(new)]
        # The row version must move even if only the roles, in another table, change.
        flag_modified(document, "readers")
        details = _readers_of(document) | {"before": before}
        _record(session, caller.user_id, "document.readers_changed", document_id, details)
    return DocumentView(document, _version_views(session, [document_id]))


def remove_document(session: Session, caller: CallerContext, document_id: UUID) -> DocumentView:
    """Hide a document from the next search on, for ever. The worker empties Qdrant later.

    The file and text stay, for administrators only (D44).
    """
    _refuse_if(knowledge_policy.deny_manage(caller))
    with _changing_document(session, caller, document_id) as (caller, document):
        removed = []
        for version in document_repository.versions_of(session, [document_id]):
            locked = document_repository.lock_version(session, version.id)
            if locked.status in knowledge_policy.IN_USE:
                locked.status = VersionStatus.REMOVED
                removed.append(locked.number)
        document.removed_at = case_repository.clock(session)
        document.removed_by_user_id = caller.user_id
        details = _readers_of(document) | {"versions": sorted(removed)}
        _record(session, caller.user_id, "document.removed", document_id, details)
    return DocumentView(document, _version_views(session, [document_id]))


# --- Reading --------------------------------------------------------------------


def list_documents(
    session: Session, caller: CallerContext, limit: int, offset: int
) -> DocumentPage:
    """Every document, removed ones last. Metadata only, so auditors see it too (D43)."""
    _refuse_if(knowledge_policy.deny_list(caller))
    documents, total = document_repository.list_page(session, limit, offset)
    versions = _version_views(session, [document.id for document in documents])
    details = {
        "limit": limit,
        "offset": offset,
        "document_ids": [str(document.id) for document in documents],
    }
    _record_read(session, caller, "document.listed", None, details)
    views = [
        DocumentView(document, [v for v in versions if v.version.document_id == document.id])
        for document in documents
    ]
    return DocumentPage(documents=views, total=total)


def get_document(session: Session, caller: CallerContext, document_id: UUID) -> DocumentView:
    _refuse_if(knowledge_policy.deny_list(caller))
    document = document_repository.get(session, document_id)
    versions = _version_views(session, [document_id])
    _record_read(session, caller, "document.viewed", document_id, {"found": document is not None})
    if document is None:
        raise DocumentNotFoundError
    return DocumentView(document=document, versions=versions)


def review_version(
    session: Session, caller: CallerContext, document_id: UUID, number: int
) -> VersionReview:
    """The whole text of a version, in any status, and how it is split."""
    _refuse_if(knowledge_policy.deny_manage(caller))
    version = document_repository.get_version(session, document_id, number, with_text=True)
    passages = document_repository.chunks(session, version.id) if version else []
    views = [v for v in _version_views(session, [document_id]) if v.version.number == number]
    text = version.extracted_text if version else None
    details = {"found": version is not None, "version": number}
    _record_read(session, caller, "document.viewed", document_id, details)
    if version is None:
        raise DocumentNotFoundError
    document = document_repository.get(session, document_id)
    return VersionReview(document, views[0], text, passages)


def version_view(
    version: DocumentVersion, work: VersionIndexing | None, now: datetime
) -> VersionView:
    if work is None or version.status is not VersionStatus.INDEXING:
        return VersionView(version, needs_attention=False, indexing_failure_code=None)
    stuck = knowledge_policy.needs_attention(work.state, work.attempts, work.next_attempt_at, now)
    return VersionView(version, stuck, work.failure_code)


def _version_views(session: Session, document_ids: Collection[UUID]) -> list[VersionView]:
    versions = document_repository.versions_of(session, document_ids)
    work = index_repository.work_of(session, [version.id for version in versions])
    now = case_repository.clock(session)
    return [version_view(version, work.get(version.id), now) for version in versions]


# --- Shared ---------------------------------------------------------------------


def _refuse_if(denial: Exception | None) -> None:
    if denial:
        raise denial


def _reload(session: Session, caller: CallerContext) -> CallerContext:
    """The caller as they are now: roles can change during an upload or a wait for a lock."""
    current = reload_caller_context(session, caller)
    if current is None:
        raise DocumentPermissionError
    _refuse_if(knowledge_policy.deny_manage(current))
    return current


@contextmanager
def _changing_document(
    session: Session, caller: CallerContext, document_id: UUID
) -> Iterator[tuple[CallerContext, Document]]:
    """The caller and the document as they are now, locked for one transaction."""
    with case_change(session):
        document = document_repository.lock(session, document_id)
        caller = _reload(session, caller)
        if document is None:
            raise DocumentNotFoundError
        _refuse_if(knowledge_policy.deny_change(caller, DocumentFacts.of(document)))
        yield caller, document


def _readers_of(document: Document) -> dict:
    roles = sorted(row.role for row in document.reader_roles)
    return {"readers": document.readers.value, "roles": roles}


@contextmanager
def changing_version(
    session: Session, caller: CallerContext, document_id: UUID, number: int
) -> Iterator[tuple[CallerContext, Document, DocumentVersion]]:
    """The caller, document and version as they are now, locked for one transaction."""
    _refuse_if(knowledge_policy.deny_manage(caller))
    with case_change(session):
        document = document_repository.lock(session, document_id)
        found = document_repository.get_version(session, document_id, number)
        version = document_repository.lock_version(session, found.id) if found else None
        caller = _reload(session, caller)
        if document is None or version is None:
            raise DocumentNotFoundError
        yield caller, document, version


def record_version(
    session: Session,
    actor_user_id: UUID | None,
    action: str,
    version: DocumentVersion,
    more: dict | None = None,
) -> None:
    details = (more or {}) | {
        "version": version.number,
        "media_type": version.media_type.value,
        "size_bytes": version.size_bytes,
        "sha256": version.sha256,
    }
    if version.failure_code:
        details["failure_code"] = version.failure_code
    _record(session, actor_user_id, action, version.document_id, details)


def _record(
    session: Session,
    actor_user_id: UUID | None,
    action: str,
    document_id: UUID | None,
    details: dict,
) -> None:
    audit.record(
        session,
        action=action,
        entity_type="document",
        entity_id=document_id,
        actor_user_id=actor_user_id,
        details=details,
    )


def _record_read(
    session: Session,
    caller: CallerContext,
    action: str,
    document_id: UUID | None,
    details: dict,
) -> None:
    # Committed before returning: if this fails, nothing is released (D10).
    _record(session, caller.user_id, action, document_id, details)
    session.commit()
