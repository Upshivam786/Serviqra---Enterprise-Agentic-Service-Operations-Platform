"""Who may have a draft made and who may read one: pure decisions, no I/O (design, section 3).

The rules of cases stay in case_policy. This module only adds what is special
about drafts, in the same order: not visible -> 404, relation -> 403, state -> 409,
values -> 422.
"""

from datetime import timedelta
from uuid import UUID

from app.models import CaseStatus, CaseVisibility, RoleName
from app.services import case_policy
from app.services.case_policy import Actor, CallerContext, CaseFacts
from app.services.errors import (
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    DomainError,
    SampleCaseOnlyError,
)

MAX_ATTEMPTS = 3
RETRY_DELAYS = (timedelta(seconds=30), timedelta(minutes=2))
# A run belongs to one worker for this long after its last step.
CLAIM = timedelta(minutes=5)
# An open draft nobody decided about ends after this long.
EXPIRY = timedelta(days=7)
# The texts of a closed draft are deleted after this long.
KEEP_TEXTS = timedelta(days=90)


def deny_draft(caller: CallerContext, case: CaseFacts, *, is_sample: bool) -> DomainError | None:
    """Only the assigned support agent, and only for a synthetic customer (D62).

    Asked again before every step: the workflow may do nothing that this person
    may not do at that moment.
    """
    denial = deny_read(caller, case)
    if denial:
        return denial
    if Actor.ASSIGNEE not in case_policy.actors_for(caller, case):
        return CasePermissionError()
    if case.status is CaseStatus.CLOSED:
        return CaseClosedError()
    return None if is_sample else SampleCaseOnlyError()


def deny_stop(
    caller: CallerContext, case: CaseFacts, started_by: UUID | None
) -> DomainError | None:
    """The person who started the run, the agent who has the case now, and managers (D102).

    Whoever started it may stop it without having the case any more: it works in their
    name. `started_by` is None if there is no such run.
    """
    may_work = caller.staff_roles & {RoleName.SUPPORT_AGENT, RoleName.MANAGER}
    if may_work and caller.user_id == started_by:
        return None
    if case_policy.actors_for(caller, case) & {Actor.ASSIGNEE, Actor.MANAGER}:
        return None
    return deny_read(caller, case) or CasePermissionError()


def deny_read(caller: CallerContext, case: CaseFacts) -> DomainError | None:
    """Whoever may read the internal notes of the case.

    To its customer, drafts do not exist: the answer is that of a hidden case.
    """
    visible = case_policy.visible_visibilities(caller, case)
    return None if CaseVisibility.INTERNAL in visible else CaseNotFoundError()
