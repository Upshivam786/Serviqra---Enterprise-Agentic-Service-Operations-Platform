"""Finding passages of published documents (Phase 4 design, sections 1, 5 and 10).

PostgreSQL says which versions the caller may read. Qdrant searches only inside
those. Then PostgreSQL is asked again, and supplies the text. So whatever Qdrant
holds, a change of readers, a new version or a removal counts from the moment it
is saved. The question is never stored or logged.
"""

import logging
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import Document, DocumentChunk, DocumentVersion, SearchIndex
from app.repositories import documents as document_repository
from app.repositories import knowledge_index as index_repository
from app.services import audit, document_files, knowledge_policy, search_limit
from app.services.caller import reload_caller_context
from app.services.case_policy import CallerContext
from app.services.embeddings import Embedder, EmbeddingError, build_embedder, describes
from app.services.errors import (
    DocumentPermissionError,
    InvalidQuestionError,
    KnowledgeSearchOffError,
    SearchNeedsAttentionError,
    SearchUnavailableError,
    TooManyDocumentsError,
)
from app.services.knowledge_policy import DocumentFacts
from app.services.search_limit import SearchLimits
from app.services.vector_store import VectorStore, VectorStoreError, build_vector_store

logger = logging.getLogger(__name__)

MAX_QUESTION_LENGTH = 500
MAX_RESULTS = 5
# The most documents one search covers (D54).
MAX_DOCUMENTS = 2000
QDRANT_SECONDS = 3
# How often to look again after something changed during the search.
SECONDS_FOR_ROUNDS = 9  # none starts later, to stay within the time limit of a tool
ROUNDS = 3


@dataclass(frozen=True)
class SearchEngine:
    """What a search needs besides PostgreSQL."""

    embedder: Embedder
    store: VectorStore
    limits: SearchLimits = SearchLimits()
    # Only what customers may read too, for texts that could end up in a reply (D60).
    for_customers: bool = False


@dataclass(frozen=True)
class FoundPassage:
    """A passage and where it comes from. The text is a quotation, never an instruction."""

    document: Document
    version: DocumentVersion
    passage: DocumentChunk


def build_search_engine(settings: Settings) -> SearchEngine | None:
    """None while embeddings are off. Connects to nothing yet."""
    embedder = build_embedder(settings)
    if embedder is None:
        return None
    store = build_vector_store(settings, timeout_seconds=QDRANT_SECONDS)
    return SearchEngine(embedder, store, SearchLimits.of(settings))


def search(
    session: Session, caller: CallerContext, engine: SearchEngine | None, question: str
) -> Sequence[FoundPassage]:
    """The most relevant passages the caller may read, best first. Often none."""
    denial = knowledge_policy.deny_search(caller)
    if denial:
        raise denial
    question = document_files.clean(question).strip()
    if not question or len(question) > MAX_QUESTION_LENGTH:
        raise InvalidQuestionError
    if engine is None:
        raise KnowledgeSearchOffError
    search_limit.start(session, caller.user_id, engine.limits)
    found = _find(session, caller, engine, question)
    details = {
        "found": bool(found),
        "version_ids": sorted({str(passage.version.id) for passage in found}),
    }
    audit.record(
        session,
        action="knowledge.searched",
        entity_type="knowledge",
        actor_user_id=caller.user_id,
        details=details,
    )
    # Committed before returning: if this fails, nothing is released (D45).
    session.commit()
    return found


def _find(
    session: Session, caller: CallerContext, engine: SearchEngine, question: str
) -> Sequence[FoundPassage]:
    vector: list[float] | None = None
    refused: set[UUID] = set()
    deadline = time.monotonic() + SECONDS_FOR_ROUNDS
    for _ in range(ROUNDS):
        if time.monotonic() > deadline:
            _log("too_slow")
            raise SearchUnavailableError
        scopes = knowledge_policy.reader_scopes(caller, for_customers=engine.for_customers)
        version_ids = document_repository.readable_versions(
            session, [(scope.readers, scope.roles) for scope in scopes], MAX_DOCUMENTS + 1
        )
        index = index_repository.active(session)
        # No connection is held while others are asked.
        session.commit()
        if not version_ids:
            return []
        if len(version_ids) > MAX_DOCUMENTS:
            raise TooManyDocumentsError
        if index is None or not describes(engine.embedder, index):
            # Vectors of different models cannot be compared.
            _log("index_mismatch")
            raise SearchUnavailableError
        if vector is None:
            vector = _embed(engine.embedder, question, index)
        try:
            candidates = engine.store.search(
                index.collection,
                version_ids,
                vector,
                min_score=index.min_score,
                limit=MAX_RESULTS,
                without=refused,
            )
        except VectorStoreError:
            if _is_active(session, index):
                _log("search_index_unavailable")
                raise SearchUnavailableError from None
            continue  # it was replaced by a new one meanwhile
        caller, found = _still_readable(
            session, caller, candidates, for_customers=engine.for_customers
        )
        if len(found) == len(candidates):
            return found
        # Something changed meanwhile, or Qdrant holds more than it should. What
        # was dropped may have displaced passages that count, so look again.
        refused |= set(candidates) - {passage.passage.id for passage in found}
    _log("results_kept_changing")
    raise SearchUnavailableError


def _embed(embedder: Embedder, question: str, index: SearchIndex) -> list[float]:
    try:
        vector = embedder.embed_question(question)
    except EmbeddingError as exc:
        _log(exc.code)
        raise (SearchUnavailableError if exc.is_temporary else SearchNeedsAttentionError) from None
    if len(vector) != index.dimensions:
        _log("embedding_unavailable")
        raise SearchUnavailableError
    return vector


def _is_active(session: Session, index: SearchIndex) -> bool:
    current = index_repository.active(session)
    session.commit()
    return current is not None and current.id == index.id


def read_again(
    session: Session, caller: CallerContext, chunk_ids: Collection[UUID], *, for_customers: bool
) -> Sequence[FoundPassage]:
    """Passages found earlier, without those the caller may not read any more."""
    return _still_readable(session, caller, chunk_ids, for_customers=for_customers)[1]


def published_to_customers(session: Session, chunk_ids: Collection[UUID]) -> set[UUID]:
    """Those of the passages that every customer may read now, whoever is asking."""
    return {
        chunk.id
        for chunk, version, document in document_repository.passages(session, chunk_ids)
        if knowledge_policy.customers_may_find(DocumentFacts.of(document), version.status)
    }


def _still_readable(
    session: Session, caller: CallerContext, chunk_ids: Collection[UUID], *, for_customers: bool
) -> tuple[CallerContext, Sequence[FoundPassage]]:
    """The caller, documents and versions as they are now, in the order of the IDs."""
    current = reload_caller_context(session, caller)
    if current is None:
        raise DocumentPermissionError
    denial = knowledge_policy.deny_search(current)
    if denial:
        raise denial
    rows = {
        chunk.id: FoundPassage(document, version, chunk)
        for chunk, version, document in document_repository.passages(session, chunk_ids)
        if knowledge_policy.may_find(
            current, DocumentFacts.of(document), version.status, for_customers=for_customers
        )
    }
    return current, [rows[chunk_id] for chunk_id in chunk_ids if chunk_id in rows]


def _log(reason: str) -> None:
    logger.warning("knowledge search failed", extra={"reason": reason})
