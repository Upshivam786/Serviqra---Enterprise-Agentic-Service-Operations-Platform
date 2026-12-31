"""Case requests and responses, with separate shapes for customers and staff.

Customers never receive priority, team or assignee (D5). Their history also
leaves out `details`, which can hold those values, and the acting user, who is
often the assignee, and the internal reasons for escalating and reopening. They
do receive the version (D17), which they need to confirm closure. The two
families share no base class, so a field added for staff cannot reach customers
by inheritance.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models import (
    Case,
    CaseCategory,
    CaseContentKind,
    CaseEvent,
    CaseEventContent,
    CaseEventType,
    CaseNote,
    CasePriority,
    CaseStatus,
    CaseVisibility,
)
from app.models.case import MAX_REASON_LENGTH, MAX_SUBJECT_LENGTH, MAX_TEXT_LENGTH
from app.services import case_policy
from app.services.case_people import CasePerson
from app.services.case_policy import CallerContext


class CaseCreateRequest(BaseModel):
    # Unknown fields are refused, including owner, status, priority, team and assignee.
    model_config = ConfigDict(extra="forbid")

    # The service also refuses blank text.
    subject: str = Field(min_length=1, max_length=MAX_SUBJECT_LENGTH)
    description: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    category: CaseCategory = CaseCategory.GENERAL_INQUIRY
    order_id: UUID | None = None


class CaseAssignmentRequest(BaseModel):
    """The complete assignment. Both IDs are required, so none is cleared by omission."""

    model_config = ConfigDict(extra="forbid")

    team_id: UUID | None = Field(description="null returns the case to triage")
    assigned_to_user_id: UUID | None = Field(description="null leaves the case unassigned")
    version: int = Field(ge=1, description="The case version this change is based on")


CaseVersion = Annotated[int, Field(ge=1, description="The case version this change is based on")]


class CaseStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: CaseStatus
    version: CaseVersion
    resolution_summary: str | None = Field(
        default=None,
        max_length=MAX_TEXT_LENGTH,
        description="Required to resolve a case, refused otherwise. The customer can read it.",
    )


class CaseReasonRequest(BaseModel):
    """Escalating or reopening a case."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(max_length=MAX_REASON_LENGTH, description="Only staff can read it.")
    version: CaseVersion


class CaseClosureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: CaseVersion


class CaseEditRequest(BaseModel):
    """Send only what should change."""

    model_config = ConfigDict(extra="forbid")

    version: CaseVersion
    # Not nullable: the default only stands for "not sent".
    category: CaseCategory = Field(default=None)
    priority: CasePriority = Field(default=None)

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if self.category is None and self.priority is None:
            raise ValueError("send a category, a priority or both")
        return self


class CaseNoteRequest(BaseModel):
    """Plain text, stored and returned exactly as sent. Clients must escape it for display."""

    model_config = ConfigDict(extra="forbid")

    body: str = Field(max_length=MAX_TEXT_LENGTH)


