"""Documents, for administrators and auditors. Nobody else has a response shape here."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import (
    Document,
    DocumentReaders,
    MediaType,
    RoleName,
    VersionStatus,
)
from app.models.knowledge import MAX_TITLE_LENGTH
from app.services.documents import DocumentPage, DocumentView, VersionReview, VersionView

IsSample = Annotated[
    bool, Field(description="Made up for development and tests: not real company policy.")
]


class DocumentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(max_length=MAX_TITLE_LENGTH, description="It can never be changed.")
    readers: DocumentReaders = Field(
        description="Who finds it: `everyone` includes customers, `roles` means those in `roles`."
    )
    roles: list[RoleName] = Field(default=[], max_length=len(RoleName))
    is_sample: IsSample = Field(description="Must be true for now: real documents are refused.")


class ReadersRequest(BaseModel):
    """The complete new setting."""

    model_config = ConfigDict(extra="forbid")

    row_version: int = Field(ge=1, description="The document's row version this is based on")
    readers: DocumentReaders
    roles: list[RoleName] = Field(default=[], max_length=len(RoleName))


class VersionResponse(BaseModel):
    number: int
    status: VersionStatus
    media_type: MediaType
    size_bytes: int
    sha256: str
    pages_without_text: list[int] = Field(description="Look at these pages in the original.")
    pages_with_notes: list[int] = Field(
        description="These pages hold comments or form fields, which are left out of the text."
    )
    failure_code: str | None = Field(description="Why the file could not be used.")
    needs_attention: bool = Field(
        description="Every attempt to make it searchable failed. An administrator can retry."
    )
    indexing_failure_code: str | None = Field(description="Why the last attempt failed.")
    uploaded_by_user_id: UUID
    uploaded_at: datetime
    approved_by_user_id: UUID | None
    approved_at: datetime | None


class DocumentResponse(BaseModel):
    id: UUID
    title: str
    readers: DocumentReaders
    roles: list[RoleName]
    is_sample: IsSample
    created_by_user_id: UUID
    created_at: datetime
    removed_by_user_id: UUID | None
    removed_at: datetime | None
    row_version: int
    versions: list[VersionResponse] = Field(description="Newest first.")


class DocumentListResponse(BaseModel):
    items: list[DocumentResponse]
    total: int


class PassageResponse(BaseModel):
    section: str
    page: int | None
    start: int = Field(description="Position in `text`, in characters.")
    end: int


class VersionReviewResponse(VersionResponse):
    document_id: UUID
    title: str
    is_sample: IsSample
    text: str | None = Field(
        description="Everything that was found in the file, as plain text. Form feeds "
        "separate pages. Null until the file is read, or if it could not be."
    )
    passages: list[PassageResponse] = Field(description="What will be searched and cited.")


def _version_fields(view: VersionView) -> dict:
    version = view.version
    return {
        "number": version.number,
        "status": version.status,
        "media_type": version.media_type,
        "size_bytes": version.size_bytes,
        "sha256": version.sha256,
        "pages_without_text": version.pages_without_text,
        "pages_with_notes": version.pages_with_notes,
        "failure_code": version.failure_code,
        "needs_attention": view.needs_attention,
        "indexing_failure_code": view.indexing_failure_code,
        "uploaded_by_user_id": version.uploaded_by_user_id,
        "uploaded_at": version.created_at,
        "approved_by_user_id": version.approved_by_user_id,
        "approved_at": version.approved_at,
    }


def version_response(view: VersionView) -> VersionResponse:
    return VersionResponse(**_version_fields(view))


def document_response(view: DocumentView) -> DocumentResponse:
    document: Document = view.document
    return DocumentResponse(
        id=document.id,
        title=document.title,
        readers=document.readers,
        roles=sorted(row.role for row in document.reader_roles),
        is_sample=document.is_sample,
        created_by_user_id=document.created_by_user_id,
        created_at=document.created_at,
        removed_by_user_id=document.removed_by_user_id,
        removed_at=document.removed_at,
        row_version=document.version,
        versions=[version_response(version) for version in view.versions],
    )


def document_list_response(page: DocumentPage) -> DocumentListResponse:
    return DocumentListResponse(
        items=[document_response(view) for view in page.documents], total=page.total
    )


def version_review_response(review: VersionReview) -> VersionReviewResponse:
    return VersionReviewResponse(
        **_version_fields(review.version),
        document_id=review.document.id,
        title=review.document.title,
        is_sample=review.document.is_sample,
        text=review.text,
        passages=[
            PassageResponse(
                section=passage.section,
                page=passage.page,
                start=passage.start_offset,
                end=passage.end_offset,
            )
            for passage in review.passages
        ],
    )
