"""AI drafts, for staff only: customers have no response shape here at all.

What the AI wrote and what a person made of it are always separate fields.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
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
)
from app.models.case import MAX_TEXT_LENGTH
from app.schemas.case import CaseVersion
from app.services import draft_messages
from app.services.draft_decisions import DraftPage, DraftView, Outdated, ReplyPreview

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
    confirmed_sentences: list[Annotated[int, Field(ge=1)]] = Field(
        default=[],
        max_length=100,
        description="Exactly the sentences that the preview names as losing their source.",
    )


class DraftRejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: RejectionReason


class LostSourceResponse(BaseModel):
    sentence: int = Field(description="Counted from 1. Send it back to confirm.")
    text: str = Field(description="The sentence as the AI drafted it.")
    documents: list[str] = Field(description="The documents that proved it.")


class ReplyPreviewResponse(BaseModel):
    text: str = Field(description="Exactly what the customer would get.")
    sources: str | None
    warning: str | None = Field(description="Show it before the agent accepts.")
    sentences_without_source: list[LostSourceResponse]


class DraftSummaryResponse(BaseModel):
    id: UUID
    case_id: UUID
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
    confirmed_sentences_without_source: list[int]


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
    handover_reason: str | None
    failure_code: str | None
    provider: str
    model: str
    prompt_version: int
    case_version: int = Field(description="The case as it is now. Send it when you accept.")
    state: DraftStatus | None = Field(description="Null until the draft is finished.")
    outdated_reasons: list[Outdated]
    messages_left_out: bool
    summary: str | None = Field(description="Only for staff: it may use internal notes.")
    questions: list[DraftQuestionResponse]
    classification: ClassificationDraftResponse | None
    reply: ReplyDraftResponse | None
    citations: list[DraftCitationResponse]


def _summary(run: DraftRun) -> dict:
    return {name: getattr(run, name) for name in DraftSummaryResponse.model_fields}


def draft_list_response(page: DraftPage) -> DraftListResponse:
    items = [DraftSummaryResponse(**_summary(run)) for run in page.runs]
    return DraftListResponse(items=items, total=page.total)


def preview_response(preview: ReplyPreview) -> ReplyPreviewResponse:
    numbers = [lost.sentence for lost in preview.lost]
    return ReplyPreviewResponse(
        text=preview.text,
        sources=preview.sources,
        warning=draft_messages.lost_sources_warning(numbers) if numbers else None,
        sentences_without_source=[
            LostSourceResponse(sentence=lost.sentence, text=lost.text, documents=list(lost.titles))
            for lost in preview.lost
        ],
    )


def draft_response(view: DraftView) -> DraftResponse:
    run, draft = view.run, view.draft
    code = draft_messages.handover_code(draft.handover_reason, draft.questions) if draft else None
    if run.failure_code:
        message = draft_messages.failure_message(run.failure_code)
    else:
        message = draft_messages.handover_message(code) if code else None
    return DraftResponse(
        **_summary(run),
        message=message,
        handover_reason=code,
        failure_code=run.failure_code,
        provider=run.provider,
        model=run.model,
        prompt_version=run.prompt_version,
        case_version=view.case_version,
        state=view.state,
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
        ),
    )
