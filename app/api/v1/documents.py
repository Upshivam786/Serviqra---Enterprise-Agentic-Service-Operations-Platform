"""Managing the documents of the knowledge search. knowledge_policy decides who may."""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, status

from app.api.v1.pagination import PageOffset
from app.core.config import EmbeddingProvider
from app.models import MediaType
from app.schemas.document import (
    DocumentCreateRequest,
    DocumentListResponse,
    DocumentResponse,
    ReadersRequest,
    VersionResponse,
    VersionReviewResponse,
    document_list_response,
    document_response,
    version_response,
    version_review_response,
)
from app.schemas.error import error_responses
from app.security.dependencies import CurrentCaller, SessionDep, SettingsDep
from app.services import document_files, documents, knowledge_indexing
from app.services.errors import (
    ConcurrentUpdateError,
    DocumentNotFoundError,
    DocumentPermissionError,
    DocumentRemovedError,
    DuplicateVersionError,
    EmptyFileError,
    FileTooLargeError,
    InvalidReadersError,
    InvalidTitleError,
    KnowledgeSearchOffError,
    NotUploaderError,
    RoleConflictError,
    SampleDataOnlyError,
    StaleDocumentError,
    TitleTakenError,
    UnsupportedFileError,
    VersionInProgressError,
    VersionStateError,
)

router = APIRouter(prefix="/documents", tags=["documents"])

DENIALS = (DocumentPermissionError, RoleConflictError)
VersionNumber = Annotated[int, Path(ge=1, le=2_147_483_647)]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        *DENIALS,
        TitleTakenError,
        ConcurrentUpdateError,
        SampleDataOnlyError,
        InvalidTitleError,
        InvalidReadersError,
    ),
)
def create_document(
    body: DocumentCreateRequest, caller: CurrentCaller, session: SessionDep
) -> DocumentResponse:
    """Administrators only. Nothing can be found in it until a version is published."""
    view = documents.create_document(
        session,
        caller,
        title=body.title,
        readers=body.readers,
        roles=body.roles,
        is_sample=body.is_sample,
    )
    return document_response(view)


@router.get("", responses=error_responses(*DENIALS))
def list_documents(
    caller: CurrentCaller,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
) -> DocumentListResponse:
    """For administrators and auditors. By title, removed documents last."""
    return document_list_response(documents.list_documents(session, caller, limit, offset))


@router.get("/{document_id}", responses=error_responses(*DENIALS, DocumentNotFoundError))
def get_document(document_id: UUID, caller: CurrentCaller, session: SessionDep) -> DocumentResponse:
    """For administrators and auditors. Holds no text of the document."""
    return document_response(documents.get_document(session, caller, document_id))


@router.put(
    "/{document_id}/readers",
    responses=error_responses(
        *DENIALS,
        DocumentNotFoundError,
        DocumentRemovedError,
        StaleDocumentError,
        ConcurrentUpdateError,
        InvalidReadersError,
    ),
)
def change_readers(
    document_id: UUID, body: ReadersRequest, caller: CurrentCaller, session: SessionDep
) -> DocumentResponse:
    """Any administrator. It counts from the next search on."""
    view = documents.change_readers(
        session,
        caller,
        document_id,
        row_version=body.row_version,
        readers=body.readers,
        roles=body.roles,
    )
    return document_response(view)


@router.post(
    "/{document_id}/remove",
    responses=error_responses(
        *DENIALS, DocumentNotFoundError, DocumentRemovedError, ConcurrentUpdateError
    ),
)
def remove_document(
    document_id: UUID, caller: CurrentCaller, session: SessionDep
) -> DocumentResponse:
    """Any administrator. Final, and it counts from the next search on."""
    return document_response(documents.remove_document(session, caller, document_id))


@dataclass(frozen=True)
class UploadedFile:
    media_type: MediaType
    content: bytes


def _check_upload(document_id: UUID, caller: CurrentCaller, session: SessionDep) -> None:
    documents.check_upload(session, caller, document_id)


