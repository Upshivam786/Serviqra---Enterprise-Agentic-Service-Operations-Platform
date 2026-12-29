"""The names of the people on a case, for the staff who may see it (D85, M2).

Only people whose IDs the answer already holds: nobody else can be looked up here.
The customer's name follows D37. Whoever may not have it learns only that this
person is the customer. Customers never get names (D5): their answers do not call this.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import Case, CaseEventType, CaseNote, RoleName
from app.repositories import users as user_repository
from app.services import case_policy
from app.services.case_policy import CallerContext, CaseFacts
from app.services.cases import CaseDetail
from app.services.customers import get_customer_profile

# The only events whose `from` and `to` are people. For a team they are teams.
_ABOUT_PEOPLE = frozenset({CaseEventType.ASSIGNED, CaseEventType.CLAIMED, CaseEventType.UNASSIGNED})


@dataclass(frozen=True)
class CasePerson:
    id: UUID  # of the user
    kind: Literal["customer", "staff"]
    name: str | None  # None: the caller may not know who the customer is (D37)


def people_of_case(session: Session, caller: CallerContext, detail: CaseDetail) -> list[CasePerson]:
    """Who opened it, who has it, and everyone in the history that was released."""
    case = detail.case
    ids = {case.created_by_user_id, case.assigned_to_user_id}
    for event in detail.events:
        ids.add(event.actor_user_id)
        if event.event_type in _ABOUT_PEOPLE:
            ids |= {UUID(value) for key in ("from", "to") if (value := event.details.get(key))}
    return _people(session, caller, case, ids - {None})


def people_of_notes(
    session: Session, caller: CallerContext, case: Case, notes: Sequence[CaseNote]
) -> list[CasePerson]:
    """Who wrote these notes."""
    return _people(session, caller, case, {note.author_user_id for note in notes})


def _people(
    session: Session, caller: CallerContext, case: Case, ids: Collection[UUID]
) -> list[CasePerson]:
    if not caller.staff_roles:
        raise RuntimeError("customers never get the names of staff")
    users = user_repository.list_by_ids(session, ids)
    # Whoever opened the case is its customer (D1).
    customers = {
        user.id
        for user in users
        if user.id == case.created_by_user_id or RoleName.CUSTOMER in user.role_names
    }
    name = None
    if customers and case_policy.deny_customer_profile(caller, CaseFacts.of(case)) is None:
        # Records the read where D37 asks for it, before anything is released.
        name = get_customer_profile(session, caller, case.id).name
    return [
        CasePerson(id=user.id, kind="customer", name=name)
        if user.id in customers
        else CasePerson(id=user.id, kind="staff", name=user.full_name)
        for user in users
    ]
