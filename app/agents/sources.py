"""Whether passages answer a question: what the model says, checked by code (design, section 7).

A score of the search never decides this. The model has to prove its verdict
with quotations, and only code decides whether these are real.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.agents.answers import SourceCheck, Verdict
from app.agents.redaction import Redactor
from app.models.draft import MAX_QUOTATION_LENGTH, MIN_QUOTATION_LENGTH
from app.services.chat_errors import UnusableAnswerError
from app.services.knowledge_search import FoundPassage


def one_line(text: str) -> str:
    """Spaces and line breaks do not count when texts are compared."""
    return " ".join(text.split())


@dataclass(frozen=True)
class OpenQuestion:
    """A question for which something was found."""

    index: int  # its position among all questions of the run
    text: str = field(repr=False)
    passages: Sequence[FoundPassage] = field(repr=False)


def request_data(questions: Sequence[OpenQuestion], redactor: Redactor) -> dict[str, Any]:
    """Short labels instead of our IDs, which only code turns back."""
    return {
        "questions": [
            {
                "question_id": f"q{question.index + 1}",
                "question": question.text,
                "passages": [
                    {
                        "passage_id": _label(question, n),
                        "title": redactor.clean(found.document.title),
                        "section": redactor.clean(found.passage.section),
                        "text": redactor.clean(found.passage.text),
                    }
                    for n, found in enumerate(question.passages)
                ],
            }
            for question in questions
        ]
    }


def _label(question: OpenQuestion, n: int) -> str:
    return f"q{question.index + 1}p{n + 1}"


def verified(
    questions: Sequence[OpenQuestion], answer: SourceCheck, readable: Sequence[FoundPassage]
) -> tuple[dict[int, Verdict], list[dict[str, Any]]]:
    """The verdicts, and the quotations as citations. Raises if any of them is not true.

    `readable` is what may be read now, after the answer: a document could have
    been taken away while the model was thinking.
    """
    by_id = {f"q{question.index + 1}": question for question in questions}
    if sorted(result.question_id for result in answer.results) != sorted(by_id):
        raise UnusableAnswerError("wrong_questions")
    now = {found.passage.id: found for found in readable}
    verdicts: dict[int, Verdict] = {}
    citations: list[dict[str, Any]] = []
    for result in answer.results:
        question = by_id[result.question_id]
        labels = {_label(question, n): f.passage.id for n, f in enumerate(question.passages)}
        for quotation in result.quotations:
            found = now.get(labels.get(quotation.passage_id))
            if found is None:
                raise UnusableAnswerError("unknown_passage")
            text = one_line(quotation.text)
            if not MIN_QUOTATION_LENGTH <= len(text) <= MAX_QUOTATION_LENGTH:
                raise UnusableAnswerError("wrong_quotation_length")
            if text not in one_line(found.passage.text):
                raise UnusableAnswerError("quotation_not_in_passage")
            citations.append(_citation(question.index, found, text))
        if result.verdict is Verdict.ANSWERED and not result.quotations:
            raise UnusableAnswerError("no_quotation")
        verdicts[question.index] = result.verdict
    return verdicts, citations


def still_holds(citation: dict[str, Any], found: FoundPassage | None) -> bool:
    """Whether the passage may still be read, and says what was quoted."""
    return (
        found is not None
        and str(found.version.id) == citation["version_id"]
        and citation["quotation"] in one_line(found.passage.text)
    )


def _citation(question: int, found: FoundPassage, text: str) -> dict[str, Any]:
    ids: dict[str, UUID] = {"chunk_id": found.passage.id, "version_id": found.version.id}
    return {"question": question, "quotation": text} | {name: str(i) for name, i in ids.items()}
