"""Searching published documents. knowledge_policy decides who finds what."""

from fastapi import APIRouter

from app.schemas.error import error_responses
from app.schemas.knowledge import SearchRequest, SearchResponse, search_response
from app.security.dependencies import CurrentCaller, SearchEngineDep, SessionDep
from app.services import knowledge_search
from app.services.errors import (
    DocumentPermissionError,
    InvalidQuestionError,
    KnowledgeSearchOffError,
    RoleConflictError,
    SearchLimitError,
    SearchNeedsAttentionError,
    SearchUnavailableError,
    TooManyDocumentsError,
)

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


# POST, so that the question never appears in an address or an access log.
@router.post(
    "/search",
    responses=error_responses(
        DocumentPermissionError,
        RoleConflictError,
        KnowledgeSearchOffError,
        SearchUnavailableError,
        SearchNeedsAttentionError,
        TooManyDocumentsError,
        SearchLimitError,
        InvalidQuestionError,
    ),
)
def search(
    body: SearchRequest, caller: CurrentCaller, session: SessionDep, engine: SearchEngineDep
) -> SearchResponse:
    """Passages of the documents the caller may read, each with its source."""
    return search_response(knowledge_search.search(session, caller, engine, body.question))
