"""Asking for a draft, and the life of a run until its draft is saved (design, sections 2 to 4).

Nothing here changes a case or reaches a customer. A run belongs to one worker at
a time, for as long as its row holds the time that worker wrote last. Whatever a
worker does is checked against that first, and so is the person it works for.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import (
    Case,
    Customer,
    Draft,
    DraftCitation,
    DraftRun,
    DraftRunStatus,
    DraftStatus,
    DraftStep,
    HandoverReason,
    RunKind,
)
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.repositories import drafts as draft_repository
from app.services import audit, draft_limits, draft_policy
from app.services.caller import load_caller_context, reload_caller_context
from app.services.case_assignment import case_change
from app.services.case_policy import CallerContext, CaseFacts
from app.services.draft_limits import DraftLimits
from app.services.draft_messages import handover_code
from app.services.draft_policy import CLAIM, MAX_ATTEMPTS, RETRY_DELAYS
from app.services.errors import (
    CaseNotFoundError,
    DomainError,
    DraftsOffError,
    NotFoundError,
    PermissionDeniedError,
    RunUnfinishedError,
)

logger = logging.getLogger(__name__)

ACCESS_LOST = "access_lost"
_NAMES = {RunKind.DRAFT: "draft", RunKind.REFUND: "refund_run"}  # in the audit records


class ClaimLostError(Exception):
    """The run has ended, or another worker took over."""


class AccessLostError(Exception):
    """The person this run works for may not have it any more. Nothing of it is kept."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DraftModel:
    """What makes the drafts. Saved with every run, so that results can be compared."""

    provider: str
    model: str
    prompt_version: int

    def made(self, run: DraftRun) -> bool:
        return (run.provider, run.model, run.prompt_version) == (
            self.provider,
            self.model,
            self.prompt_version,
        )


@dataclass
class DraftParts:
    """What a run has found out so far."""

    basis: dict[str, Any]  # case_version, last_message_id, order_updated_at
    messages_left_out: bool = False
    classification: dict[str, Any] | None = None
    summary: str | None = field(default=None, repr=False)
    questions: list[dict[str, Any]] = field(default_factory=list, repr=False)
    citations: list[dict[str, Any]] = field(default_factory=list, repr=False)
    reply: str | None = field(default=None, repr=False)  # only once it passed every check

    @property
    def is_empty(self) -> bool:
        return self.classification is None and self.summary is None


# --- For the support agent --------------------------------------------------------


def request_draft(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    model: DraftModel | None,
    limits: DraftLimits,
) -> DraftRun:
    """The case's unfinished run, or a new one. `model` is None while drafts are off."""
    return request_run(session, caller, case_id, model, limits, RunKind.DRAFT)


def request_run(
    session: Session,
    caller: CallerContext,
    case_id: UUID,
    model: DraftModel | None,
    limits: DraftLimits,
    kind: RunKind,
    *,
    check: Callable[[CallerContext, Case], None] = lambda _caller, _case: None,
) -> DraftRun:
    """`check` may refuse a new run. It is asked while the case is locked."""
    # Checked before locking too, so nobody can hold up a case that is not theirs.
    check_access(session, caller, case_repository.get_any(session, case_id))
    if model is None:
        raise DraftsOffError
    with case_change(session):
        case = case_repository.lock(session, case_id)
        current = reload_caller_context(session, caller)
        if current is None:
            raise CaseNotFoundError
        check_access(session, current, case)
        run = draft_repository.lock_unfinished(session, case_id)
        if run is not None:
            if run.requested_by_user_id == current.user_id:
                if run.kind is not kind:
                    raise RunUnfinishedError
                return run
            # Of someone who had the case before. It could only end like this anyway.
            end(session, run, DraftRunStatus.FAILED, ACCESS_LOST)
        check(current, case)
        draft_limits.check_request(session, current.user_id, limits)
        now = case_repository.clock(session)
        for draft in draft_repository.lock_open_drafts(session, case_id):
            draft.status, draft.closed_at = DraftStatus.OUTDATED, now
        run = DraftRun(
            case_id=case_id,
            requested_by_user_id=current.user_id,
            kind=kind,
            provider=model.provider,
            model=model.model,
            prompt_version=model.prompt_version,
        )
        session.add(run)
        session.flush()
        audit.record(
            session,
            action=f"{_NAMES[kind]}.requested",
            entity_type="draft_run",
            entity_id=run.id,
            actor_user_id=current.user_id,
            details={"case_id": str(case_id)},
        )
    return run


def _denial(session: Session, caller: CallerContext, case: Case | None) -> DomainError | None:
    if case is None:
        return CaseNotFoundError()
    # Read again: the mark could have been taken away.
    customer = session.get_one(Customer, case.customer_id, populate_existing=True)
    return draft_policy.deny_draft(caller, CaseFacts.of(case), is_sample=customer.is_sample)


def check_access(session: Session, caller: CallerContext, case: Case | None) -> None:
    """For asking and for deciding: only the assigned support agent."""
    denial = _denial(session, caller, case)
    if denial:
        raise denial


def current_caller(session: Session, user_id: UUID, case: Case | None) -> CallerContext:
    """The person as they are now, if they may still have a draft for this case."""
    caller = load_caller_context(session, user_id)
    denial = _denial(session, caller, case) if caller else CaseNotFoundError()
    if isinstance(denial, NotFoundError | PermissionDeniedError):
        raise AccessLostError(ACCESS_LOST)
    if denial:
        raise AccessLostError(denial.code)
    return caller


# --- For the draft worker -----------------------------------------------------------


