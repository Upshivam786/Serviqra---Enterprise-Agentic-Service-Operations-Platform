"""Case routes. Permissions are decided by the services through case_policy."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, status

from app.api.v1.pagination import PageOffset
from app.models import CaseNote, CaseStatus, CaseVisibility
from app.schemas.approval import ApprovalCreateRequest, ApprovalResponse, approval_response
from app.schemas.case import (
    CaseAssignmentRequest,
    CaseClosureRequest,
    CaseCreateRequest,
    CaseEditRequest,
    CaseNoteRequest,
    CaseReasonRequest,
    CaseStatusRequest,
    CustomerCaseDetailResponse,
    CustomerCaseListResponse,
    CustomerCaseResponse,
    CustomerNoteListResponse,
    CustomerNoteResponse,
    StaffCaseListResponse,
    StaffCasePageResponse,
    StaffCaseResponse,
    StaffNoteListResponse,
    StaffNoteResponse,
    case_detail_response,
    case_list_response,
    case_page_response,
    customer_note_list_response,
    note_response,
    staff_note_list_response,
)
from app.schemas.error import error_responses
from app.security.dependencies import ApprovalRulesDep, CurrentCaller, SessionDep, SettingsDep
from app.services import (
    approvals,
    case_assignment,
    case_edits,
    case_lifecycle,
    case_notes,
    case_people,
    case_policy,
    note_requests,
)
from app.services import cases as case_service
from app.services.errors import (
    AlreadyAssignedError,
    AlreadyRefundedError,
    AmountOverLimitError,
    ApprovalOpenError,
    AssigneeNotEligibleError,
    AssigneeRequiredError,
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    CaseWithoutOrderError,
    ConcurrentUpdateError,
    InactiveTeamError,
    InvalidCaseTextError,
    InvalidContentError,
    InvalidNoteTextError,
    InvalidTransitionError,
    MissingContentError,
    NotClaimableError,
    NotRefundableError,
    OrderNotAvailableError,
    RequestIdReusedError,
    RoleConflictError,
    StaleCaseError,
    TeamNotFoundError,
    UnexpectedContentError,
    UnsupportedCurrencyError,
)

router = APIRouter(prefix="/cases", tags=["cases"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        CasePermissionError, RoleConflictError, InvalidCaseTextError, OrderNotAvailableError
    ),
)
def create_case(
    body: CaseCreateRequest, caller: CurrentCaller, session: SessionDep
) -> CustomerCaseResponse:
    # Only customers create cases (D1), so the response is always the customer's.
    case = case_service.create_case(
        session,
        caller,
        subject=body.subject,
        description=body.description,
        category=body.category,
        order_id=body.order_id,
    )
    return CustomerCaseResponse.model_validate(case)


@router.get("", responses=error_responses(RoleConflictError, CasePermissionError))
def list_cases(
    caller: CurrentCaller,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
    assigned: Annotated[
        case_service.AssignedFilter | None,
        Query(description="Assigned to the caller, or to nobody. Only for staff."),
    ] = None,
    status: CaseStatus | None = None,
) -> CustomerCaseListResponse | StaffCaseListResponse:
    """The cases the caller may see, newest first. `total` counts only these."""
    page = case_service.list_cases(session, caller, limit, offset, assigned=assigned, status=status)
    return case_list_response(caller, page.cases, page.total)


@router.get("/{case_id}", responses=error_responses(RoleConflictError, CaseNotFoundError))
def get_case(
    case_id: UUID, caller: CurrentCaller, session: SessionDep
) -> CustomerCaseDetailResponse | StaffCasePageResponse:
    """The case and its history. Staff also get names, and the status changes open to them."""
    detail = case_service.get_case(session, caller, case_id)
    response = case_detail_response(caller, detail.case, detail.events, detail.content)
    if not case_policy.sees_internal_fields(caller):
        return response
    people = case_people.people_of_case(session, caller, detail)
    changes = case_lifecycle.possible_changes(session, caller, detail.case)
    return case_page_response(response, people, changes)


@router.put(
    "/{case_id}/assignment",
    responses=error_responses(
        CasePermissionError,
        RoleConflictError,
        CaseNotFoundError,
        TeamNotFoundError,
        CaseClosedError,
        StaleCaseError,
        ConcurrentUpdateError,
        InactiveTeamError,
        AssigneeNotEligibleError,
    ),
)
def assign_case(
    case_id: UUID, body: CaseAssignmentRequest, caller: CurrentCaller, session: SessionDep
) -> StaffCaseResponse:
    """Assign, reassign or unassign a case. Only managers may, so the response is for staff."""
    case = case_assignment.assign_case(
        session,
        caller,
        case_id,
        version=body.version,
        team_id=body.team_id,
        assignee_id=body.assigned_to_user_id,
    )
    return StaffCaseResponse.model_validate(case)


@router.post(
    "/{case_id}/claim",
    responses=error_responses(
        CasePermissionError,
        RoleConflictError,
        CaseNotFoundError,
        CaseClosedError,
        AlreadyAssignedError,
        NotClaimableError,
        StaleCaseError,
        ConcurrentUpdateError,
        InactiveTeamError,
        AssigneeNotEligibleError,
    ),
)
def claim_case(case_id: UUID, caller: CurrentCaller, session: SessionDep) -> StaffCaseResponse:
    """Take an unassigned case. Only support agents may, so the response is for staff."""
    return StaffCaseResponse.model_validate(case_assignment.claim_case(session, caller, case_id))


# Possible for every status change.
_TRANSITION_ERRORS = (
    CasePermissionError,
    RoleConflictError,
    CaseNotFoundError,
    InvalidTransitionError,
    StaleCaseError,
    ConcurrentUpdateError,
)


@router.post(
    "/{case_id}/status",
    responses=error_responses(
        *_TRANSITION_ERRORS,
        CaseClosedError,
        ApprovalOpenError,
        AssigneeRequiredError,
        MissingContentError,
        InvalidContentError,
        UnexpectedContentError,
    ),
)
def change_status(
    case_id: UUID, body: CaseStatusRequest, caller: CurrentCaller, session: SessionDep
) -> StaffCaseResponse:
    """Move a case on. Only staff may, so the response is for staff."""
    case = case_lifecycle.change_status(
        session,
        caller,
        case_id,
        version=body.version,
        status=body.status,
        resolution_summary=body.resolution_summary,
    )
    return StaffCaseResponse.model_validate(case)


@router.post(
    "/{case_id}/escalate",
    responses=error_responses(
        *_TRANSITION_ERRORS, CaseClosedError, MissingContentError, InvalidContentError
    ),
)
def escalate_case(
    case_id: UUID, body: CaseReasonRequest, caller: CurrentCaller, session: SessionDep
) -> StaffCaseResponse:
    """Escalate a case. Only staff may, so the response is for staff."""
    case = case_lifecycle.escalate_case(
        session, caller, case_id, version=body.version, reason=body.reason
    )
    return StaffCaseResponse.model_validate(case)


@router.post(
    "/{case_id}/confirm-closure",
    responses=error_responses(*_TRANSITION_ERRORS, CaseClosedError),
)
def confirm_closure(
    case_id: UUID, body: CaseClosureRequest, caller: CurrentCaller, session: SessionDep
) -> CustomerCaseResponse:
    """Close a resolved case. Only its customer may, so the response is the customer's."""
    case = case_lifecycle.confirm_closure(session, caller, case_id, version=body.version)
    return CustomerCaseResponse.model_validate(case)


