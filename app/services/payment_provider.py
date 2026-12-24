"""The payment provider, behind a small interface. The only one is SIMULATED.

No real money ever moves and nothing outside our own database is contacted.

An implementation has three ways to answer:

- return a reference: the refund was made, now or earlier with the same key;
- raise ProviderRefusedError: the refund was certainly not made and will not be;
- raise anything else, a timeout for example: the outcome is UNKNOWN. The
  refund may have been made, so nobody may treat this as a failure.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import SimulatedRefund


class ProviderRefusedError(Exception):
    """The provider definitely did not and will not make this refund."""


class PaymentProvider(Protocol):
    def refund(self, key: UUID, amount: Decimal, currency: str) -> str:
        """Refund once per key, however often it is called, and return the reference."""
        ...


class SimulatedPaymentProvider:
    """Pretends to pay by writing a row to `simulated_refunds`.

    It stands in for another company's system, so it uses connections of its
    own and commits by itself, independently of the caller's transaction.
    """

    def __init__(self, session_factory: Callable[[], AbstractContextManager[Session]]) -> None:
        self._session_factory = session_factory

    def refund(self, key: UUID, amount: Decimal, currency: str) -> str:
        with self._session_factory() as session:
            session.execute(
                insert(SimulatedRefund)
                .values(idempotency_key=key, amount=amount, currency=currency)
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
            )
            session.commit()
            made = session.scalars(
                select(SimulatedRefund).where(SimulatedRefund.idempotency_key == key)
            ).one()
            if (made.amount, made.currency) != (amount, currency):
                raise ProviderRefusedError("the key was used for another refund")
            return f"simulated-{made.id}"
