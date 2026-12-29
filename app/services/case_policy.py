"""Who may do what to a case: pure decisions, no I/O.

This module never touches the database, SQLAlchemy, FastAPI or the audit log,
and has no side effects. It decides from plain facts that services collect.

`deny_*` functions return the error to raise, or None when the action is
allowed. Every one applies the same order:

    not visible -> 404, relation not allowed -> 403,
    case state -> 409, values and eligibility -> 422

The customer-plus-staff conflict (R3) comes before all of these: it is refused
when the CallerContext is built (app/services/caller.py).
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.models import CaseContentKind, CaseStatus, CaseVisibility, RoleName
from app.services.errors import (
    AlreadyAssignedError,
    ApprovalOpenError,
    AssigneeNotEligibleError,
    AssigneeRequiredError,
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    DomainError,
    InactiveTeamError,
    InvalidTransitionError,
    MissingContentError,
    NotClaimableError,
)

STAFF_ROLES = frozenset(
    {RoleName.SUPPORT_AGENT, RoleName.MANAGER, RoleName.ADMINISTRATOR, RoleName.AUDITOR}
)


def has_role_conflict(roles: Iterable[RoleName]) -> bool:
    """R3: the customer role together with any staff role."""
    roles = frozenset(roles)
    return RoleName.CUSTOMER in roles and bool(roles & STAFF_ROLES)


@dataclass(frozen=True)
class CallerContext:
    """The caller, as policy sees it. Build it only with caller.build_caller_context."""

    user_id: UUID
    is_customer: bool  # holds the customer role (customer_id alone does not prove it)
    customer_id: UUID | None  # the linked customer record, if any (Q7)
    staff_roles: frozenset[RoleName]
    team_ids: frozenset[UUID]  # every membership: decides queue visibility (Q1)
    active_team_ids: frozenset[UUID]  # memberships of active teams: decides claims

    def __post_init__(self) -> None:
        if self.is_customer and self.staff_roles:
            raise ValueError("a caller is either a customer or staff (R3)")
        if self.customer_id is not None and not self.is_customer:
            raise ValueError("only a customer caller has a customer record")
        if not self.staff_roles <= STAFF_ROLES:
            raise ValueError("staff_roles may hold staff roles only")
        if not self.active_team_ids <= self.team_ids:
            raise ValueError("active teams must be a subset of all teams")


@dataclass(frozen=True)
class CaseFacts:
    customer_id: UUID
    team_id: UUID | None
    assigned_to_user_id: UUID | None
    status: CaseStatus

    @classmethod
    def of(cls, case: Any) -> "CaseFacts":
        """Copy the scalars policy needs from a loaded case."""
        return cls(
            customer_id=case.customer_id,
            team_id=case.team_id,
            assigned_to_user_id=case.assigned_to_user_id,
            status=CaseStatus(case.status),
        )


@dataclass(frozen=True)
class EligibilityFacts:
    """About a team and a would-be assignee, read by the service under row locks."""

    team_active: bool
    is_member: bool
    user_active: bool
    is_support_agent: bool


class Actor(StrEnum):
    OWNER = "owner"  # the customer whose case it is
    ASSIGNEE = "assignee"  # the support agent the case is assigned to
    QUEUE_AGENT = "queue_agent"  # a support agent of the team of an unassigned case
    MANAGER = "manager"
    ADMINISTRATOR = "administrator"
    AUDITOR = "auditor"
    SYSTEM = "system"  # internal calls only; never a user


class Operation(StrEnum):
    CHANGE_STATUS = "change_status"
    ESCALATE = "escalate"
    CONFIRM_CLOSURE = "confirm_closure"
    REOPEN = "reopen"
    SYSTEM = "system"


A, M = Actor.ASSIGNEE, Actor.MANAGER
S = CaseStatus

# The approved lifecycle: exactly these 17 pairs, and nothing else (D14).
TRANSITIONS: Mapping[tuple[CaseStatus, CaseStatus], Mapping[Operation, frozenset[Actor]]] = {
    (S.OPEN, S.IN_PROGRESS): {Operation.CHANGE_STATUS: frozenset({A, M})},
    (S.OPEN, S.ESCALATED): {Operation.ESCALATE: frozenset({A, M})},
    (S.IN_PROGRESS, S.WAITING_FOR_APPROVAL): {Operation.SYSTEM: frozenset({Actor.SYSTEM})},
    (S.IN_PROGRESS, S.WAITING_FOR_CUSTOMER): {Operation.CHANGE_STATUS: frozenset({A, M})},
    (S.IN_PROGRESS, S.ESCALATED): {Operation.ESCALATE: frozenset({A, M})},
    (S.IN_PROGRESS, S.RESOLVED): {Operation.CHANGE_STATUS: frozenset({A, M})},
    (S.WAITING_FOR_APPROVAL, S.IN_PROGRESS): {Operation.SYSTEM: frozenset({Actor.SYSTEM})},
    (S.WAITING_FOR_APPROVAL, S.ESCALATED): {Operation.ESCALATE: frozenset({A, M})},
    (S.WAITING_FOR_CUSTOMER, S.IN_PROGRESS): {
        Operation.CHANGE_STATUS: frozenset({A, M}),
        Operation.SYSTEM: frozenset({Actor.SYSTEM}),  # the customer replied (D4)
    },
    (S.WAITING_FOR_CUSTOMER, S.ESCALATED): {Operation.ESCALATE: frozenset({A, M})},
    (S.WAITING_FOR_CUSTOMER, S.RESOLVED): {Operation.CHANGE_STATUS: frozenset({A, M})},
    (S.ESCALATED, S.IN_PROGRESS): {Operation.CHANGE_STATUS: frozenset({M})},  # D6
    (S.ESCALATED, S.WAITING_FOR_APPROVAL): {Operation.SYSTEM: frozenset({Actor.SYSTEM})},
    (S.ESCALATED, S.RESOLVED): {Operation.CHANGE_STATUS: frozenset({M})},  # D6
    (S.RESOLVED, S.CLOSED): {
        Operation.CONFIRM_CLOSURE: frozenset({Actor.OWNER}),  # the customer (D8)
        Operation.CHANGE_STATUS: frozenset({M}),  # a manager (D8)
    },
    (S.RESOLVED, S.IN_PROGRESS): {Operation.CHANGE_STATUS: frozenset({A, M})},  # D7
    (S.CLOSED, S.IN_PROGRESS): {Operation.REOPEN: frozenset({M, Actor.ADMINISTRATOR})},
}

# Anyone who may use an operation on at least one pair.
OPERATION_ACTORS: Mapping[Operation, frozenset[Actor]] = {
    operation: frozenset().union(
        *(by_op[operation] for by_op in TRANSITIONS.values() if operation in by_op)
    )
    for operation in Operation
}

CLAIMABLE_STATUSES = frozenset({S.OPEN, S.IN_PROGRESS, S.WAITING_FOR_CUSTOMER})  # R4
# D11: an assigned case opens its order to the agent until it is closed.
ORDER_ACCESS_STATUSES = frozenset(S) - {S.CLOSED}
READ_ALL_ROLES = frozenset({RoleName.MANAGER, RoleName.ADMINISTRATOR, RoleName.AUDITOR})
NOTE_AUTHORS = frozenset({Actor.OWNER, A, M})  # C3


# --- Relations and visibility ---------------------------------------------------


def actors_for(caller: CallerContext, case: CaseFacts) -> frozenset[Actor]:
    actors = set()
    if caller.is_customer and caller.customer_id is not None:
        if case.customer_id == caller.customer_id:
            actors.add(Actor.OWNER)
    if RoleName.SUPPORT_AGENT in caller.staff_roles:
        if case.assigned_to_user_id == caller.user_id:
            actors.add(Actor.ASSIGNEE)
        elif case.assigned_to_user_id is None and case.team_id in caller.team_ids:
            actors.add(Actor.QUEUE_AGENT)  # inactive teams included (Q1)
    for role, actor in (
        (RoleName.MANAGER, Actor.MANAGER),
        (RoleName.ADMINISTRATOR, Actor.ADMINISTRATOR),
        (RoleName.AUDITOR, Actor.AUDITOR),
    ):
        if role in caller.staff_roles:
            actors.add(actor)
    return frozenset(actors)


def can_view(caller: CallerContext, case: CaseFacts) -> bool:
    return bool(actors_for(caller, case))


@dataclass(frozen=True)
class CaseScope:
    """Which cases a caller may list, as plain data a query can filter by.

    A case is in scope if any one criterion matches; with none set, no case is.
    """

    every_case: bool = False
    customer_id: UUID | None = None
    assignee_id: UUID | None = None
    queue_team_ids: frozenset[UUID] = frozenset()  # unassigned cases of these teams


def case_scope(caller: CallerContext) -> CaseScope:
    """can_view for lists: must admit exactly the cases can_view admits (tested)."""
    if caller.staff_roles & READ_ALL_ROLES:
        return CaseScope(every_case=True)
    if RoleName.SUPPORT_AGENT in caller.staff_roles:
        return CaseScope(assignee_id=caller.user_id, queue_team_ids=caller.team_ids)
    return CaseScope(customer_id=caller.customer_id)


def deny_assignment_filter(caller: CallerContext) -> DomainError | None:
    """D5: the number of matches would tell a customer whether somebody has their case."""
    return None if sees_internal_fields(caller) else CasePermissionError()


def visible_visibilities(caller: CallerContext, case: CaseFacts) -> frozenset[CaseVisibility]:
    """Which notes and history entries the caller may read on a visible case."""
    actors = actors_for(caller, case)
    if not actors:
        return frozenset()
    if actors - {Actor.OWNER}:
        return frozenset(CaseVisibility)
    return frozenset({CaseVisibility.CUSTOMER})


def sees_internal_fields(caller: CallerContext) -> bool:
    """D5: only staff see a case's priority, team and assignee, in history as well."""
    return bool(caller.staff_roles)


