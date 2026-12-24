"""Reading a customer's profile through a case (D37)."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.orm import Session

from app.repositories import cases as case_repository
from app.repositories import customers as customer_repository
from app.services import audit, case_policy
from app.services.case_policy import CallerContext, CaseFacts
from app.services.errors import CaseNotFoundError


@dataclass(frozen=True)
class CustomerProfile:
    """All that is released. The email address stays in the database."""

    id: UUID
    name: str


def get_customer_profile(session: Session, caller: CallerContext, case_id: UUID) -> CustomerProfile:
    """The customer of a case the caller may see."""
    case = case_repository.get_any(session, case_id)
    denial = (
        case_policy.deny_customer_profile(caller, CaseFacts.of(case))
        if case
        else CaseNotFoundError()
    )
    if case_policy.customer_read_requires_audit(caller):
        # Committed before returning: if this fails, no customer data is released.
        audit.record(
            session,
            action="customer.viewed",
            entity_type="customer",
            entity_id=case.customer_id if case and not denial else None,
            actor_user_id=caller.user_id,
            details={"case_id": str(case_id), "found": denial is None},
        )
        session.commit()
    if denial:
        raise denial
    customer = customer_repository.get_by_id(session, case.customer_id)
    return CustomerProfile(id=customer.id, name=customer.name)
