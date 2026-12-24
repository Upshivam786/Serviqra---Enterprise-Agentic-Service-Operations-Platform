"""The limits on drafts, exactly at their value and just above it (D64)."""

import threading
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import DraftRunStatus, DraftStep, ModelCall
from app.repositories import cases as case_repository
from app.repositories import drafts as draft_repository
from app.services import draft_limits
from app.services.draft_limits import DraftLimits, RunLimitError, check_request, reserve, settle
from app.services.errors import DraftBudgetError, DraftLimitError
from tests.conftest import make_settings
from tests.integration.test_draft_schema import make_run

R = DraftRunStatus
# One call costs exactly a tenth of a dollar: 0.05 for 100 bytes, 0.05 for the answer.
PRICES = {
    "input_tokens": 25,
    "output_tokens": 100,
    "input_price": Decimal(500),
    "output_price": Decimal(500),
}
WIDE = {"cost": Decimal(100), "person_cost": Decimal(100), "total_cost": Decimal(100), "calls": 99}


def limits(**values):
    return DraftLimits(**PRICES | WIDE | values)


@pytest.fixture
def agent(world):
    return world.users["agent"]


@pytest.fixture
def other(world):
    return world.users["teammate"]


@pytest.fixture
def run_of(session, world):
    """A finished run, so that a case can have several."""

    def run_of(user, status=R.READY):
        run = make_run(session, world.cases["a_agent"], user, status)
        return run

    return run_of


@pytest.fixture
def later(monkeypatch):
    """Move the clock that the limits read. What is saved cannot be made older."""
    real, moved = case_repository.clock, []
    monkeypatch.setattr(
        case_repository, "clock", lambda session: real(session) + sum(moved, timedelta())
    )
    return lambda **by: moved.append(timedelta(**by))


def call(session, run, user, limits, **values):
    values = {"step": DraftStep.CLASSIFY, "provider": "fake", "model": "m", "input_bytes": 100}
    return reserve(session, run.id, user.id, limits, **values)


def refused(session, run, user, limits):
    with pytest.raises(RunLimitError) as error:
        call(session, run, user, limits)
    return error.value.code


def test_the_defaults_are_the_approved_ones():
    assert DraftLimits.of(make_settings()) == DraftLimits()
    # Ten calls of the largest size still fit into one draft.
    highest = DraftLimits().highest_cost(8000 * draft_limits.BYTES_PER_TOKEN)
    assert 10 * highest <= DraftLimits().cost


def test_the_highest_cost_is_never_rounded_down():
    tiny = DraftLimits(output_tokens=1, output_price=Decimal("0.00000001"), input_price=Decimal(0))
    assert tiny.highest_cost(1) == Decimal("0.00000001")
    assert limits().highest_cost(100) == Decimal("0.1")


# --- Asking ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "period"), [("per_hour", timedelta(hours=1)), ("per_day", timedelta(days=1))]
)
def test_runs_of_one_person(session, agent, other, run_of, later, name, period):
    allowed = limits(**{"per_hour": 99, "per_day": 99} | {name: 3})
    for _ in range(2):
        run_of(agent)
    check_request(session, agent.id, allowed)  # the third
    run_of(agent)
    with pytest.raises(DraftLimitError) as error:
        check_request(session, agent.id, allowed)
    assert period.total_seconds() - 60 < error.value.retry_after_seconds <= period.total_seconds()
    check_request(session, other.id, allowed)  # everybody has their own

    later(seconds=period.total_seconds() - 30)
    with pytest.raises(DraftLimitError) as error:
        check_request(session, agent.id, allowed)
    assert error.value.retry_after_seconds <= 30
    later(seconds=31)
    check_request(session, agent.id, allowed)


def test_a_failed_run_counts_too(session, agent, run_of):
    run_of(agent, R.FAILED)
    with pytest.raises(DraftLimitError):
        check_request(session, agent.id, limits(per_hour=1))


def test_no_run_starts_if_its_first_call_would_not_fit(session, agent, other, run_of, later):
    run = run_of(agent)
    for _ in range(2):
        call(session, run, agent, limits())
    check_request(session, agent.id, limits(person_cost=Decimal("0.3"), total_cost=Decimal("0.3")))
    with pytest.raises(DraftLimitError) as error:
        check_request(session, agent.id, limits(person_cost=Decimal("0.29999999")))
    assert 86_000 < error.value.retry_after_seconds <= 86_400
    check_request(session, other.id, limits(person_cost=Decimal("0.1")))
    with pytest.raises(DraftBudgetError) as error:
        check_request(session, other.id, limits(total_cost=Decimal("0.29999999")))
    assert 86_000 < error.value.retry_after_seconds <= 86_400
    later(hours=24, seconds=1)
    check_request(session, agent.id, limits(person_cost=Decimal("0.1"), total_cost=Decimal("0.1")))


