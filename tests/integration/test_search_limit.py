"""The limit on searches per person (D58), through the route, the tool and at the same moment."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import AuditEvent
from app.services import search_limit
from app.services.embeddings import EmbeddingError, FakeEmbedder
from app.services.errors import SearchLimitError
from app.services.knowledge_search import SearchEngine, build_search_engine
from app.services.search_limit import SearchLimits
from tests.conftest import make_settings
from tests.integration import test_knowledge_search as base
from tests.integration import test_knowledge_worker as worker
from tests.integration import test_search_tool as tool

qdrant, index, engine_, publish, ask = (
    base.qdrant,
    base.index,
    base.engine_,
    base.publish,
    base.ask,
)
use, people = tool.use, worker.people
ANSWER, outcome, titles = base.ANSWER, base.outcome, base.titles
STARTED = "knowledge.search_started"


@pytest.fixture
def limited(client, engine_):
    """An engine with these limits, used by the route."""

    def limited(per_minute=3, per_day=100, **changes):
        engine = replace(engine_, limits=SearchLimits(per_minute, per_day), **changes)
        client.app.state.search_engine = engine
        return engine

    return limited


@pytest.fixture
def age(session):
    """Make every search so far older."""

    def age(**by):
        session.execute(
            update(AuditEvent)
            .where(AuditEvent.action == STARTED)
            .values(occurred_at=AuditEvent.occurred_at - timedelta(**by))
        )
        session.commit()

    return age


def started(session):
    return session.scalars(select(AuditEvent).where(AuditEvent.action == STARTED)).all()


def test_the_route_refuses_and_says_how_long_to_wait(session, publish, limited, ask, age):
    publish("Window", ANSWER)
    limited()
    for _ in range(3):
        assert titles(ask()) == ["Window"]
    refused = ask()
    assert outcome(refused) == (429, "search_limit_reached")
    assert set(refused.json()) == {"detail", "code"}
    assert 55 <= int(refused.headers["Retry-After"]) <= 60
    assert len(started(session)) == 3  # a refusal is no search, or nobody could ever go on

    age(seconds=50)
    assert int(ask().headers["Retry-After"]) <= 10
    age(seconds=11)
    assert titles(ask()) == ["Window"]


def test_the_period_moves_with_the_time(publish, limited, ask, age):
    """Nobody gets twice the number around the turn of a minute."""
    publish("Window", ANSWER)
    limited(per_minute=2)
    ask()
    age(seconds=40)
    ask()
    assert int(ask().headers["Retry-After"]) <= 20  # when the first one is a minute old
    age(seconds=21)
    assert ask().status_code == 200
    assert ask().status_code == 429


def test_the_limit_of_a_day(publish, limited, ask, age):
    publish("Window", ANSWER)
    limited(per_minute=10, per_day=2)
    ask()
    ask()
    age(hours=1)
    wait = int(ask().headers["Retry-After"])
    assert 22 * 3600 < wait <= 23 * 3600
    age(hours=23)
    assert ask().status_code == 200


def test_the_route_and_the_tool_share_one_limit(publish, limited, ask, use):
    publish("Window", ANSWER)
    engine = limited(per_minute=2)
    assert ask("agent").status_code == 200
    assert use("agent", engine=engine).error is None
    assert outcome(ask("agent")) == (429, "search_limit_reached")
    error = use("agent", engine=engine).error
    assert (error.code, error.retry) == ("search_limit_reached", "same_request")
    assert 55 <= error.retry_after_seconds <= 60
    # Nobody pays for the searches of others.
    assert ask("manager").status_code == 200 and use("customer_a", engine=engine).error is None


def test_a_search_that_fails_counts(publish, limited, ask):
    """It may have been paid for."""
    publish("Window", ANSWER)

    class Failing(FakeEmbedder):
        def embed_question(self, text):
            asked.append(text)
            raise EmbeddingError

    asked = []
    limited(per_minute=2, embedder=Failing())
    assert [ask().status_code for _ in range(4)] == [503, 503, 429, 429]
    assert len(asked) == 2


def test_what_never_starts_does_not_count(session, limited, ask):
    limited(per_minute=1)
    for _ in range(3):
        assert ask(question="  ").status_code == 422
        assert ask("roleless").status_code == 403
    assert started(session) == []


def test_what_is_recorded(session, world, publish, limited, ask):
    publish("Window", ANSWER)
    limited()
    ask()
    (event,) = started(session)
    assert (event.actor_user_id, event.details) == (world.users["customer_a"].id, {})


def test_searches_at_the_same_moment(engine, people):
    """Each in a connection of its own, as from several API processes."""
    limits, count = SearchLimits(per_minute=5, per_day=100), 12
    barrier = Barrier(count)

    def start(_):
        with Session(engine) as session:
            barrier.wait()
            try:
                search_limit.start(session, people.other.id, limits)
            except SearchLimitError:
                return False
            return True

    with ThreadPoolExecutor(count) as threads:
        assert sum(threads.map(start, range(count))) == 5
    with Session(engine) as session:
        assert len(started(session)) == 5


def test_the_limits_are_settings():
    settings = worker.search_settings(search_limit_per_minute=7, search_limit_per_day=70)
    assert build_search_engine(settings).limits == SearchLimits(7, 70)
    standard = make_settings()
    limits = (standard.search_limit_per_minute, standard.search_limit_per_day)
    assert SearchLimits() == SearchLimits(*limits) == SearchLimits(10, 200)
    assert SearchEngine(None, None).limits == SearchLimits()  # never without one
    for wrong in ({"search_limit_per_minute": 0}, {"search_limit_per_day": 0}):
        with pytest.raises(ValueError, match="validation error"):
            make_settings(**wrong)
