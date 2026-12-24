"""Import the sample policies of `data/policies.json` as documents. Safe to repeat (D49).

They go through the same services as an administrator's uploads. So they wait
for a review, and only the administrator who imported them can approve them.
"""

import json
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path

from sqlalchemy.orm import Session

from app.models import DocumentReaders, MediaType, VersionStatus
from app.repositories import documents as document_repository
from app.services import documents
from app.services.case_policy import CallerContext
from app.services.errors import DuplicateVersionError, TitleTakenError, VersionInProgressError
from app.services.seed import DATA_DIR

# These two describe internal matters. Everyone may read the others.
FOR_STAFF = frozenset({"privacy", "refund_timing"})


class Outcome(StrEnum):
    IMPORTED = "imported"
    NEW_VERSION = "new version"
    UNCHANGED = "unchanged"
    NOT_FINISHED = "skipped: another version is not finished yet"
    NOT_A_SAMPLE = "skipped: a document with this title is not sample data"


@dataclass(frozen=True)
class SamplePolicy:
    id: str
    title: str
    content: bytes
    readers: DocumentReaders


def load(data_dir: Path = DATA_DIR) -> list[SamplePolicy]:
    return _load(data_dir / "policies.json")


def load_examples(data_dir: Path = DATA_DIR) -> list[SamplePolicy]:
    """Three documents with hidden instructions, only for measuring drafts."""
    return _load(data_dir / "draft_documents.json")


def _load(path: Path) -> list[SamplePolicy]:
    return [
        SamplePolicy(
            id=policy["id"],
            title=policy["title"],
            content=f"# {policy['title']}\n\n{policy['text']}\n".encode(),
            readers=DocumentReaders.STAFF
            if policy["id"] in FOR_STAFF
            else DocumentReaders.EVERYONE,
        )
        for policy in json.loads(path.read_text(encoding="utf-8"))
    ]


def import_policies(
    session: Session,
    caller: CallerContext,
    data_dir: Path = DATA_DIR,
    *,
    with_examples: bool = False,
) -> dict[str, Outcome]:
    """What happened to each policy, by title."""
    policies = load(data_dir) + (load_examples(data_dir) if with_examples else [])
    return {policy.title: _import(session, caller, policy) for policy in policies}


def _import(session: Session, caller: CallerContext, policy: SamplePolicy) -> Outcome:
    outcome = Outcome.NEW_VERSION
    document = document_repository.by_title(session, policy.title)
    if document is None:
        try:
            document = documents.create_document(
                session,
                caller,
                title=policy.title,
                readers=policy.readers,
                roles=[],
                is_sample=True,
            ).document
        except TitleTakenError:  # imported at the same moment
            document = document_repository.by_title(session, policy.title)
    if not document.is_sample:
        return Outcome.NOT_A_SAMPLE
    versions = document_repository.versions_of(session, [document.id])
    if not versions:  # new, or a first import stopped halfway
        outcome = Outcome.IMPORTED
    elif any(
        version.sha256 == sha256(policy.content).hexdigest()
        for version in versions
        # One that was replaced can come back. One that was discarded was not wanted.
        if version.status is not VersionStatus.REPLACED
    ):
        return Outcome.UNCHANGED
    try:
        documents.upload_version(
            session, caller, document.id, media_type=MediaType.MARKDOWN, content=policy.content
        )
    except DuplicateVersionError:
        return Outcome.UNCHANGED
    except VersionInProgressError:
        return Outcome.NOT_FINISHED
    return outcome
