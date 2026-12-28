"""The record of what all paid calls together may cost. Never a real key or network."""

import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from app.services.chat_errors import ChatError
from app.services.chat_models import OpenRouterChat, build_chat_model
from app.services.embeddings import EmbeddingError, OpenRouterEmbedder
from app.services.spending import SpendingLimitError, SpendingRecord
from tests.conftest import make_settings
from tests.unit.test_chat_models import REQUEST, body
from tests.unit.test_openrouter import answer

CENT = Decimal("0.01")


@pytest.fixture
def path(tmp_path):
    return tmp_path / "spending.jsonl"


def test_the_highest_cost_counts_until_the_real_one_is_known(path):
    record = SpendingRecord(path, 3 * CENT)
    assert record.spent() == 0
    first = record.reserve("a/model", 2 * CENT)
    assert record.spent() == 2 * CENT
    with pytest.raises(SpendingLimitError):
        record.reserve("a/model", 2 * CENT)
    record.settle(first, CENT)
    record.reserve("a/model", 2 * CENT)  # exactly the limit is allowed
    assert SpendingRecord(path, CENT).spent() == 3 * CENT  # another process sees it too
    with pytest.raises(SpendingLimitError):
        record.reserve("a/model", Decimal("0.00000001"))


def _reserve(path):
    try:
        SpendingRecord(path, 5 * CENT).reserve("a/model", CENT)
    except SpendingLimitError:
        return False
    return True


def test_many_processes_never_spend_more_together(path):
    with ProcessPoolExecutor(4, multiprocessing.get_context("spawn")) as processes:
        assert sum(processes.map(_reserve, [path] * 20)) == 5
    assert SpendingRecord(path, CENT).spent() == 5 * CENT


@pytest.mark.parametrize(
    "line",
    [
        "{",
        "[]",
        "{}",
        '{"id": "a"}',
        '{"id": "a", "highest": "x"}',
        '{"id": "a", "highest": "-1"}',
        '{"id": "a", "highest": "NaN"}',
        '{"id": "unknown", "cost": "0"}',
    ],
)
def test_a_damaged_record_allows_nothing(path, line):
    path.write_text(line + "\n")
    record = SpendingRecord(path, Decimal(100))
    with pytest.raises(SpendingLimitError):
        record.reserve("a/model", CENT)
    with pytest.raises(SpendingLimitError):
        record.spent()
    assert path.read_text() == line + "\n"


@pytest.fixture
def make(path):
    def make(kind, response, limit="1"):
        requests = []

        def handle(request):
            requests.append(request)
            return (
                response
                if isinstance(response, httpx.Response)
                else httpx.Response(200, **response)
            )

        more = {
            "spending": SpendingRecord(path, Decimal(limit)),
            "transport": httpx.MockTransport(handle),
        }
        key = SecretStr("synthetic-key")
        if kind == "chat":
            made = OpenRouterChat(
                key, model="a/chat", input_price=Decimal(1), output_price=Decimal(5), **more
            )
        else:
            made = OpenRouterEmbedder(
                key, model="an/embedder", dimensions=4, min_score=0, price=Decimal(1), **more
            )
        made.requests = requests
        return made

    return make


def test_every_call_is_written_down_without_any_text(make, path):
    make("chat", {"json": body()}).complete(REQUEST, max_tokens=300, seconds=2)
    make("embedder", {"json": answer()}).embed_question("Synthetic question")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row.get("model") for row in rows] == ["a/chat", None, "an/embedder", None]
    assert Decimal(rows[0]["highest"]) == Decimal(REQUEST.size_bytes + 300 * 5) / 1_000_000
    assert Decimal(rows[2]["highest"]) == Decimal(18) / 1_000_000
    assert [Decimal(rows[n]["cost"]) for n in (1, 3)] == [Decimal("0.0000321"), Decimal("0.000001")]
    assert set().union(*rows) == {"id", "at", "model", "highest", "cost"}


def test_nothing_is_sent_beyond_the_limit(make):
    chat = make("chat", {"json": body()}, limit="0.00001")
    with pytest.raises(ChatError) as error:
        chat.complete(REQUEST, max_tokens=300, seconds=2)
    assert (error.value.code, error.value.is_temporary) == ("chat_spending_limit", False)
    embedder = make("embedder", {"json": answer()}, limit="0.00001")
    with pytest.raises(EmbeddingError) as error:
        embedder.embed_question("Synthetic question")
    assert (error.value.code, error.value.is_temporary) == ("embedding_spending_limit", False)
    assert chat.requests == embedder.requests == []


@pytest.mark.parametrize(
    "response",
    [httpx.Response(500), {"json": body(usage={"cost": None})}, {"content": b"not JSON"}],
)
def test_an_unknown_cost_stays_the_highest_one(make, path, response):
    chat = make("chat", response)
    try:
        chat.complete(REQUEST, max_tokens=300, seconds=2)
    except ChatError as exc:
        assert exc.code != "chat_spending_limit"
    highest = Decimal(REQUEST.size_bytes + 300 * 5) / 1_000_000
    assert SpendingRecord(path, CENT).spent() == highest


def test_the_settings_switch_it_on(path):
    openrouter = {
        "embedding_provider": "openrouter",
        "chat_provider": "openrouter",
        "llm_api_url": "https://openrouter.ai/api/v1",
        "llm_api_key": "synthetic-key",
        "qdrant_url": "http://127.0.0.1:1",
        "qdrant_api_key": "synthetic",
    }
    assert SpendingRecord.of(make_settings(**openrouter)) is None
    settings = make_settings(**openrouter, spending_file=str(path), spending_limit="0.00001")
    with pytest.raises(ChatError, match="chat_spending_limit"):  # before any connection
        build_chat_model(settings, {}).complete(REQUEST, max_tokens=300, seconds=2)