def read_requires_audit(caller: CallerContext) -> bool:
    """Administrator and auditor reads are recorded (D10)."""
    return bool(caller.staff_roles & {RoleName.ADMINISTRATOR, RoleName.AUDITOR})


def is_privileged(operation: Operation) -> bool:
    """Reopening a closed case is a privileged action in the audit log."""
    return operation is Operation.REOPEN


def grants_order_access(caller: CallerContext, case: CaseFacts) -> bool:
    """D11: a support agent reads an order through an assigned case that is not closed."""
    return Actor.ASSIGNEE in actors_for(caller, case) and case.status in ORDER_ACCESS_STATUSES


@dataclass(frozen=True)
class OrderScope:
    """Which orders a caller may read. At most one criterion is set; with none, no order."""

    every_order: bool = False
    customer_id: UUID | None = None
    assignee_id: UUID | None = None  # through cases, as grants_order_access allows (tested)


def order_scope(caller: CallerContext) -> OrderScope:
    if caller.staff_roles & READ_ALL_ROLES:
        return OrderScope(every_order=True)
    if RoleName.SUPPORT_AGENT in caller.staff_roles:
        return OrderScope(assignee_id=caller.user_id)
    return OrderScope(customer_id=caller.customer_id)


def order_read_requires_audit(caller: CallerContext) -> bool:
    """Administrators and auditors (C2, D10), and agents reading through a case (D11)."""
    return read_requires_audit(caller) or order_scope(caller).assignee_id is not None


