"""What the model may answer in each step. Anything else is refused, never repaired."""

import unicodedata
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.models import CaseCategory, CasePriority
from app.models.draft import MAX_DRAFT_REASON_LENGTH, MAX_SUMMARY_LENGTH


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
