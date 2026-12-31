"""What the AI remembers of earlier cases of a customer (Phase 6 design, section 9).

Code writes one entry when a case is closed, never a model. Reading one gives nobody
anything new: it takes a person who may open that case today, and who works on another
case of the same customer. It decides nothing.
"""

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from uuid import UUID

from sqlalchemy.orm import Session

from app.models import (
    Case,
    CaseCategory,
    CaseEventContent,
    CaseMemory,
    CaseStatus,
    Customer,
    RefundOutcome,
)
from app.repositories import case_memory as memory_repository
from app.repositories import cases as case_repository
from app.services import audit, case_policy
from app.services.case_policy import CallerContext, CaseFacts
from app.services.errors import CaseNotFoundError

MAX_ENTRIES = 5


@dataclass(frozen=True)
class Remembered:
    category: CaseCategory
    refund: RefundOutcome | None
    closed_days_ago: int
    # As staff wrote it. Personal data must be taken out before a model gets it (D112).
    solution: str = field(repr=False)


def write(session: Session, case: Case) -> None:
    """For the transaction that closes the case.

    Only for synthetic customers, like the AI itself (D62): nobody could read any other
    entry, so none is made.
    """
    customer = session.get_one(Customer, case.customer_id)
    if not customer.is_sample:
        return
    solution = session.get_one(CaseEventContent, case.resolution_content_id).body
    session.add(
        CaseMemory(
            case_id=case.id,
            customer_id=case.customer_id,
            category=case.category,
            refund=memory_repository.refund_outcome(session, case.id),
            solution=solution,
            closed_at=case.closed_at,
        )
    )
    session.flush()


def forget(session: Session, case_id: UUID) -> None:
    """For the transaction that reopens the case: what was written is no longer true."""
    memory_repository.forget(session, case_id)


def recall(
    session: Session, caller: CallerContext, case_id: UUID, period: timedelta
) -> Sequence[Remembered]:
    """The newest entries of the customer of this case, for staff who may open those cases."""
    case = case_repository.get_any(session, case_id)
    if (
        case is None
        or not caller.staff_roles
        or not case_policy.can_view(caller, CaseFacts.of(case))
    ):
        raise CaseNotFoundError
    now = case_repository.clock(session)
    since = now - period
    found = memory_repository.newest(
        session, case, since, MAX_ENTRIES, **asdict(case_policy.case_scope(caller))
    )
    # Once more in code, so that one mistake in a query cannot show anything.
    entries = [
        entry
        for entry, earlier in found
        if entry.customer_id == earlier.customer_id == case.customer_id
        and entry.case_id == earlier.id != case.id
        and earlier.status is CaseStatus.CLOSED
        and entry.closed_at > since
        and case_policy.can_view(caller, CaseFacts.of(earlier))
    ]
    if case_policy.read_requires_audit(caller):
        # Committed before returning: if this fails, nothing is released.
        audit.record(
            session,
            action="case.memory_viewed",
            entity_type="case",
            entity_id=case_id,
            actor_user_id=caller.user_id,
            details={"case_ids": [str(entry.case_id) for entry in entries]},
        )
        session.commit()
    return [
        Remembered(e.category, e.refund, max(0, (now - e.closed_at).days), e.solution)
        for e in entries
    ]
