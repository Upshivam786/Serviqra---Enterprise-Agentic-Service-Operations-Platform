"""The payment provider, behind a small interface. The only one is SIMULATED.

No real money ever moves and nothing outside our own database is contacted.

An implementation has three ways to answer:

- return a reference: the refund was made, now or earlier with the same key;
- raise ProviderRefusedError: the refund was certainly not made and will not be;
- raise anything else, a timeout for example: the outcome is UNKNOWN. The
  refund may have been made, so nobody may treat this as a failure.

It must give up well before a claim can end (REFUND_CLAIM_SECONDS, at least 30).
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import SimulatedRefund


class ProviderRefusedError(Exception):
    """The provider definitely did not and will not make this refund."""


class PaymentProvider(Protocol):
    def refund(self, key: UUID, amount: Decimal, currency: str) -> str:
        """Refund once per key, however often it is called, and return the reference."""
        ...

    def find(self, key: UUID) -> str | None:
        """The reference of the refund made with this key, if any. Never pays.

        Raises ProviderRefusedError if the refund with this key was refused.
        """
        ...


TIMEOUT_MS = 10_000


class SimulatedPaymentProvider:
    """Pretends to pay by writing a row to `simulated_refunds`.

    It stands in for another company's system, so it uses connections of its
    own and commits by itself, independently of the caller's transaction.
    """

    def __init__(self, session_factory: Callable[[], AbstractContextManager[Session]]) -> None:
        self._session_factory = session_factory

    def refund(self, key: UUID, amount: Decimal, currency: str) -> str:
        with self._session_factory() as session:
            _limit_time(session)
            session.execute(
                insert(SimulatedRefund)
                .values(idempotency_key=key, amount=amount, currency=currency)
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
            )
            made = _made_with(session, key)
            if made is None or (made.amount, made.currency) != (amount, currency):
                raise ProviderRefusedError("the key was used for another refund")
            session.commit()
            return _reference(made)

    def find(self, key: UUID) -> str | None:
        with self._session_factory() as session:
            _limit_time(session)
            made = _made_with(session, key)
            return _reference(made) if made else None


def _limit_time(session: Session) -> None:
    session.execute(select(func.set_config("statement_timeout", str(TIMEOUT_MS), True)))


def _made_with(session: Session, key: UUID) -> SimulatedRefund | None:
    return session.scalar(select(SimulatedRefund).where(SimulatedRefund.idempotency_key == key))


def _reference(made: SimulatedRefund) -> str:
    return f"simulated-{made.id}"