@router.post(
    "/{case_id}/reopen",
    responses=error_responses(*_TRANSITION_ERRORS, MissingContentError, InvalidContentError),
)
def reopen_case(
    case_id: UUID, body: CaseReasonRequest, caller: CurrentCaller, session: SessionDep
) -> StaffCaseResponse:
    """Reopen a closed case. Only staff may, so the response is for staff."""
    case = case_lifecycle.reopen_case(
        session, caller, case_id, version=body.version, reason=body.reason
    )
    return StaffCaseResponse.model_validate(case)


@router.patch(
    "/{case_id}",
    responses=error_responses(
        CasePermissionError,
        RoleConflictError,
        CaseNotFoundError,
        CaseClosedError,
        StaleCaseError,
        ConcurrentUpdateError,
    ),
)
def edit_case(
    case_id: UUID, body: CaseEditRequest, caller: CurrentCaller, session: SessionDep
) -> StaffCaseResponse:
    """Change the category or priority. Only staff may, so the response is for staff."""
    case = case_edits.edit_case(
        session,
        caller,
        case_id,
        version=body.version,
        category=body.category,
        priority=body.priority,
    )
    return StaffCaseResponse.model_validate(case)


_NOTE_ERRORS = (
    CasePermissionError,
    RoleConflictError,
    CaseNotFoundError,
    CaseClosedError,
    ConcurrentUpdateError,
    RequestIdReusedError,
    InvalidNoteTextError,
)

