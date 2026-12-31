"""Reading drafts, and what a support agent decides about them (design, sections 2 and 3).

Nothing of a draft reaches a customer or changes a case except through here, and
then as the agent's own action through the services that people use. The case is
locked first. Everything is checked again under that lock, and the change, its
history, the audit record and the decision are saved together or not at all.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import (
    Case,
    CaseCategory,
    CaseNote,
    CasePriority,
    CaseStatus,
    CaseVisibility,
    Draft,
    DraftCitation,
    DraftDecision,
    DraftOutcome,
    DraftPart,
    DraftRun,
    DraftStatus,
    RejectionReason,
)
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.repositories import documents as document_repository
from app.repositories import drafts as draft_repository
from app.repositories import orders as order_repository
from app.services import (
    audit,
    case_changes,
    case_policy,
    draft_policy,
    draft_text,
    knowledge_search,
)
from app.services.caller import reload_caller_context
from app.services.case_assignment import case_change, one_transaction
from app.services.case_changes import Changes
from app.services.case_edits import edit_case
from app.services.case_notes import add_reply
from app.services.case_policy import CallerContext, CaseFacts
from app.services.draft_policy import EXPIRY
from app.services.drafts import check_access
from app.services.errors import (
    CaseNotFoundError,
    DocumentPermissionError,
    DraftDecidedError,
    DraftExpiredError,
    DraftNotFoundError,
    DraftOutdatedError,
    NothingToDecideError,
    SourceLossNotConfirmedError,
    SourcesNotEditableError,
    StaleCaseError,
)
from app.services.knowledge_search import FoundPassage

DECIDED = "draft.decided"


class Outdated(StrEnum):
    """Why an open draft cannot be accepted any more."""

    CASE_CLOSED = "case_closed"
    REASSIGNED = "reassigned"
    NEW_MESSAGE = "new_message"
    ORDER_CHANGED = "order_changed"
    SOURCE_CHANGED = "source_changed"  # only the reply depends on this


@dataclass(frozen=True)
class CitationView:
    citation: DraftCitation
    passage: FoundPassage | None  # None unless this reader may read it now


@dataclass(frozen=True)
class DecisionView:
    decision: DraftDecision
    text: str | None = field(repr=False)  # what was sent, with its sources
    values: dict[str, Any]  # as audited: the final category and priority


@dataclass(frozen=True)
class DraftView:
    run: DraftRun
    case_version: int
    draft: Draft | None = None
    state: DraftStatus | None = None
    expires_at: datetime | None = None  # None once it is decided
    outdated: frozenset[Outdated] = frozenset()
    citations: Sequence[CitationView] = ()
    decisions: Sequence[DecisionView] = ()
    changes: Changes = Changes()  # after a refund was asked for, until the run ended


@dataclass(frozen=True)
class DraftPage:
    runs: Sequence[DraftRun]
    total: int


@dataclass(frozen=True)
class SentenceWithoutSource:
    """New in the final text, or proved by a source until it was changed or left out."""

    position: int | None  # in the final text, from 1. None if it was left out
    text: str | None = field(repr=False)
    sentence: int | None  # of the draft, from 1. None if it is new
    drafted: str | None = field(repr=False)
    titles: tuple[str, ...]  # what proved it


@dataclass(frozen=True)
class ReplyPreview:
    text: str = field(repr=False)  # exactly what the customer would get
    sources: str | None
    without_source: tuple[SentenceWithoutSource, ...]
    confirmation: str | None  # None if there is nothing to confirm


# --- Reading --------------------------------------------------------------------


def list_drafts(
    session: Session, caller: CallerContext, case_id: UUID, limit: int, offset: int
) -> DraftPage:
    _readable(session, caller, case_id, {"limit": limit, "offset": offset})
    runs, total = draft_repository.runs_of(session, case_id, limit, offset)
    return DraftPage(runs, total)


def get_draft(session: Session, caller: CallerContext, case_id: UUID, run_id: UUID) -> DraftView:
    case = _readable(session, caller, case_id, {"draft_run_id": str(run_id)})
    return _view(session, caller, case, run_id)


def _readable(session: Session, caller: CallerContext, case_id: UUID, details: dict) -> Case:
    case = case_repository.get_any(session, case_id)
    if case_policy.read_requires_audit(caller):
        # Committed before returning: if this fails, nothing is released.
        audit.record(
            session,
            action="case.drafts_viewed",
            entity_type="case",
            entity_id=case_id,
            actor_user_id=caller.user_id,
            details={"found": case is not None} | details,
        )
        session.commit()
    if case is None:
        raise CaseNotFoundError
    denial = draft_policy.deny_read(caller, CaseFacts.of(case))
    if denial:
        raise denial
    return case


def _view(session: Session, caller: CallerContext, case: Case, run_id: UUID) -> DraftView:
    run = draft_repository.run_of(session, case.id, run_id)
    if run is None:
        raise DraftNotFoundError
    draft = draft_repository.draft_of(session, run.id)
    changes = Changes()
    if run.approval_request_id is not None:
        request = approval_repository.get_any(session, run.approval_request_id)
        changes = case_changes.since(session, {request: run.finished_at})[request.id]
    if draft is None:
        return DraftView(run, case.version, changes=changes)
    citations = draft_repository.citations_of(session, draft.id)
    decisions = draft_repository.decisions_of(session, draft.id)
    try:
        passages = {
            found.passage.id: found
            for found in knowledge_search.read_again(
                session, caller, [c.chunk_id for c in citations], for_customers=False
            )
        }
    except DocumentPermissionError:
        passages = {}
    state, outdated = draft.status, frozenset()
    if state is DraftStatus.OPEN:
        outdated = _outdated(session, case, run, draft, citations, decisions)
        if _is_expired(session, draft):
            state = DraftStatus.EXPIRED
        elif outdated - {Outdated.SOURCE_CHANGED}:
            state = DraftStatus.OUTDATED
    values = draft_repository.audited(session, DECIDED, draft.id)
    return DraftView(
        run,
        case.version,
        draft,
        state,
        None if state is DraftStatus.DECIDED else draft.created_at + EXPIRY,
        outdated,
        [CitationView(c, passages.get(c.chunk_id)) for c in citations],
        [
            DecisionView(
                decision,
                session.get_one(CaseNote, decision.note_id).body if decision.note_id else None,
                next((v for v in values if v.get("part") == decision.part.value), {}),
            )
            for decision in decisions
        ],
        changes,
    )


# --- What can still be accepted ---------------------------------------------------


def _is_expired(session: Session, draft: Draft) -> bool:
    return draft.created_at + EXPIRY <= case_repository.clock(session)


def _cited(citations: Sequence[DraftCitation]) -> list[DraftCitation]:
    """Those that a sentence of the reply rests on."""
    return [citation for citation in citations if citation.sentence is not None]


def _outdated(
    session: Session,
    case: Case,
    run: DraftRun,
    draft: Draft,
    citations: Sequence[DraftCitation],
    decisions: Sequence[DraftDecision],
) -> frozenset[Outdated]:
    found = set()
    if case.status is CaseStatus.CLOSED:
        found.add(Outdated.CASE_CLOSED)
    if case.assigned_to_user_id != run.requested_by_user_id:
        found.add(Outdated.REASSIGNED)
    newest = case_repository.newest_note_seq(session, case.id)
    latest, _ = case_repository.latest_notes(session, case.id, CaseVisibility.CUSTOMER, 1, newest)
    # The reply of this very draft tells nothing new about its category.
    known = {draft.last_message_id, *(d.note_id for d in decisions if d.note_id)}
    if (latest[0].id if latest else None) not in known:
        found.add(Outdated.NEW_MESSAGE)
    order = case.order_id and order_repository.get_any(session, case.order_id)
    if (order.updated_at if order else None) != draft.order_updated_at:
        found.add(Outdated.ORDER_CHANGED)
    cited = {citation.chunk_id for citation in _cited(citations)}
    if cited - knowledge_search.published_to_customers(session, cited):
        found.add(Outdated.SOURCE_CHANGED)
    return frozenset(found)


@dataclass(frozen=True)
class _Open:
    """A part that can be decided, as it is under the locks."""

    caller: CallerContext
    case: Case
    run: DraftRun
    draft: Draft
    citations: Sequence[DraftCitation]
    decisions: Sequence[DraftDecision]


def _open(
    session: Session, caller: CallerContext, case_id: UUID, run_id: UUID, part: DraftPart
) -> _Open:
    """Lock the case and its draft. Only the agent it is assigned to gets this far."""
    case = case_repository.lock(session, case_id)
    current = reload_caller_context(session, caller)
    if current is None:
        raise CaseNotFoundError
    check_access(session, current, case)
    run = draft_repository.run_of(session, case_id, run_id)
    if run is None:
        raise DraftNotFoundError
    draft = draft_repository.draft_of(session, run.id, lock=True)
    if draft is None or part not in _parts(draft):
        raise NothingToDecideError
    decisions = draft_repository.decisions_of(session, draft.id)
    if any(decision.part is part for decision in decisions):
        raise DraftDecidedError
    if draft.status is DraftStatus.EXPIRED or _is_expired(session, draft):
        raise DraftExpiredError
    if draft.status is not DraftStatus.OPEN:
        raise DraftOutdatedError
    citations = draft_repository.citations_of(session, draft.id)
    return _Open(current, case, run, draft, citations, decisions)


def _parts(draft: Draft) -> set[DraftPart]:
    parts = {DraftPart.CLASSIFICATION: draft.category, DraftPart.REPLY: draft.reply}
    return {part for part, value in parts.items() if value is not None}


def _check_current(session: Session, found: _Open, version: int, part: DraftPart) -> None:
    if found.case.order_id:
        order_repository.lock(session, found.case.order_id)  # no refund in between
    cited = _cited(found.citations) if part is DraftPart.REPLY else []
    document_repository.lock_shared(session, {citation.version_id for citation in cited})
    outdated = _outdated(
        session, found.case, found.run, found.draft, found.citations, found.decisions
    )
    if part is not DraftPart.REPLY:
        outdated -= {Outdated.SOURCE_CHANGED}
    if outdated:
        raise DraftOutdatedError
    if found.case.version != version:
        raise StaleCaseError


# --- Deciding -------------------------------------------------------------------


def accept_classification(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    run_id: UUID,
    *,
    version: int,
    category: CaseCategory,
    priority: CasePriority,
) -> DraftView:
    """Set the category and priority the agent chose, suggested or not."""
    check_access(session, caller, case_repository.get_any(session, case_id))
    part = DraftPart.CLASSIFICATION
    with one_transaction(session):
        found = _open(session, caller, case_id, run_id, part)
        _check_current(session, found, version, part)
        edit_case(
            session, found.caller, case_id, version=version, category=category, priority=priority
        )
        changed = (category is not found.draft.category) + (priority is not found.draft.priority)
        _decide(
            session,
            found,
            part,
            DraftOutcome.EDITED if changed else DraftOutcome.ACCEPTED,
            changed_share=Decimal(changed) / 2 if changed else None,
            details={"category": category.value, "priority": priority.value},
        )
    return _view(session, found.caller, found.case, run_id)


def preview_reply(
    session: Session, caller: CallerContext, case_id: UUID, run_id: UUID, *, text: str
) -> ReplyPreview:
    """What the customer would get, and which sentences no source proves. Changes nothing."""
    case = case_repository.get_any(session, case_id)
    check_access(session, caller, case)
    run = draft_repository.run_of(session, case_id, run_id)
    if run is None:
        raise DraftNotFoundError
    draft = draft_repository.draft_of(session, run.id)
    if draft is None or draft.reply is None:
        raise NothingToDecideError
    return _preview(session, caller, draft, draft_repository.citations_of(session, draft.id), text)


def _preview(
    session: Session,
    caller: CallerContext,
    draft: Draft,
    citations: Sequence[DraftCitation],
    text: str,
) -> ReplyPreview:
    if draft_text.names_sources(text):
        raise SourcesNotEditableError
    cited = _cited(citations)
    ids = [citation.chunk_id for citation in cited]
    passages = {
        found.passage.id: found
        for found in knowledge_search.read_again(session, caller, ids, for_customers=True)
    }
    if not passages.keys() >= set(ids):
        raise DraftOutdatedError
    numbers = {c.sentence for c in cited}
    unproven = draft_text.unproven_sentences(draft.reply, numbers, text)

    def sources(sentences: Collection[int]) -> list[FoundPassage]:
        return [passages[c.chunk_id] for c in cited if c.sentence in sentences]

    kept = sources(numbers - {u.drafted for u in unproven})
    line = draft_text.sources_line((p.document.title, p.passage.section) for p in kept)
    drafted = draft.reply.split("\n")

    def described(found: draft_text.Unproven) -> SentenceWithoutSource:
        n = found.drafted
        if n is None:
            return SentenceWithoutSource(found.position, found.text, None, None, ())
        titles = tuple(dict.fromkeys(p.document.title for p in sources({n})))
        return SentenceWithoutSource(found.position, found.text, n + 1, drafted[n], titles)

    final = draft_text.with_sources(text, line)
    return ReplyPreview(
        text=final,
        sources=line,
        without_source=tuple(described(found) for found in unproven),
        confirmation=_confirmation(draft, final) if unproven else None,
    )


def _confirmation(draft: Draft, final: str) -> str:
    """Stands for this exact text, and so for exactly the sentences listed for it.

    Their numbers would not do: they stay the same if a sentence is changed again.
    """
    return sha256(f"{draft.id}\n{final}".encode()).hexdigest()


def accept_reply(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    run_id: UUID,
    *,
    version: int,
    text: str,
    confirmation: str | None = None,
) -> DraftView:
    """Send the agent's final text to the customer, as the agent's own reply.

    If sentences have no source, `confirmation` must be the one from the preview of
    this very text, so that nobody confirms a sentence they were not shown.
    """
    check_access(session, caller, case_repository.get_any(session, case_id))
    part = DraftPart.REPLY
    with one_transaction(session):
        found = _open(session, caller, case_id, run_id, part)
        _check_current(session, found, version, part)
        preview = _preview(session, found.caller, found.draft, found.citations, text)
        if confirmation != preview.confirmation:
            raise SourceLossNotConfirmedError
        note = add_reply(session, found.caller, case_id, body=preview.text)
        share = draft_text.changed_share(found.draft.reply, text)
        _decide(
            session,
            found,
            part,
            DraftOutcome.ACCEPTED if share is None else DraftOutcome.EDITED,
            changed_share=share,
            note_id=note.id,
            details={  # numbers, never the text
                "confirmed_sentences_without_source": sorted(
                    s.sentence for s in preview.without_source if s.sentence is not None
                ),
                "confirmed_new_sentences": [
                    s.position for s in preview.without_source if s.sentence is None
                ],
            },
        )
    return _view(session, found.caller, found.case, run_id)


def reject(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    run_id: UUID,
    part: DraftPart,
    *,
    reason: RejectionReason,
) -> DraftView:
    """Also possible once it is outdated: the reason still tells how good the draft was."""
    check_access(session, caller, case_repository.get_any(session, case_id))
    with case_change(session):
        found = _open(session, caller, case_id, run_id, part)
        _decide(session, found, part, DraftOutcome.REJECTED, reason=reason)
    return _view(session, found.caller, found.case, run_id)


def _decide(
    session: Session,
    found: _Open,
    part: DraftPart,
    outcome: DraftOutcome,
    *,
    reason: RejectionReason | None = None,
    changed_share: Decimal | None = None,
    note_id: UUID | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    draft, now = found.draft, case_repository.clock(session)
    session.add(
        DraftDecision(
            draft_id=draft.id,
            part=part,
            outcome=outcome,
            reason=reason,
            changed_share=changed_share,
            decided_by_user_id=found.caller.user_id,
            decided_at=now,
            note_id=note_id,
        )
    )
    session.flush()
    if {decision.part for decision in found.decisions} | {part} == _parts(draft):
        draft.status, draft.closed_at = DraftStatus.DECIDED, now
        session.flush()
    audit.record(
        session,
        action=DECIDED,
        entity_type="draft",
        entity_id=draft.id,
        actor_user_id=found.caller.user_id,
        details={
            "case_id": str(found.case.id),
            "draft_run_id": str(found.run.id),
            "part": part.value,
            "outcome": outcome.value,
            "reason": reason and reason.value,
            "changed_share": None if changed_share is None else str(changed_share),
            "note_id": note_id and str(note_id),
        }
        | (details or {}),
    )


# --- For the draft worker ---------------------------------------------------------


def expire(session: Session, draft_id: UUID) -> None:
    """Close a draft that nobody decided about in time."""
    with case_change(session):
        draft = draft_repository.lock_draft(session, draft_id)
        if draft and draft.status is DraftStatus.OPEN and _is_expired(session, draft):
            draft.status = DraftStatus.EXPIRED
            draft.closed_at = case_repository.clock(session)


def forget(session: Session, draft_id: UUID) -> None:
    """Delete the texts of a draft that was closed long ago. Decisions and numbers stay."""
    with case_change(session):
        draft = draft_repository.lock_draft(session, draft_id)
        if draft is None or draft.closed_at is None:
            return
        if draft.closed_at + draft_policy.KEEP_TEXTS > case_repository.clock(session):
            return
        draft.category_reason = draft.priority_reason = draft.summary = draft.reply = None
        draft.questions = []


def to_expire(
    session: Session, now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    return draft_repository.open_since(session, now - EXPIRY, limit, skip)


def to_forget(
    session: Session, now: datetime, limit: int, skip: Collection[UUID]
) -> Sequence[UUID]:
    return draft_repository.with_old_texts(session, now - draft_policy.KEEP_TEXTS, limit, skip)
