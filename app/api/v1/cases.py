"""Case routes. Permissions are decided by the services through case_policy."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, status

from app.api.v1.pagination import PageOffset
from app.schemas.case import (
    CaseAssignmentRequest,
    CaseClosureRequest,
    CaseCreateRequest,
    CaseReasonRequest,
    CaseStatusRequest,
    CustomerCaseDetailResponse,
    CustomerCaseListResponse,
    CustomerCaseResponse,
    StaffCaseDetailResponse,
    StaffCaseListResponse,
    StaffCaseResponse,
    case_detail_response,
    case_list_response,
)
from app.schemas.error import error_responses
from app.security.dependencies import CurrentCaller, SessionDep
from app.services import case_assignment, case_lifecycle
from app.services import cases as case_service
from app.services.errors import (
    AlreadyAssignedError,
    AssigneeNotEligibleError,
    AssigneeRequiredError,
    CaseClosedError,
    CaseNotFoundError,
    CasePermissionError,
    ConcurrentUpdateError,
    InactiveTeamError,
    InvalidCaseTextError,
    InvalidContentError,
    InvalidTransitionError,
    MissingContentError,
    NotClaimableError,
    OrderNotAvailableError,
    RoleConflictError,
    StaleCaseError,
    TeamNotFoundError,
    UnexpectedContentError,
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


@router.get("", responses=error_responses(RoleConflictError))
def list_cases(
    caller: CurrentCaller,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: PageOffset = 0,
) -> CustomerCaseListResponse | StaffCaseListResponse:
    page = case_service.list_cases(session, caller, limit, offset)
    return case_list_response(caller, page.cases, page.total)


@router.get("/{case_id}", responses=error_responses(RoleConflictError, CaseNotFoundError))
def get_case(
    case_id: UUID, caller: CurrentCaller, session: SessionDep
) -> CustomerCaseDetailResponse | StaffCaseDetailResponse:
    detail = case_service.get_case(session, caller, case_id)
    return case_detail_response(caller, detail.case, detail.events, detail.content)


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