def deny_customer_profile(caller: CallerContext, case: CaseFacts) -> DomainError | None:
    """D37: whoever may read the orders of the case's customer because of this case.

    An agent of the queue sees the case, but not yet who the customer is.
    """
    denial, actors = _deny(caller, case, frozenset(Actor) - {Actor.QUEUE_AGENT, Actor.SYSTEM})
    if denial or actors != {Actor.ASSIGNEE}:
        return denial
    return None if grants_order_access(caller, case) else CasePermissionError()


def customer_read_requires_audit(caller: CallerContext) -> bool:
    """Agents, administrators and auditors, as for orders (D37)."""
    return order_read_requires_audit(caller)


# --- The team directory ---------------------------------------------------------


def deny_team_directory(caller: CallerContext) -> DomainError | None:
    """Staff look up teams and agents to assign cases; customers never do (D5)."""
    return None if caller.staff_roles else CasePermissionError()


def directory_team_ids(caller: CallerContext) -> frozenset[UUID] | None:
    """The active teams a caller may look up: an agent's own, or None for every one."""
    return None if caller.staff_roles & READ_ALL_ROLES else caller.active_team_ids


# --- Decisions ------------------------------------------------------------------


def deny_create(caller: CallerContext) -> DomainError | None:
    """D1, Q7: customers with a linked customer record create cases."""
    if caller.is_customer and caller.customer_id is not None:
        return None
    return CasePermissionError()


def deny_view(caller: CallerContext, case: CaseFacts) -> DomainError | None:
    return None if can_view(caller, case) else CaseNotFoundError()


def _deny(
    caller: CallerContext, case: CaseFacts, allowed: frozenset[Actor]
) -> tuple[DomainError | None, frozenset[Actor]]:
    actors = actors_for(caller, case)
    if not actors:
        return CaseNotFoundError(), actors
    if not actors & allowed:
        return CasePermissionError(), actors
    return None, actors


def deny_edit_fields(caller: CallerContext, case: CaseFacts) -> DomainError | None:
    """Subject, category and priority: the assignee or a manager, resolved included (Q2)."""
    denial, _ = _deny(caller, case, frozenset({A, M}))
    if denial:
        return denial
    return CaseClosedError() if case.status is S.CLOSED else None