async def _receive_file(
    request: Request, settings: SettingsDep, _: Annotated[None, Depends(_check_upload)]
) -> UploadedFile:
    """The request body, received only once the caller is known to be allowed to send it."""
    media_type = document_files.declared_type(request.headers.get("content-type"))
    limit = settings.knowledge_max_file_bytes
    announced = request.headers.get("content-length", "")
    if announced.isdecimal() and int(announced) > limit:
        raise FileTooLargeError
    content = bytearray()
    async for part in request.stream():  # counted too: the announced size can be false
        content += part
        if len(content) > limit:
            raise FileTooLargeError
    return UploadedFile(media_type=media_type, content=bytes(content))


@router.post(
    "/{document_id}/versions",
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(
        *DENIALS,
        DocumentNotFoundError,
        DocumentRemovedError,
        VersionInProgressError,
        DuplicateVersionError,
        ConcurrentUpdateError,
        FileTooLargeError,
        UnsupportedFileError,
        SampleDataOnlyError,
        EmptyFileError,
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                media_type.value: {"schema": {"type": "string", "format": "binary"}}
                for media_type in MediaType
            },
        }
    },
)
def upload_version(
    document_id: UUID,
    file: Annotated[UploadedFile, Depends(_receive_file)],
    caller: CurrentCaller,
    session: SessionDep,
) -> VersionResponse:
    """The file itself is the request body, without a name. It is read in the background."""
    version = documents.upload_version(
        session, caller, document_id, media_type=file.media_type, content=file.content
    )
    return version_response(version)


@router.get(
    "/{document_id}/versions/{number}", responses=error_responses(*DENIALS, DocumentNotFoundError)
)
def review_version(
    document_id: UUID, number: VersionNumber, caller: CurrentCaller, session: SessionDep
) -> VersionReviewResponse:
    """The whole text, to be read before approving. Administrators only."""
    return version_review_response(documents.review_version(session, caller, document_id, number))


@router.post(
    "/{document_id}/versions/{number}/discard",
    responses=error_responses(
        *DENIALS, DocumentNotFoundError, VersionStateError, ConcurrentUpdateError
    ),
)
def discard_version(
    document_id: UUID, number: VersionNumber, caller: CurrentCaller, session: SessionDep
) -> VersionResponse:
    """Give up a version that is not published yet. Any administrator can."""
    return version_response(documents.discard_version(session, caller, document_id, number))


@router.post(
    "/{document_id}/versions/{number}/approve",
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(
        *DENIALS,
        NotUploaderError,
        DocumentNotFoundError,
        DocumentRemovedError,
        VersionStateError,
        SampleDataOnlyError,
        KnowledgeSearchOffError,
        ConcurrentUpdateError,
    ),
)
def approve_version(
    document_id: UUID,
    number: VersionNumber,
    caller: CurrentCaller,
    session: SessionDep,
    settings: SettingsDep,
) -> VersionResponse:
    """Only the administrator who uploaded it. It is published in the background."""
    view = knowledge_indexing.approve_version(
        session,
        caller,
        document_id,
        number,
        embeddings_on=settings.embedding_provider is not EmbeddingProvider.OFF,
    )
    return version_response(view)


@router.post(
    "/{document_id}/versions/{number}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(
        *DENIALS,
        DocumentNotFoundError,
        VersionStateError,
        KnowledgeSearchOffError,
        ConcurrentUpdateError,
    ),
)
def retry_version(
    document_id: UUID,
    number: VersionNumber,
    caller: CurrentCaller,
    session: SessionDep,
    settings: SettingsDep,
) -> VersionResponse:
    """Try again to publish an approved version that needs attention. Any administrator can."""
    view = knowledge_indexing.retry_version(
        session,
        caller,
        document_id,
        number,
        embeddings_on=settings.embedding_provider is not EmbeddingProvider.OFF,
    )
    return version_response(view)