IdempotencyKey = Annotated[
    UUID | None,
    Header(
        description="A new UUID for each text. If you send the same request again with the "
        "same key, it is saved only once, and you get the first answer."
    ),
]


def _add_note(
    session: SessionDep,
    caller: CurrentCaller,
    settings: SettingsDep,
    case_id: UUID,
    body: str,
    visibility: CaseVisibility,
    key: UUID | None,
) -> CaseNote:
    if key is None:
        return case_notes.add_note(session, caller, case_id, body=body, visibility=visibility)
    return note_requests.add_note_once(
        session,
        caller,
        case_id,
        body=body,
        visibility=visibility,
        request_id=key,
        hash_key=settings.tool_call_key,
    )


@router.get("/{case_id}/notes", responses=error_responses(RoleConflictError, CaseNotFoundError))
def list_notes(
    case_id: UUID,
    caller: CurrentCaller,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
) -> CustomerNoteListResponse | StaffNoteListResponse:
    """Replies, oldest first. Staff also get internal notes and the names of the authors."""
    page = case_notes.list_notes(session, caller, case_id, limit, offset)
    if not case_policy.sees_internal_fields(caller):
        return customer_note_list_response(caller, page.notes, page.total)
    people = case_people.people_of_notes(session, caller, page.case, page.notes)
    return staff_note_list_response(page.notes, page.total, people)


@router.post(
    "/{case_id}/replies",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(*_NOTE_ERRORS),
)
def add_reply(
    case_id: UUID,
    body: CaseNoteRequest,
    caller: CurrentCaller,
    session: SessionDep,
    settings: SettingsDep,
    idempotency_key: IdempotencyKey = None,
) -> CustomerNoteResponse | StaffNoteResponse:
    """Write to the customer, or as the customer. Everyone who can see the case can read it."""
    visibility = CaseVisibility.CUSTOMER
    note = _add_note(session, caller, settings, case_id, body.body, visibility, idempotency_key)
    return note_response(caller, note)


@router.post(
    "/{case_id}/internal-notes",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(*_NOTE_ERRORS),
)
def add_internal_note(
    case_id: UUID,
    body: CaseNoteRequest,
    caller: CurrentCaller,
    session: SessionDep,
    settings: SettingsDep,
    idempotency_key: IdempotencyKey = None,
) -> StaffNoteResponse:
    """Write to colleagues. Only staff may, and only staff can read it."""
    visibility = CaseVisibility.INTERNAL
    note = _add_note(session, caller, settings, case_id, body.body, visibility, idempotency_key)
    return StaffNoteResponse.model_validate(note)


@router.post(
    "/{case_id}/approvals",
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        *_TRANSITION_ERRORS,
        CaseClosedError,
        ApprovalOpenError,
        AlreadyRefundedError,
        CaseWithoutOrderError,
        UnsupportedCurrencyError,
        NotRefundableError,
        AmountOverLimitError,
        MissingContentError,
        InvalidContentError,
    ),
)
def propose_action(
    case_id: UUID,
    body: ApprovalCreateRequest,
    caller: CurrentCaller,
    session: SessionDep,
    rules: ApprovalRulesDep,
) -> ApprovalResponse:
    """Ask a manager to approve a refund of the case's order. The case then waits for them."""
    # `action` has one possible value so far, which the request schema checks.
    view = approvals.propose_refund(
        session,
        caller,
        rules,
        case_id,
        version=body.version,
        reason_code=body.reason_code,
        reason=body.reason,
    )
    return approval_response(view, rules, approvals.context_of(session, [view.request]))
