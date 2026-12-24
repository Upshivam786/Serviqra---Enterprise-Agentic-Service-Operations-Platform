"""What the model may answer in each step. Anything else is refused, never repaired."""

import unicodedata
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.models import CaseCategory, CasePriority
from app.models.draft import (
    MAX_DRAFT_REASON_LENGTH,
    MAX_QUOTATION_LENGTH,
    MAX_SUMMARY_LENGTH,
    MIN_QUOTATION_LENGTH,
)
from app.services.draft_messages import MAX_QUESTIONS

MAX_QUOTATIONS = 3
MAX_SENTENCES = 15


def _plain(text: str) -> str:
    text = text.strip()
    # No characters that cannot be seen or that turn the direction of the text around.
    if not text or any(
        unicodedata.category(char) in {"Cc", "Cf", "Cs", "Co"} and char not in "\n\t\u200c\u200d"
        for char in text
    ):
        raise ValueError("not plain text")
    return text


PlainText = Annotated[str, AfterValidator(_plain)]


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)


class Classification(Answer):
    category: CaseCategory
    category_reason: Annotated[PlainText, Field(max_length=MAX_DRAFT_REASON_LENGTH)]
    priority: CasePriority
    priority_reason: Annotated[PlainText, Field(max_length=MAX_DRAFT_REASON_LENGTH)]


class CaseSummary(Answer):
    summary: Annotated[PlainText, Field(max_length=MAX_SUMMARY_LENGTH)]


class Questions(Answer):
    # The workflow refuses more than MAX_QUESTIONS, but keeps them for a person.
    questions: list[Annotated[PlainText, Field(max_length=200)]]


class Verdict(StrEnum):
    ANSWERED = "answered"
    PARTLY = "partly"
    NOT_ANSWERED = "not_answered"
    CONTRADICTORY = "contradictory"


class Quotation(Answer):
    passage_id: str
    text: Annotated[str, Field(min_length=MIN_QUOTATION_LENGTH, max_length=MAX_QUOTATION_LENGTH)]


class CheckedQuestion(Answer):
    question_id: str
    verdict: Verdict
    quotations: Annotated[list[Quotation], Field(max_length=MAX_QUOTATIONS)]


class SourceCheck(Answer):
    results: Annotated[list[CheckedQuestion], Field(max_length=MAX_QUESTIONS)]


def _one_line(text: str) -> str:
    if "\n" in text:
        raise ValueError("more than one line")
    return text


class ReplySentence(Answer):
    text: Annotated[PlainText, Field(max_length=600), AfterValidator(_one_line)]
    is_policy: bool
    quotation_ids: Annotated[list[str], Field(max_length=MAX_QUOTATIONS)]


class DraftedReply(Answer):
    sentences: Annotated[list[ReplySentence], Field(min_length=1, max_length=MAX_SENTENCES)]


class Support(StrEnum):
    SUPPORTED = "supported"
    NOT_SUPPORTED = "not_supported"
    NO_RULE = "no_rule"


class CheckedSentence(Answer):
    sentence_id: str
    verdict: Support


class ReplyCheck(Answer):
    results: Annotated[list[CheckedSentence], Field(max_length=MAX_SENTENCES)]
