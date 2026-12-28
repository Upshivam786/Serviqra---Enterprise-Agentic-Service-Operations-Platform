"""Who may do what with documents (Phase 4 design, section 4). Pure, like case_policy.

Managing documents and searching them are separate. An administrator manages
every document, but finds in a search only what they are a reader of.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.models import (
    Document,
    DocumentReaders,
    DocumentVersion,
    IndexingState,
    RoleName,
    VersionStatus,
)
from app.services.case_policy import CallerContext
from app.services.errors import (
    DocumentPermissionError,
    DocumentRemovedError,
    DomainError,
    NotUploaderError,
    SampleDataOnlyError,
    VersionStateError,
)

# A version that can still be published, and so can still be given up.
IN_PROGRESS = frozenset({VersionStatus.UPLOADED, VersionStatus.IN_REVIEW, VersionStatus.INDEXING})
# What a removal ends. The other statuses are final already.
IN_USE = IN_PROGRESS | {VersionStatus.PUBLISHED}
# After this many failed attempts to index a version, an administrator has to look.
MAX_ATTEMPTS = 5
_LIST_ROLES = frozenset({RoleName.ADMINISTRATOR, RoleName.AUDITOR})


@dataclass(frozen=True)
class DocumentFacts:
    readers: DocumentReaders
    roles: frozenset[RoleName]  # only meaningful when readers is `roles`
    is_removed: bool
    is_sample: bool

    @classmethod
    def of(cls, document: Document) -> "DocumentFacts":
        return cls(
            readers=document.readers,
            roles=frozenset(row.role for row in document.reader_roles),
            is_removed=document.removed_at is not None,
            is_sample=document.is_sample,
        )


@dataclass(frozen=True)
class VersionFacts:
    status: VersionStatus
    uploaded_by_user_id: UUID

    @classmethod
    def of(cls, version: DocumentVersion) -> "VersionFacts":
        return cls(status=version.status, uploaded_by_user_id=version.uploaded_by_user_id)


# --- Reading by searching -------------------------------------------------------


@dataclass(frozen=True)
class ReaderScope:
    """Which documents a caller may find. With no readers and no roles, none."""

    readers: frozenset[DocumentReaders]  # documents for these groups
    roles: frozenset[RoleName]  # and documents that name one of these roles


def reader_scope(caller: CallerContext) -> ReaderScope:
    roles = _roles(caller)
    readers = set()
    if roles:
        readers.add(DocumentReaders.EVERYONE)
    if caller.staff_roles:
        readers.add(DocumentReaders.STAFF)
    return ReaderScope(readers=frozenset(readers), roles=roles)


# What every customer may read, whoever is asking.
CUSTOMER_SCOPE = ReaderScope(
    readers=frozenset({DocumentReaders.EVERYONE}), roles=frozenset({RoleName.CUSTOMER})
)


def reader_scopes(caller: CallerContext, *, for_customers: bool) -> tuple[ReaderScope, ...]:
    """A document must be in all of them. `for_customers` can only take some away:

    what goes into a reply must be readable for the caller and for customers (D60).
    """
    scope = reader_scope(caller)
    return (scope, CUSTOMER_SCOPE) if for_customers else (scope,)


def deny_search(caller: CallerContext) -> DomainError | None:
    """Everyone with a role may search, within what they may read."""
    return None if _roles(caller) else DocumentPermissionError()


def may_find(
    caller: CallerContext,
    document: DocumentFacts,
    status: VersionStatus,
    *,
    for_customers: bool = False,
) -> bool:
    """Whether a search may return a passage of this version to this caller."""
    if document.is_removed or status is not VersionStatus.PUBLISHED:
        return False
    return all(
        _covers(scope, document) for scope in reader_scopes(caller, for_customers=for_customers)
    )


def customers_may_find(document: DocumentFacts, status: VersionStatus) -> bool:
    is_published = not document.is_removed and status is VersionStatus.PUBLISHED
    return is_published and _covers(CUSTOMER_SCOPE, document)


def _covers(scope: ReaderScope, document: DocumentFacts) -> bool:
    if document.readers is DocumentReaders.ROLES:
        return bool(document.roles & scope.roles)
    return document.readers in scope.readers


def _roles(caller: CallerContext) -> frozenset[RoleName]:
    customer = frozenset({RoleName.CUSTOMER}) if caller.is_customer else frozenset()
    return customer | caller.staff_roles


# --- Managing -------------------------------------------------------------------


def deny_manage(caller: CallerContext) -> DomainError | None:
    """Create, upload, discard, retry, and read the full text in any status."""
    if RoleName.ADMINISTRATOR in caller.staff_roles:
        return None
    return DocumentPermissionError()


def deny_list(caller: CallerContext) -> DomainError | None:
    """The list and the metadata, which hold no text (D43)."""
    return None if caller.staff_roles & _LIST_ROLES else DocumentPermissionError()


def deny_real_data(*, is_sample: bool) -> DomainError | None:
    """No real documents until one can be deleted permanently (D55)."""
    return None if is_sample else SampleDataOnlyError()


def deny_upload(caller: CallerContext, document: DocumentFacts) -> DomainError | None:
    denial = deny_manage(caller)
    if denial:
        return denial
    if document.is_removed:
        return DocumentRemovedError()
    return deny_real_data(is_sample=document.is_sample)


def deny_change(caller: CallerContext, document: DocumentFacts) -> DomainError | None:
    """Change its readers, or remove it. Any administrator, and never one that is removed."""
    return deny_manage(caller) or (DocumentRemovedError() if document.is_removed else None)


def deny_approve(
    caller: CallerContext, document: DocumentFacts, version: VersionFacts
) -> DomainError | None:
    """Only the administrator who uploaded the version (D42)."""
    denial = deny_manage(caller)
    if denial:
        return denial
    if version.uploaded_by_user_id != caller.user_id:
        return NotUploaderError()
    if document.is_removed:
        return DocumentRemovedError()
    denial = deny_real_data(is_sample=document.is_sample)
    if denial:
        return denial
    return None if version.status is VersionStatus.IN_REVIEW else VersionStateError()


def deny_discard(caller: CallerContext, version: VersionFacts) -> DomainError | None:
    """Any administrator, until the version is published."""
    denial = deny_manage(caller)
    if denial:
        return denial
    return None if version.status in IN_PROGRESS else VersionStateError()


def deny_retry(
    caller: CallerContext, version: VersionFacts, *, needs_attention: bool
) -> DomainError | None:
    denial = deny_manage(caller)
    if denial:
        return denial
    is_stuck = version.status is VersionStatus.INDEXING and needs_attention
    return None if is_stuck else VersionStateError()


def needs_attention(
    state: IndexingState, attempts: int, next_attempt_at: datetime | None, now: datetime
) -> bool:
    """Every attempt was used. The last one may also have died without an answer."""
    is_running = next_attempt_at is not None and next_attempt_at > now
    return state is IndexingState.PENDING and attempts >= MAX_ATTEMPTS and not is_running


def may_publish(document: DocumentFacts, status: VersionStatus) -> bool:
    """Checked again just before publishing: much can happen while indexing."""
    return status is VersionStatus.INDEXING and not document.is_removed


def are_valid_readers(readers: DocumentReaders, roles: Collection[RoleName]) -> bool:
    """Roles are named when they decide, and only then."""
    return bool(roles) is (readers is DocumentReaders.ROLES)
