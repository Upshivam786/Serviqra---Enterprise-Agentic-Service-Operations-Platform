"""Measuring how well a search finds the sample policies (Phase 4 design, section 14).

96 fixed questions. 68 of them choose the lowest accepted score, and the other 28
measure the result. It sends the questions to the embedding provider, so
they are sample data too. No text of a document is read.
"""

import json
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from sqlalchemy.orm import Session

from app.models import DocumentReaders, RoleName
from app.repositories import documents as document_repository
from app.repositories import knowledge_index as index_repository
from app.services import policy_import
from app.services.embeddings import describes
from app.services.errors import SearchUnavailableError
from app.services.knowledge_search import MAX_DOCUMENTS, MAX_RESULTS, SearchEngine
from app.services.seed import DATA_DIR

# From the design. They are never changed to get a pass.
TARGETS = {"right_first": 0.75, "right_in_three": 0.90, "nothing_found": 0.80}


@dataclass(frozen=True)
class Question:
    id: int
    use: Literal["tune", "measure"]
    asker: RoleName
    policy: str | None  # the title that answers it, or none does
    may_read: bool  # whether the asker may read that policy
    question: str

    @property
    def kind(self) -> Literal["answered", "none", "hidden"]:
        if self.policy is None:
            return "none"
        return "answered" if self.may_read else "hidden"


@dataclass(frozen=True)
class Answer:
    question: Question
    found: Sequence[tuple[str, float]]  # titles and scores, best first, without a lowest score

    def titles(self, min_score: float) -> list[str]:
        return [title for title, score in self.found if score >= min_score]


@dataclass(frozen=True)
class Quality:
    right_first: float
    right_in_three: float
    nothing_found: float
    hidden_shown: int
    failed: Sequence[tuple[Question, Sequence[str]]]  # and the titles that were found

    @property
    def meets_targets(self) -> bool:
        reached = all(getattr(self, name) >= target for name, target in TARGETS.items())
        return reached and self.hidden_shown == 0


def load_questions(data_dir: Path = DATA_DIR) -> list[Question]:
    """The first set, and a second one written later, half of which measures.

    The first set was already used to measure once, so now it can only help to
    choose the lowest score.
    """
    titles = {policy.id: policy.title for policy in policy_import.load(data_dir)}
    questions = []
    for name in ("policy_questions.json", "policy_questions_2.json"):
        for row in json.loads((data_dir / name).read_text(encoding="utf-8")):
            questions.append(
                Question(
                    id=row["id"],
                    use=row["use"] if name == "policy_questions_2.json" else "tune",
                    asker=RoleName(row["asker"]),
                    policy=row["policy"] and titles[row["policy"]],
                    may_read=row["may_read"],
                    question=row["question"],
                )
            )
    return questions


def missing_policies(session: Session, *, with_examples: bool = False) -> list[str]:
    """Sample policies that are not published as they are. Without them no result counts."""
    missing = []
    examples = policy_import.load_examples() if with_examples else []
    for policy in [*policy_import.load(), *examples]:
        document = document_repository.by_title(session, policy.title)
        version = document and document_repository.published_version(session, document.id)
        if (
            version is None
            or version.sha256 != sha256(policy.content).hexdigest()
            or document.readers is not policy.readers
        ):
            missing.append(policy.title)
    return missing


def ask_all(
    session: Session,
    engine: SearchEngine,
    questions: Sequence[Question],
    on_answer: Callable[[], None] = lambda: None,
) -> list[Answer]:
    """Ask Qdrant with the same filter as a search, but keep every score."""
    index = index_repository.active(session)
    if index is None or not describes(engine.embedder, index):
        raise SearchUnavailableError
    if index.min_score != engine.embedder.min_score:
        raise SearchUnavailableError  # searches still use another score than the settings
    answers = []
    for question in questions:
        readers = {DocumentReaders.EVERYONE}
        if question.asker is not RoleName.CUSTOMER:
            readers.add(DocumentReaders.STAFF)
        versions = document_repository.readable_versions(
            session, [(readers, {question.asker})], MAX_DOCUMENTS
        )
        session.commit()
        vector = engine.embedder.embed_question(question.question)
        scored = engine.store.search_scored(
            index.collection, versions, vector, min_score=-1, limit=MAX_RESULTS
        )
        rows = document_repository.passages(session, [chunk_id for chunk_id, _ in scored])
        titles = {chunk.id: document.title for chunk, _, document in rows}
        session.commit()
        answers.append(Answer(question, [(titles[id_], score) for id_, score in scored]))
        on_answer()
    return answers


def measure(answers: Collection[Answer], min_score: float) -> Quality:
    def share(kind: str, is_right: Callable[[Question, list[str]], bool]) -> float:
        rows = [answer for answer in answers if answer.question.kind == kind]
        return sum(is_right(row.question, row.titles(min_score)) for row in rows) / len(rows)

    failed, hidden = [], 0
    for answer in answers:
        question, titles = answer.question, answer.titles(min_score)
        hidden += question.kind == "hidden" and question.policy in titles
        if question.kind == "answered" and titles[:1] != [question.policy]:
            failed.append((question, titles))
        elif question.kind == "none" and titles:
            failed.append((question, titles))
    return Quality(
        right_first=share("answered", lambda q, titles: titles[:1] == [q.policy]),
        right_in_three=share("answered", lambda q, titles: q.policy in titles[:3]),
        nothing_found=share("none", lambda _, titles: not titles),
        hidden_shown=hidden,
        failed=failed,
    )


def choose_min_score(answers: Collection[Answer]) -> float:
    """The score with the best sum of "right in the first three" and "nothing found".

    Between two scores that were seen, the result stays the same. Neighbouring
    ranges that are equally good count as one, and the middle of the widest is taken.
    """
    seen = sorted({score for answer in answers for _, score in answer.found})
    ranges: list[tuple[float, float, float]] = []  # (how good, from, to)
    for low, high in zip([seen[0] - 0.01, *seen], [*seen, seen[-1] + 0.01], strict=True):
        quality = measure(answers, (low + high) / 2)
        total = quality.right_in_three + quality.nothing_found
        if ranges and ranges[-1][0] == total:
            low = ranges.pop()[1]
        ranges.append((total, low, high))
    _, low, high = max(ranges, key=lambda found: (found[0], found[2] - found[1]))
    return (low + high) / 2