class CasePersonResponse(BaseModel):
    """Somebody on the case, for staff only (D5)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(description="The user ID, as in the case, its history and its notes")
    kind: Literal["customer", "staff"]
    name: str | None = Field(description="null for the customer, if you may not know who it is")


class CustomerNoteResponse(BaseModel):
    id: UUID
    created_at: datetime
    author: Literal["customer", "support"]  # never which member of staff (D5)
    body: str


class CustomerNoteListResponse(BaseModel):
    items: list[CustomerNoteResponse]
    total: int


class StaffNoteResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    created_at: datetime
    visibility: CaseVisibility
    author_user_id: UUID
    body: str


class StaffNoteListResponse(BaseModel):
    items: list[StaffNoteResponse]
    total: int
    people: list[CasePersonResponse]


class CustomerCaseEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    occurred_at: datetime
    event_type: CaseEventType
    from_status: CaseStatus | None
    to_status: CaseStatus | None
    resolution_summary: str | None = None


class CustomerCaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    case_number: str
    order_id: UUID | None
    subject: str
    description: str
    category: CaseCategory
    status: CaseStatus
    version: int
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    closed_at: datetime | None


class CustomerCaseDetailResponse(BaseModel):
    case: CustomerCaseResponse
    events: list[CustomerCaseEventResponse]


class CustomerCaseListResponse(BaseModel):
    items: list[CustomerCaseResponse]
    total: int


class StaffCaseEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    occurred_at: datetime
    event_type: CaseEventType
    from_status: CaseStatus | None
    to_status: CaseStatus | None
    visibility: CaseVisibility
    actor_user_id: UUID | None
    details: dict[str, Any]
    reason: str | None = None
    resolution_summary: str | None = None


class StaffCaseResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    case_number: str
    customer_id: UUID
    order_id: UUID | None
    created_by_user_id: UUID
    team_id: UUID | None
    assigned_to_user_id: UUID | None
    subject: str
    description: str
    category: CaseCategory
    priority: CasePriority
    status: CaseStatus
    version: int
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    closed_at: datetime | None


class StaffCaseDetailResponse(BaseModel):
    case: StaffCaseResponse
    events: list[StaffCaseEventResponse]


class StaffCasePageResponse(StaffCaseDetailResponse):
    """With names. Only for the route: the tool that AI agents use gets none."""

    people: list[CasePersonResponse]
    status_changes: list[CaseStatus] = Field(
        description="What you may change the status to now, with POST /status"
    )


class StaffCaseListResponse(BaseModel):
    items: list[StaffCaseResponse]
    total: int


def case_list_response(
    caller: CallerContext, cases: Sequence[Case], total: int
) -> CustomerCaseListResponse | StaffCaseListResponse:
    if case_policy.sees_internal_fields(caller):
        return StaffCaseListResponse(
            items=[StaffCaseResponse.model_validate(case) for case in cases], total=total
        )
    return CustomerCaseListResponse(
        items=[CustomerCaseResponse.model_validate(case) for case in cases], total=total
    )


def case_detail_response(
    caller: CallerContext,
    case: Case,
    events: Sequence[CaseEvent],
    content: Mapping[UUID, CaseEventContent],
) -> CustomerCaseDetailResponse | StaffCaseDetailResponse:
    def summary(event: CaseEvent) -> str | None:
        text = content.get(event.id)
        return text.body if text and text.kind is CaseContentKind.RESOLUTION_SUMMARY else None

    def reason(event: CaseEvent) -> str | None:
        text = content.get(event.id)
        return text.body if text and text.kind is not CaseContentKind.RESOLUTION_SUMMARY else None

    if case_policy.sees_internal_fields(caller):
        return StaffCaseDetailResponse(
            case=StaffCaseResponse.model_validate(case),
            events=[
                StaffCaseEventResponse.model_validate(event).model_copy(
                    update={"reason": reason(event), "resolution_summary": summary(event)}
                )
                for event in events
            ],
        )
    return CustomerCaseDetailResponse(
        case=CustomerCaseResponse.model_validate(case),
        events=[
            CustomerCaseEventResponse.model_validate(event).model_copy(
                update={"resolution_summary": summary(event)}
            )
            for event in events
        ],
    )


def case_page_response(
    detail: StaffCaseDetailResponse,
    people: Sequence[CasePerson],
    status_changes: Sequence[CaseStatus],
) -> StaffCasePageResponse:
    return StaffCasePageResponse(
        case=detail.case,
        events=detail.events,
        people=_people(people),
        status_changes=list(status_changes),
    )


def _people(people: Sequence[CasePerson]) -> list[CasePersonResponse]:
    return [CasePersonResponse.model_validate(person) for person in people]


def note_response(
    caller: CallerContext, note: CaseNote
) -> CustomerNoteResponse | StaffNoteResponse:
    if case_policy.sees_internal_fields(caller):
        return StaffNoteResponse.model_validate(note)
    return CustomerNoteResponse(
        id=note.id,
        created_at=note.created_at,
        author="customer" if note.author_user_id == caller.user_id else "support",
        body=note.body,
    )


def customer_note_list_response(
    caller: CallerContext, notes: Sequence[CaseNote], total: int
) -> CustomerNoteListResponse:
    return CustomerNoteListResponse(
        items=[note_response(caller, note) for note in notes], total=total
    )


def staff_note_list_response(
    notes: Sequence[CaseNote], total: int, people: Sequence[CasePerson]
) -> StaffNoteListResponse:
    items = [StaffNoteResponse.model_validate(note) for note in notes]
    return StaffNoteListResponse(items=items, total=total, people=_people(people))