def test_the_wait_ends_when_enough_is_free_again(session, agent, run_of, later):
    """Not when everything is, and not already after the first small call."""
    run = run_of(agent)
    for _ in range(3):  # in the end 20, 10 and 0 hours old
        later(hours=10)
        call(session, run, agent, limits())
    with pytest.raises(DraftLimitError) as error:
        check_request(session, agent.id, limits(person_cost=Decimal("0.2")))
    assert 13.9 < error.value.retry_after_seconds / 3600 <= 14


# --- Calling --------------------------------------------------------------------


def test_calls_of_one_draft(session, agent, run_of):
    run = run_of(agent)
    for _ in range(3):
        call(session, run, agent, limits(calls=3))
    assert refused(session, run, agent, limits(calls=3)) == "draft_calls_used"
    call(session, run_of(agent), agent, limits(calls=3))


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("cost", "draft_cost_reached"),
        ("person_cost", "draft_limit_reached"),
        ("total_cost", "draft_budget_reached"),
    ],
)
def test_money(session, agent, run_of, name, code):
    run = run_of(agent)
    exact, below = limits(**{name: Decimal("0.2")}), limits(**{name: Decimal("0.19999999")})
    call(session, run, agent, exact)
    assert refused(session, run, agent, below) == code
    call(session, run, agent, exact)  # exactly the limit
    assert refused(session, run, agent, exact) == code
    assert len(session.scalars(select(ModelCall)).all()) == 2  # nothing is saved for a refusal


def test_whose_money_it_is(session, agent, other, run_of, later):
    mine, theirs = run_of(agent), run_of(other)
    call(session, mine, agent, limits())
    call(session, theirs, other, limits(person_cost=Decimal("0.1")))
    assert refused(session, theirs, other, limits(total_cost=Decimal("0.2"))) == (
        "draft_budget_reached"
    )
    later(hours=24, seconds=1)
    call(session, theirs, other, limits(person_cost=Decimal("0.1"), total_cost=Decimal("0.1")))
    # The limit of one draft has no period.
    assert refused(session, mine, agent, limits(cost=Decimal("0.1"))) == "draft_cost_reached"


def test_time():
    allowed = limits(seconds=180, call_seconds=20)
    assert allowed.seconds_for_call(0) == 20
    assert allowed.seconds_for_call(160_000) == 20
    assert allowed.seconds_for_call(179_000) == 1
    assert allowed.seconds_for_call(179_999) == pytest.approx(0.001)
    for worked in (180_000, 180_001):
        with pytest.raises(RunLimitError, match="draft_too_slow"):
            allowed.seconds_for_call(worked)


# --- Afterwards -----------------------------------------------------------------


def test_the_real_cost_frees_the_rest(session, agent, run_of):
    run, allowed = run_of(agent), limits(cost=Decimal("0.15"))
    first = call(session, run, agent, allowed)
    assert refused(session, run, agent, allowed) == "draft_cost_reached"
    settle(
        session,
        first,
        outcome="answered",
        duration_ms=5,
        cost=Decimal("0.0500000001"),  # rounded up, never down
        input_tokens=7,
        output_tokens=8,
    )
    saved = session.get_one(ModelCall, first)
    assert (saved.cost, saved.input_tokens, saved.output_tokens) == (Decimal("0.05000001"), 7, 8)
    assert refused(session, run, agent, allowed) == "draft_cost_reached"
    call(session, run, agent, limits(cost=Decimal("0.15000001")))


def test_an_unknown_cost_stays_the_highest(session, agent, run_of):
    run = run_of(agent)
    lost = call(session, run, agent, limits())
    settle(session, lost, outcome="chat_timeout", duration_ms=20_000)
    assert draft_repository.calls_and_cost(session, run.id) == (1, Decimal("0.1"))


def test_workers_that_reserve_at_once_never_exceed_a_limit(engine, live):
    """Twelve calls of different cases together, with money for five."""
    with Session(engine, expire_on_commit=False) as session:
        runs = [make_run(session, live.case, live.agents[n % 2], R.READY) for n in range(12)]
        session.commit()
    start, results = threading.Barrier(12, timeout=10), []

    def work(n):
        with Session(engine) as session:
            start.wait()
            try:
                call(session, runs[n], live.agents[n % 2], limits(total_cost=Decimal("0.5")))
                results.append("reserved")
            except RunLimitError as exc:
                results.append(exc.code)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert sorted(results) == ["draft_budget_reached"] * 7 + ["reserved"] * 5
    with Session(engine) as session:
        assert len(session.scalars(select(ModelCall)).all()) == 5
