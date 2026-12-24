"""What drafts may use: runs, calls, time and money (design, section 8; D64).

Money is reserved before it is spent. Every call is saved with the most it can
cost before it is made, while a lock keeps every other worker from doing the same.
So the limits hold however many calls run at once. The real cost replaces the
reserved one afterwards. If it never becomes known, the highest one stays.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_UP, Decimal
from typing import Self
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models import DraftStep, ModelCall
from app.repositories import cases as case_repository
from app.repositories import drafts as draft_repository
from app.services.case_assignment import case_change
from app.services.errors import DraftBudgetError, DraftLimitError, LimitReachedError

HOUR, DAY = timedelta(hours=1), timedelta(days=1)
# How much text the estimate in chat_models.py lets through for one token.
BYTES_PER_TOKEN = 4
_CENTS = Decimal("0.00000001")  # as exact as the database column


class RunLimitError(Exception):
    """This run may not go on. The code is saved with it, and holds no text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class DraftLimits:
    input_tokens: int = 8000
    output_tokens: int = 2000
    call_seconds: float = 20
    calls: int = 10
    seconds: float = 180
    cost: Decimal = Decimal("0.05")
    per_hour: int = 10
    per_day: int = 50
    person_cost: Decimal = Decimal("0.25")
    total_cost: Decimal = Decimal(1)
    input_price: Decimal = Decimal("0.10")  # per million tokens, in US dollars
    output_price: Decimal = Decimal("0.50")

    @classmethod
    def of(cls, settings: Settings) -> Self:
        return cls(
            input_tokens=settings.draft_max_input_tokens,
            output_tokens=settings.draft_max_output_tokens,
            call_seconds=settings.draft_call_seconds,
            calls=settings.draft_max_calls,
            seconds=settings.draft_max_seconds,
            cost=settings.draft_max_cost,
            per_hour=settings.draft_limit_per_hour,
            per_day=settings.draft_limit_per_day,
            person_cost=settings.draft_person_cost_per_day,
            total_cost=settings.draft_total_cost_per_day,
            input_price=settings.llm_input_price,
            output_price=settings.llm_output_price,
        )

    def highest_cost(self, input_bytes: int) -> Decimal:
        """No call with this much input can cost more: a token is at least one byte."""
        cost = input_bytes * self.input_price + self.output_tokens * self.output_price
        return (cost / 1_000_000).quantize(_CENTS, rounding=ROUND_UP)

    def seconds_for_call(self, worked_ms: int) -> float:
        """How long the next call may take. The time of the whole draft counts too."""
        left = self.seconds - worked_ms / 1000
        if left <= 0:
            raise RunLimitError("draft_too_slow")
        return min(self.call_seconds, left)


def check_request(session: Session, user_id: UUID, limits: DraftLimits) -> None:
    """Refuse a new run beyond the person's number, or if its first call would not fit.

    For the transaction that saves the run: it holds a lock until then.
    """
    draft_repository.lock_requests(session, user_id)
    now = case_repository.clock(session)
    ends = [
        started + period
        for allowed, period in ((limits.per_hour, HOUR), (limits.per_day, DAY))
        if (started := draft_repository.nth_newest_run(session, user_id, now - period, allowed))
    ]
    if ends:
        raise DraftLimitError(retry_after_seconds=_wait(max(ends), now))
    needed = limits.highest_cost(limits.input_tokens * BYTES_PER_TOKEN)
    for error, allowed, person in _budgets(limits, user_id):
        excess = draft_repository.cost_since(session, now - DAY, person) + needed - allowed
        if excess > 0:
            free = draft_repository.frees_enough_at(session, now - DAY, excess, DAY, person)
            raise error(retry_after_seconds=_wait(free or now + DAY, now))


def _budgets(
    limits: DraftLimits, user_id: UUID
) -> tuple[tuple[type[LimitReachedError], Decimal, UUID | None], ...]:
    return (
        (DraftLimitError, limits.person_cost, user_id),
        (DraftBudgetError, limits.total_cost, None),
    )


def _wait(until: datetime, now: datetime) -> int:
    return max(1, math.ceil((until - now).total_seconds()))


def reserve(
    session: Session,
    run_id: UUID,
    user_id: UUID,
    limits: DraftLimits,
    *,
    step: DraftStep,
    provider: str,
    model: str,
    input_bytes: int,
    check: Callable[[], None] = lambda: None,
) -> UUID:
    """Save a call that is about to be made, or raise RunLimitError. Commits.

    `check` runs in the same transaction, to make certain that the run still
    belongs to this worker.
    """
    highest = limits.highest_cost(input_bytes)
    with case_change(session):
        check()
        draft_repository.lock_costs(session)
        now = case_repository.clock(session)
        calls, cost = draft_repository.calls_and_cost(session, run_id)
        if calls >= limits.calls:
            raise RunLimitError("draft_calls_used")
        if cost + highest > limits.cost:
            raise RunLimitError("draft_cost_reached")
        for error, allowed, person in _budgets(limits, user_id):
            if draft_repository.cost_since(session, now - DAY, person) + highest > allowed:
                raise RunLimitError(error.code)
        call = ModelCall(
            run_id=run_id,
            step=step,
            provider=provider,
            model=model,
            cost=highest,
            started_at=now,
        )
        session.add(call)
        session.flush()
        call_id = call.id
    return call_id


def settle(
    session: Session,
    call_id: UUID,
    *,
    outcome: str,
    duration_ms: int,
    cost: Decimal | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> None:
    """Save how a call ended. Without a known cost, the reserved one stays. Commits."""
    with case_change(session):
        call = session.get_one(ModelCall, call_id)
        call.outcome = outcome
        call.duration_ms = duration_ms
        call.input_tokens, call.output_tokens = input_tokens, output_tokens
        if cost is not None:
            call.cost = cost.quantize(_CENTS, rounding=ROUND_UP)
        call.finished_at = case_repository.clock(session)