def deny_assignment(caller: CallerContext, case: CaseFacts) -> DomainError | None:
    """Team, assignee and unassignment: managers, resolved included (Q2)."""
    denial, _ = _deny(caller, case, frozenset({M}))
    if denial:
        return denial
    return CaseClosedError() if case.status is S.CLOSED else None


def deny_team(team_active: bool) -> DomainError | None:
    """A case goes only into the queue of an active team."""
    return None if team_active else InactiveTeamError()


def deny_eligibility(facts: EligibilityFacts) -> DomainError | None:
    """The team and the would-be assignee, as read under row locks."""
    if not facts.team_active:
        return InactiveTeamError()
    if not (facts.is_member and facts.user_active and facts.is_support_agent):
        return AssigneeNotEligibleError()
    return None


def deny_claim(
    caller: CallerContext, case: CaseFacts, facts: EligibilityFacts | None = None
) -> DomainError | None:
    """R4. Call once before locking, then again with the facts read under lock."""
    actors = actors_for(caller, case)
    if not actors:
        return CaseNotFoundError()
    if RoleName.SUPPORT_AGENT not in caller.staff_roles:
        return CasePermissionError()
    if case.status is S.CLOSED:
        return CaseClosedError()
    if case.assigned_to_user_id is not None:
        return AlreadyAssignedError()
    if case.status not in CLAIMABLE_STATUSES:
        return NotClaimableError()
    if case.team_id not in caller.active_team_ids:
        return InactiveTeamError()  # visible through an inactive team (Q1)
    return deny_eligibility(facts) if facts is not None else None


def required_content(
    from_status: CaseStatus, to_status: CaseStatus, operation: Operation
) -> CaseContentKind | None:
    """The free text a transition must carry (escalation, reopening, resolution)."""
    if operation is Operation.ESCALATE:
        return CaseContentKind.ESCALATION_REASON
    if operation is Operation.REOPEN:
        return CaseContentKind.REOPEN_REASON
    if to_status is S.RESOLVED:
        return CaseContentKind.RESOLUTION_SUMMARY
    return None


def deny_operation(
    caller: CallerContext, case: CaseFacts, operation: Operation
) -> DomainError | None:
    """Whether the caller may use this operation on the case in any status at all."""
    denial, _ = _deny(caller, case, OPERATION_ACTORS[operation] - {Actor.SYSTEM})
    return denial


def deny_transition(
    caller: CallerContext,
    case: CaseFacts,
    to_status: CaseStatus,
    operation: Operation,
    *,
    has_open_approval: bool,
    has_content: bool = False,
) -> DomainError | None:
    """A user-initiated status change. System changes use deny_system_transition."""
    denial, actors = _deny(caller, case, OPERATION_ACTORS[operation] - {Actor.SYSTEM})
    if denial:
        return denial
    if case.status is S.CLOSED and operation is not Operation.REOPEN:
        return CaseClosedError()
    allowed = TRANSITIONS.get((case.status, to_status), {}).get(operation)
    if allowed is None:
        return InvalidTransitionError()
    if not actors & allowed:
        return CasePermissionError()
    if has_open_approval and case.status is S.ESCALATED:
        return ApprovalOpenError()  # D23: or the action could run on a finished case
    if (case.status, to_status) == (S.OPEN, S.IN_PROGRESS) and case.assigned_to_user_id is None:
        return AssigneeRequiredError()  # Q3
    if required_content(case.status, to_status, operation) and not has_content:
        return MissingContentError()
    return None


def deny_system_transition(case: CaseFacts, to_status: CaseStatus) -> DomainError | None:
    allowed = TRANSITIONS.get((case.status, to_status), {}).get(Operation.SYSTEM)
    return None if allowed else InvalidTransitionError()


def deny_add_note(
    caller: CallerContext, case: CaseFacts, visibility: CaseVisibility
) -> DomainError | None:
    """C3: the owner (customer-visible only), the assignee or a manager; never on closed."""
    denial, actors = _deny(caller, case, NOTE_AUTHORS)
    if denial:
        return denial
    if actors & NOTE_AUTHORS == {Actor.OWNER} and visibility is not CaseVisibility.CUSTOMER:
        return CasePermissionError()
    return CaseClosedError() if case.status is S.CLOSED else None


def reply_moves_case(caller: CallerContext, case: CaseFacts) -> bool:
    """D4: the customer's note moves waiting_for_customer back to in_progress."""
    return Actor.OWNER in actors_for(caller, case) and case.status is S.WAITING_FOR_CUSTOMER
