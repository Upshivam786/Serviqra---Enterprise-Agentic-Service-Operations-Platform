"""AI drafts, for staff only: customers have no response shape here at all.

What the AI wrote and what a person made of it are always separate fields.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models import (
    CaseCategory,
    CasePriority,
    DraftOutcome,
    DraftPart,
    DraftRun,
    DraftRunStatus,
    DraftStatus,
    RejectionReason,
    RunKind,
)
from app.models.case import MAX_TEXT_LENGTH
from app.schemas.approval import CaseChangesResponse, case_changes_response
from app.schemas.case import CaseVersion
from app.services import draft_messages
from app.services.case_changes import BEFORE_SENDING
from app.services.draft_decisions import DraftPage, DraftView, Outdated, ReplyPreview
from app.services.refund_runs import AfterStop, StoppedRun

ReplyText = Annotated[
    str,
    Field(
        max_length=MAX_TEXT_LENGTH,
        description="The final text, without the line with the sources: the app adds it.",
    ),
]


class ClassificationAcceptRequest(BaseModel):
    """The values to set: those suggested, or others."""

    model_config = ConfigDict(extra="forbid")

    category: CaseCategory
    priority: CasePriority
    version: CaseVersion


class ReplyPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: ReplyText


class ReplyAcceptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: ReplyText
    version: CaseVersion
    confirmation: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "From the preview of exactly this text, once the agent confirmed the sentences it "
            "lists. Null if it lists none."
        ),
    )


class DraftRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: RejectionReason


class SentenceWithoutSourceResponse(BaseModel):
    label: Literal["new, no source", "changed, lost its source"]
    position: int | None = Field(description="In the final reply, from 1. Null if left out.")
    text: str | None = Field(description="As it is in the final reply. Null if left out.")
    drafted_sentence: int | None = Field(description="Of the draft, from 1. Null if new.")
    drafted_text: str | None = Field(description="As the AI drafted it. Null if new.")
    documents: list[str] = Field(description="The documents that proved it. Empty if new.")


class ReplyPreviewResponse(BaseModel):
    text: str = Field(description="Exactly what the customer would get.")
    sources: str | None
    warning: str | None = Field(description="Show it before the agent accepts.")
    sentences_without_source: list[SentenceWithoutSourceResponse]
    confirmation: str | None = Field(
        description="Send it when you accept, after the agent confirmed these sentences. It is "
        "valid for exactly this text. Null if there is nothing to confirm."
    )


class DraftSummaryResponse(BaseModel):
    id: UUID
    case_id: UUID
    kind: RunKind = Field(description="A draft reply, or a refund that the AI asks a manager for.")
    status: DraftRunStatus
    requested_by_user_id: UUID
    created_at: datetime
    finished_at: datetime | None


class DraftListResponse(BaseModel):
    items: list[DraftSummaryResponse]
    total: int


class DraftDecisionResponse(BaseModel):
    outcome: DraftOutcome
    reason: RejectionReason | None
    changed_share: Decimal | None = Field(description="From 0 to 1, if it was edited.")
    decided_by_user_id: UUID
    decided_at: datetime


class ClassificationDecisionResponse(DraftDecisionResponse):
    category: CaseCategory | None = Field(description="What the person set, unless rejected.")
    priority: CasePriority | None


class ReplyDecisionResponse(DraftDecisionResponse):
    note_id: UUID | None
    text: str | None = Field(description="What the customer got, unless rejected.")
    confirmed_sentences_without_source: list[int] = Field(
        description="Sentences of the draft that were changed or left out, from 1."
    )
    confirmed_new_sentences: list[int] = Field(
        description="New sentences, by their place in the final reply, from 1."
    )


class ClassificationDraftResponse(BaseModel):
    category: CaseCategory = Field(description="Suggested by the AI, as all fields but `decision`.")
    category_reason: str | None
    priority: CasePriority
    priority_reason: str | None
    decision: ClassificationDecisionResponse | None


class ReplyDraftResponse(BaseModel):
    text: str | None = Field(
        description="As the AI drafted it, one sentence on each line. Null once it was deleted."
    )
    decision: ReplyDecisionResponse | None


class DraftQuestionResponse(BaseModel):
    text: str
    verdict: str | None = Field(description="Whether the documents answer it. Null: not checked.")


class DraftCitationResponse(BaseModel):
    question: int = Field(description="Counted from 1.")
    sentence: int | None = Field(description="Of the drafted reply, counted from 1.")
    available: bool = Field(description="False once you may not read it, or it was replaced.")
    title: str | None
    version: int | None
    section: str | None
    quotation: str | None


class DraftResponse(DraftSummaryResponse):
    message: str | None = Field(description="Why there is no reply, in words for staff.")
    approval_request_id: UUID | None = Field(description="Of a refund run, once it has asked.")
    case_changes: CaseChangesResponse | None = Field(
        description="What changed in the case after the AI asked for the refund, until this ended."
    )
    handover_reason: str | None
    failure_code: str | None
    provider: str
    model: str
    prompt_version: int
    case_version: int = Field(description="The case as it is now. Send it when you accept.")
    state: DraftStatus | None = Field(description="Null until the draft is finished.")
    expires_at: datetime | None = Field(
        description="When it ends without a decision. Null until it is finished, and once decided."
    )
    outdated_reasons: list[Outdated]
    messages_left_out: bool
    summary: str | None = Field(description="Only for staff: it may use internal notes.")
    questions: list[DraftQuestionResponse]
    classification: ClassificationDraftResponse | None
    reply: ReplyDraftResponse | None
    citations: list[DraftCitationResponse]


class RefundRunStoppedResponse(BaseModel):
    id: UUID
    case_id: UUID
    status: DraftRunStatus
    request: AfterStop = Field(description="What became of the request to the manager.")
    message: str


def stopped_response(stopped: StoppedRun) -> RefundRunStoppedResponse:
    run = stopped.run
    return RefundRunStoppedResponse(
        id=run.id,
        case_id=run.case_id,
        status=run.status,
        request=stopped.request,
        message=draft_messages.stopped_message(stopped.request),
    )


def _summary(run: DraftRun) -> dict:
    return {name: getattr(run, name) for name in DraftSummaryResponse.model_fields}


def draft_list_response(page: DraftPage) -> DraftListResponse:
    items = [DraftSummaryResponse(**_summary(run)) for run in page.runs]
    return DraftListResponse(items=items, total=page.total)


def preview_response(preview: ReplyPreview) -> ReplyPreviewResponse:
    listed = preview.without_source
    new = sum(found.sentence is None for found in listed)
    return ReplyPreviewResponse(
        text=preview.text,
        sources=preview.sources,
        warning=draft_messages.no_source_warning(new, len(listed) - new) if listed else None,
        sentences_without_source=[
            SentenceWithoutSourceResponse(
                label=draft_messages.NEW_SENTENCE
                if found.sentence is None
                else draft_messages.CHANGED_SENTENCE,
                position=found.position,
                text=found.text,
                drafted_sentence=found.sentence,
                drafted_text=found.drafted,
                documents=list(found.titles),
            )
            for found in listed
        ],
        confirmation=preview.confirmation,
    )


def draft_response(view: DraftView) -> DraftResponse:
    run, draft = view.run, view.draft
    code = draft_messages.handover_code(draft.handover_reason, draft.questions) if draft else None
    if run.failure_code:
        message = draft_messages.failure_message(
            run.failure_code, has_asked=run.approval_request_id is not None
        )
    elif run.status is DraftRunStatus.STOPPED:
        message = draft_messages.STOPPED
    else:
        message = draft_messages.handover_message(code) if code else None
    return DraftResponse(
        **_summary(run),
        message=message,
        approval_request_id=run.approval_request_id,
        case_changes=case_changes_response(view.changes, BEFORE_SENDING),
        handover_reason=code,
        failure_code=run.failure_code,
        provider=run.provider,
        model=run.model,
        prompt_version=run.prompt_version,
        case_version=view.case_version,
        state=view.state,
        expires_at=view.expires_at,
        outdated_reasons=sorted(view.outdated),
        messages_left_out=bool(draft and draft.messages_left_out),
        summary=draft and draft.summary,
        questions=[
            DraftQuestionResponse(text=q["text"], verdict=q["verdict"])
            for q in (draft.questions if draft else [])
        ],
        classification=_classification(view),
        reply=_reply(view),
        citations=[
            DraftCitationResponse(
                question=c.citation.question + 1,
                sentence=None if c.citation.sentence is None else c.citation.sentence + 1,
                available=c.passage is not None,
                title=c.passage and c.passage.document.title,
                version=c.passage and c.passage.version.number,
                section=c.passage and c.passage.passage.section,
                quotation=c.citation.quotation if c.passage else None,
            )
            for c in view.citations
        ],
    )


def _decision(view: DraftView, part: DraftPart):
    found = next((d for d in view.decisions if d.decision.part is part), None)
    if found is None:
        return None, {}
    names = DraftDecisionResponse.model_fields
    return found, {name: getattr(found.decision, name) for name in names}


def _classification(view: DraftView) -> ClassificationDraftResponse | None:
    draft = view.draft
    if draft is None or draft.category is None:
        return None
    found, common = _decision(view, DraftPart.CLASSIFICATION)
    return ClassificationDraftResponse(
        category=draft.category,
        category_reason=draft.category_reason,
        priority=draft.priority,
        priority_reason=draft.priority_reason,
        decision=found
        and ClassificationDecisionResponse(
            **common, category=found.values.get("category"), priority=found.values.get("priority")
        ),
    )


def _reply(view: DraftView) -> ReplyDraftResponse | None:
    found, common = _decision(view, DraftPart.REPLY)
    # The decision stays when the texts of an old draft are deleted.
    if view.draft is None or (view.draft.reply is None and found is None):
        return None
    confirmed = "confirmed_sentences_without_source"
    return ReplyDraftResponse(
        text=view.draft.reply,
        decision=found
        and ReplyDecisionResponse(
            **common,
            note_id=found.decision.note_id,
            text=found.text,
            confirmed_sentences_without_source=found.values.get(confirmed, []),
            confirmed_new_sentences=found.values.get("confirmed_new_sentences", []),
        ),
    )