@dataclass
class Claim:
    """One attempt of one worker."""

    run_id: UUID
    case_id: UUID
    user_id: UUID
    kind: RunKind
    until: datetime
    worked_ms: int
    attempts: int
    gives_up: bool  # every attempt was used, and the last one died
    since: float = field(default_factory=time.monotonic)

    def lock(self, session: Session) -> DraftRun:
        run = draft_repository.lock_run(session, self.run_id)
        if run is None or run.finished_at is not None or run.next_attempt_at != self.until:
            raise ClaimLostError
        return run

    def worked_now(self) -> int:
        return self.worked_ms + int((time.monotonic() - self.since) * 1000)

    def begin(self, session: Session, step: DraftStep) -> CallerContext:
        """Before every step: still ours, and still allowed. Commits."""
        with case_change(session):
            run = self.lock(session)
            case = session.get(Case, self.case_id, populate_existing=True)
            caller = current_caller(session, self.user_id, case)
            until = case_repository.clock(session) + CLAIM
            worked = self.worked_now()
            run.step, run.next_attempt_at, run.worked_ms = step, until, worked
        self.until, self.worked_ms, self.since = until, worked, time.monotonic()
        return caller


def claim(session: Session, run_id: UUID, limits: DraftLimits) -> Claim | None:
    """Take a run that is due. None if it is not, or if another worker was faster."""
    with case_change(session):
        run = draft_repository.lock_run(session, run_id)
        now = case_repository.clock(session)
        if run is None or run.finished_at is not None:
            return None
        if run.next_attempt_at is not None and run.next_attempt_at > now:
            return None
        if run.status is DraftRunStatus.WAITING_FOR_APPROVAL:
            asked = approval_repository.get_any(session, run.approval_request_id)
            if asked.finished_at is None:
                return None  # a manager still decides, or the refund is still being made
        gives_up = run.attempts >= MAX_ATTEMPTS
        if run.status is DraftRunStatus.RUNNING:
            # The worker before died in a step, and never said how long it had worked.
            run.worked_ms += int(limits.call_seconds * 1000)
        if not gives_up:
            run.attempts += 1
        run.status = DraftRunStatus.RUNNING
        run.next_attempt_at = now + CLAIM
        session.flush()
        result = Claim(
            run_id=run.id,
            case_id=run.case_id,
            user_id=run.requested_by_user_id,
            kind=run.kind,
            until=run.next_attempt_at,
            worked_ms=run.worked_ms,
            attempts=run.attempts,
            gives_up=gives_up,
        )
    return result


def try_later(session: Session, claim: Claim) -> bool:
    """Let go of a run after a temporary problem. False if that was the last attempt."""
    if claim.attempts >= MAX_ATTEMPTS:
        return False
    with case_change(session):
        run = claim.lock(session)
        run.status = DraftRunStatus.QUEUED
        run.worked_ms = claim.worked_now()
        run.next_attempt_at = case_repository.clock(session) + RETRY_DELAYS[claim.attempts - 1]
    return True


def finish(
    session: Session,
    claim: Claim,
    parts: DraftParts | None,
    *,
    failure_code: str | None = None,
    handover: HandoverReason | None = None,
) -> DraftRunStatus:
    """End the run and save its draft, in one transaction. Checks the person once more."""
    with case_change(session):
        case = case_repository.lock(session, claim.case_id)
        run = claim.lock(session)
        run.worked_ms = claim.worked_now()
        try:
            current_caller(session, claim.user_id, case)
        except AccessLostError as exc:
            parts, failure_code, handover = None, exc.code, None
        if failure_code:
            status = DraftRunStatus.FAILED
        else:
            status = DraftRunStatus.HANDED_OVER if handover else DraftRunStatus.READY
        questions = parts.questions if parts else []
        end(session, run, status, failure_code, handover_code(handover, questions))
        # Of a failed run, what was finished before is still useful.
        if parts is not None and not (failure_code and parts.is_empty):
            _save(session, run, parts, handover)
    return status


def end(
    session: Session,
    run: DraftRun,
    status: DraftRunStatus,
    code: str | None = None,
    handover: str | None = None,
    *,
    stopped_by: UUID | None = None,
) -> None:
    """For a run that is locked. Whoever still works on it loses it."""
    run.status, run.failure_code, run.stopped_by_user_id = status, code, stopped_by
    run.next_attempt_at = None
    run.finished_at = case_repository.clock(session)
    session.flush()
    draft_repository.delete_checkpoints(session, run.id)
    audit.record(
        session,
        action=f"{_NAMES[run.kind]}.finished",
        entity_type="draft_run",
        entity_id=run.id,
        actor_user_id=stopped_by,
        details={
            "case_id": str(run.case_id),
            "status": status.value,
            "failure_code": code,
            "handover_reason": handover,
        },
    )


def _save(
    session: Session, run: DraftRun, parts: DraftParts, handover: HandoverReason | None
) -> None:
    basis, classification = parts.basis, parts.classification or {}
    draft = Draft(
        run_id=run.id,
        summary=parts.summary,
        questions=parts.questions,
        reply=None if handover or run.status is DraftRunStatus.FAILED else parts.reply,
        handover_reason=handover,
        messages_left_out=parts.messages_left_out,
        case_version=basis["case_version"],
        last_message_id=basis["last_message_id"] and UUID(basis["last_message_id"]),
        order_updated_at=basis["order_updated_at"]
        and datetime.fromisoformat(basis["order_updated_at"]),
        **classification,
    )
    session.add(draft)
    session.flush()
    for citation in parts.citations:
        ids = {name: UUID(citation[name]) for name in ("chunk_id", "version_id")}
        session.add(DraftCitation(draft_id=draft.id, **citation | ids))
