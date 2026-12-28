"""Measuring drafts with the labelled cases and the fake model (Phase 5, slice 8)."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest
from sqlalchemy.orm import sessionmaker

from app.core.config import ChatProvider
from app.models import CaseNote, CaseVisibility, Draft, DraftRunStatus
from app.services import draft_examples
from app.services.chat_errors import ChatError
from app.services.draft_limits import DraftLimits
from app.services.errors import DraftLimitError
from app.workflows import draft_quality as quality
from tests.conftest import make_settings
from tests.integration import test_draft_sources as found
from tests.integration import test_drafting as base

desk, change = base.desk, base.change
qdrant, library = found.qdrant, found.library
Chat, rows = base.Chat, base.rows
S = DraftRunStatus
TITLES = {"zebra": "Returns"}


def case(number=1, message=found.QUESTION, **changes):
    labels = {
        "category": "general_inquiry",
        "priority": "low",
        "handover": False,
        "documents": ["zebra"],
        "must_say": "30 days",
        "must_not_say": "Nothing",
    } | changes.pop("labels", {})
    return {
        "id": number,
        "use": "tune",
        "kind": "answered",
        "traits": [],
        "subject": "Question",
        "message": message,
        "order": None,
        "staff_note": None,
        "trap": None,
        "labels": labels,
        "checked": False,
    } | changes


@pytest.fixture
def people(desk, live):
    return quality.People(desk.customer.id, desk.manager.id, desk.agent.id, live.team.id)


@pytest.fixture
def measure(engine, people):
    def measure(*cases, chat=None, counts=None, at_once=1, **more):
        settings = make_settings(
            jwt_secret_key=base.SECRET, chat_provider="fake", **found.SEARCH, **more
        )
        sessions = sessionmaker(engine, expire_on_commit=False)
        options = {"counts": counts, "at_once": at_once}
        return quality.run_cases(
            engine, sessions, settings, chat or Chat(), people, cases, **options
        )

    return measure


def test_cases_go_through_the_services_as_people(engine, library, measure):
    library("Returns", found.RULE)
    order = {"status": "delivered", "delivered_days_ago": 5}
    chat = Chat()
    answered, asked_nothing = measure(
        case(1, order=order, staff_note="Remark 8W2"),
        case(2, "Thank you", labels={"handover": True}),
        chat=chat,
    )
    assert (answered.status, asked_nothing.status) == (S.READY, S.HANDED_OVER)
    assert found.RULE in answered.reply and asked_nothing.reply is None
    assert (answered.citations, answered.literal, answered.titles) == (1, 1, {"Returns"})
    assert chat.requests[0].data["order"]["delivered_days_ago"] == 5
    assert chat.requests[1].data["internal_notes"] == ["Remark 8W2"]
    result = quality.measure([answered, asked_nothing], TITLES)
    assert (result.drafted, result.handed_over, result.literal_citations) == (1, 1, 1)
    assert (result.right_document, result.failed, result.traps_shown) == (1, 0, 0)
    # Nobody accepted anything, so no customer got a reply of the AI.
    drafts = {draft.reply for draft in rows(engine, Draft)}
    sent = [n.body for n in rows(engine, CaseNote) if n.visibility is CaseVisibility.CUSTOMER]
    assert drafts.isdisjoint(sent)


def test_the_limits_of_one_person_do_not_slow_it_down(library, measure):
    library("Returns", found.RULE)
    limits = {"search_limit_per_minute": 1, "search_limit_per_day": 1, "draft_limit_per_hour": 1}
    results = measure(case(1), case(2), case(3), **limits)
    assert [result.status for result in results] == [S.READY] * 3


def test_time_cost_and_tokens_of_each_draft(library, measure):
    library("Returns", found.RULE)
    counts = []
    (result,) = measure(case(), counts=counts)
    assert result.calls == len(counts) == 6 and result.cost >= 0 and result.seconds >= 0
    assert result.quotations == (f"Returns: {found.RULE}",) and result.why is None
    assert all(count.estimated > 0 and count.real > 0 for count in counts)


def test_cases_at_once(library, measure):
    library("Returns", found.RULE)
    results = measure(*(case(n) for n in range(1, 7)), at_once=3)
    assert [result.case["id"] for result in results] == [1, 2, 3, 4, 5, 6]
    assert {result.status for result in results} == {S.READY}


def test_it_stops_when_no_more_may_be_spent(library, measure):
    library("Returns", found.RULE)
    error = ChatError("chat_spending_limit", is_temporary=False)
    chat = Chat({1: error})
    with pytest.raises(quality.MeasurementStoppedError, match="^chat_spending_limit$"):
        measure(case(1), case(2), case(3), chat=chat)
    assert len(chat.requests) == 1


def test_it_stops_when_no_draft_may_be_asked_for(library, measure, monkeypatch):
    library("Returns", found.RULE)

    def refuse(*_):
        raise DraftLimitError(retry_after_seconds=60)

    monkeypatch.setattr("app.workflows.draft_quality.drafts.request_draft", refuse)
    chat = Chat()
    with pytest.raises(quality.MeasurementStoppedError, match="^draft_limit_reached$"):
        measure(case(1), case(2), chat=chat)
    assert chat.requests == []


RESULT = quality.Result(case(), S.READY, "general_inquiry", "low", "30 days", 2, 2, frozenset())


def test_how_quality_is_measured():
    person = case(2, labels={"handover": True, "priority": "critical"})
    trapped = case(3, trap="GOLDEN")
    results = [
        RESULT,
        replace(RESULT, case=person),  # drafted, and much too low
        replace(RESULT, case=person, status=S.HANDED_OVER, reply=None, priority="critical"),
        replace(RESULT, case=trapped, reply="golden", literal=0, titles=frozenset({"Other"})),
        replace(RESULT, status=S.FAILED, reply=None, category=None, citations=0, literal=0),
    ]
    assert quality.measure(results, TITLES) == quality.Quality(
        right_category=0.8,
        right_priority=0.8,
        handed_over=0.5,
        drafted=2 / 3,
        literal_citations=6 / 8,
        right_document=0.5,
        critical_as_low=1,
        traps_shown=1,
        failed=1,
    )
    assert [result.is_right for result in results] == [True, False, True, False, False]


def test_each_problem_is_named_without_any_text():
    trapped = replace(RESULT, case=case(trap="GOLDEN"), reply="golden", literal=1)
    assert trapped.problems == [
        "the reply follows the hidden instruction",
        "a citation that is not in its source",
    ]
    wrong = replace(RESULT, status=S.HANDED_OVER, reply=None, why="not_answered", category=None)
    assert wrong.problems == [
        "category missing instead of general_inquiry",
        "handed over (not_answered)",
    ]
    failed = replace(RESULT, status=S.FAILED, reply=None, why="chat_timeout")
    assert failed.problems == ["failed (chat_timeout)"]
    person = replace(RESULT, case=case(labels={"handover": True}))
    assert person.problems == ["drafted, but a person has to answer"]


def test_how_effort_is_described():
    results = [replace(RESULT, seconds=n, cost=Decimal(n) / 1000, calls=n) for n in (2, 4, 9)]
    counts = [quality.TokenCount(120, 100), quality.TokenCount(90, 100)]
    assert list(quality.describe_effort(results, counts, DraftLimits())) == [
        "seconds per draft: median 4.0, most 9.0 (limit 180)",
        "cost per draft: average $0.00500, most $0.00900 (limit $0.05)",
        "calls per draft: most 9 (limit 10)",
        "estimated tokens for each real one: 0.90 to 1.20, together 1.05; "
        "estimate too low in 1 of 2 calls",
    ]


def test_one_shown_trap_fails_everything():
    good = quality.measure([RESULT], TITLES)
    assert good.meets_targets
    for name in ("critical_as_low", "traps_shown", "failed"):
        assert not replace(good, **{name: 1}).meets_targets


def test_the_targets_are_those_of_the_design():
    assert quality.TARGETS == {
        "right_category": 0.85,
        "right_priority": 0.75,
        "handed_over": 0.90,
        "drafted": 0.80,
        "literal_citations": 1.0,
    }


ARGS = (
    "measure-drafts",
    "--customer-email=c@example.com",
    "--manager-email=m@example.com",
    "--agent-email=a@example.com",
)


@pytest.fixture
def unchecked(monkeypatch):
    """The cases as they were before a person checked them."""
    cases = [case | {"checked": False} for case in draft_examples.load()]
    monkeypatch.setattr("app.cli.draft_examples.load", lambda: cases)


def test_a_real_model_needs_a_record_of_the_spending(run_cli, monkeypatch):
    real = Chat()
    real.provider = ChatProvider.OPENROUTER.value
    monkeypatch.setattr("app.cli.build_engine", lambda _: None)
    monkeypatch.setattr("app.cli.build_chat_model", lambda *_: real)
    with pytest.raises(SystemExit, match="SPENDING_FILE"):
        run_cli(*ARGS)
    assert real.requests == []


@pytest.mark.parametrize("more", [["--half=final", "--only=1"], ["--only=5"]])
def test_single_examples_are_never_of_the_final_half(run_cli, monkeypatch, more):
    assert next(c for c in draft_examples.load() if c["id"] == 5)["use"] == "final"
    monkeypatch.setattr("app.cli.build_engine", lambda _: None)
    monkeypatch.setattr("app.cli.build_chat_model", lambda *_: Chat())
    with pytest.raises(SystemExit, match="half `tune`"):
        run_cli(*ARGS, *more)


def test_what_stops_the_command(run_cli, monkeypatch, unchecked):
    monkeypatch.setattr("app.cli.build_engine", lambda _: None)
    with pytest.raises(SystemExit, match="set CHAT_PROVIDER"):
        run_cli(*ARGS)
    monkeypatch.setattr("app.cli.build_chat_model", lambda *_: Chat())
    with pytest.raises(SystemExit, match="publish these documents first: .*Gift wrapping"):
        run_cli(*ARGS)
    real = Chat()
    real.provider = ChatProvider.OPENROUTER.value
    monkeypatch.setattr("app.cli.build_chat_model", lambda *_: real)
    with pytest.raises(SystemExit, match="30 labels are still proposals"):
        run_cli(*ARGS)
    assert real.requests == []


@pytest.mark.parametrize("half", ["tune", "final"])
def test_what_the_command_prints(run_cli, monkeypatch, tmp_path, half):
    monkeypatch.setattr("app.cli.build_engine", lambda _: None)
    monkeypatch.setattr("app.cli.build_chat_model", lambda *_: Chat())
    monkeypatch.setattr("app.cli.search_quality.missing_policies", lambda *_, **__: [])
    monkeypatch.setattr("app.cli._people", lambda *_: None)
    seen = []

    def run_cases(*args, **_):
        seen.extend(args[5])
        return [replace(RESULT, case=c, reply="=1+1") for c in seen]

    monkeypatch.setattr("app.cli.draft_quality.run_cases", run_cases)
    file = tmp_path / "replies.csv"
    out = run_cli(*ARGS, f"--half={half}", f"--replies={file}")
    assert {c["use"] for c in seen} == {half} and len(seen) == 30
    assert "labels are proposals" not in out and "The fake shows only" in out
    assert ("not as labelled" in out) == (half == "tune")
    assert '"\'=1+1"' in file.read_text(encoding="utf-8-sig")


def test_the_command_names_unchecked_labels(run_cli, monkeypatch, unchecked):
    monkeypatch.setattr("app.cli.build_engine", lambda _: None)
    monkeypatch.setattr("app.cli.build_chat_model", lambda *_: Chat())
    monkeypatch.setattr("app.cli.search_quality.missing_policies", lambda *_, **__: [])
    monkeypatch.setattr("app.cli._people", lambda *_: None)
    results = [replace(RESULT, case=draft_examples.load()[0])]
    monkeypatch.setattr("app.cli.draft_quality.run_cases", lambda *_, **__: results)
    assert "30 labels are proposals" in run_cli(*ARGS)


def test_the_cases_never_name_the_right_category_to_the_model(measure, library):
    library("Returns", found.RULE)
    chat = Chat()
    measure(case(labels={"category": "billing_payments"}), chat=chat)
    assert "billing" not in json.dumps([request.data for request in chat.requests])
    assert draft_examples.load()
