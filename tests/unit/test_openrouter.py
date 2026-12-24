"""The OpenRouter adapter against stand-ins. Nothing here uses a real key or the network."""

import json
import logging
import math
import time

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import EmbeddingProvider
from app.core.logging import JsonFormatter, configure_logging
from app.services import openrouter
from app.services.embeddings import EmbeddingError, build_embedder
from app.services.openrouter import OpenRouterEmbedder
from tests.conftest import make_settings

KEY = "synthetic-openrouter-key-77q"
MODEL = "google/gemini-embedding-001"
SECRET = "Synthetic passage 9W2"


def answer(count=1, size=4, **more):
    rows = [{"index": n, "embedding": [float(n + 1)] * size} for n in range(count)]
    return {"data": rows, "model": MODEL, "usage": {"prompt_tokens": 7, "cost": 0.000001}} | more


@pytest.fixture
def make():
    def make(handler, **options):
        requests = []

        def handle(request):
            requests.append(request)
            result = handler(request) if callable(handler) else handler
            return (
                result if isinstance(result, httpx.Response) else httpx.Response(200, json=result)
            )

        values = {"model": MODEL, "dimensions": 4, "min_score": 0.5} | options
        transport = httpx.MockTransport(handle)
        embedder = OpenRouterEmbedder(SecretStr(KEY), transport=transport, **values)
        embedder.requests = requests
        return embedder

    return make


def failure(embedder, call="embed_question"):
    with pytest.raises(EmbeddingError) as error:
        embedder.embed_question(SECRET) if call == "embed_question" else embedder.embed_passages(
            [SECRET]
        )
    # Neither the error nor what led to it says more than the code.
    assert str(error.value) == error.value.code
    assert error.value.__cause__ is None
    return error.value


# --- What is sent ---------------------------------------------------------------


def test_what_is_asked(make):
    embedder = make(answer(2))
    vectors = embedder.embed_passages(["One", "Two"])
    assert [math.hypot(*vector) for vector in vectors] == [1.0, 1.0]
    (request,) = embedder.requests
    assert (request.method, str(request.url)) == (
        "POST",
        "https://openrouter.ai/api/v1/embeddings",
    )
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content) == {
        "model": MODEL,
        "input": ["One", "Two"],
        "input_type": "search_document",
        "dimensions": 4,
        "encoding_format": "float",
        "provider": {"data_collection": "deny"},
    }


def test_questions_are_marked_as_such(make):
    embedder = make(answer())
    embedder.embed_question("What?")
    body = json.loads(embedder.requests[0].content)
    assert (body["input"], body["input_type"]) == (["What?"], "search_query")
    assert body["provider"] == {"data_collection": "deny"}


def test_answers_out_of_order(make):
    rows = [{"index": 1, "embedding": [0, 1, 0, 0]}, {"index": 0, "embedding": [1, 0, 0, 0]}]
    assert make({"data": rows}).embed_passages(["a", "b"]) == [[1, 0, 0, 0], [0, 1, 0, 0]]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize(
    "target", ["https://evil.example/api", "http://openrouter.ai/api/v1/embeddings", "/elsewhere"]
)
def test_a_redirect_is_never_followed(make, status, target):
    embedder = make(httpx.Response(status, headers={"Location": target}))
    error = failure(embedder)
    assert (error.code, error.is_temporary) == ("embedding_refused", False)
    assert len(embedder.requests) == 1


def test_the_environment_adds_no_proxy_or_login(make, monkeypatch):
    for name in ("HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://evil.example:8080")
    embedder = make(answer())
    assert embedder._client.trust_env is False and not embedder._client._mounts


# --- What goes wrong ------------------------------------------------------------

STATUSES = {
    400: ("embedding_refused", False),
    401: ("embedding_invalid_key", False),
    402: ("embedding_no_credit", False),
    403: ("embedding_forbidden", False),
    404: ("embedding_no_provider", False),
    408: ("embedding_timeout", True),
    413: ("embedding_refused", False),
    422: ("embedding_refused", False),
    429: ("embedding_rate_limited", True),
    500: ("embedding_unavailable", True),
    502: ("embedding_unavailable", True),
    503: ("embedding_no_provider", True),
    504: ("embedding_timeout", True),
    524: ("embedding_timeout", True),
    529: ("embedding_overloaded", True),
}


@pytest.mark.parametrize("inside", [False, True])
@pytest.mark.parametrize(("status", "expected"), STATUSES.items())
def test_every_refusal_has_its_code(make, caplog, status, expected, inside):
    """As the status of the answer, or inside one with the status 200."""
    body = {"error": {"code": status, "message": f"{KEY} said {SECRET}"}}
    embedder = make(httpx.Response(200 if inside else status, json=body))
    error = failure(embedder)
    assert (error.code, error.is_temporary) == expected
    # It is not tried again here, and never without the rule about data.
    assert len(embedder.requests) == 1
    assert KEY not in caplog.text and SECRET not in caplog.text


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        (httpx.ConnectError, "embedding_unavailable"),
        (httpx.ReadError, "embedding_unavailable"),
        (httpx.RemoteProtocolError, "embedding_unavailable"),
        (httpx.ConnectTimeout, "embedding_timeout"),
        (httpx.ReadTimeout, "embedding_timeout"),
        (httpx.LocalProtocolError, "embedding_unavailable"),
    ],
)
def test_no_answer(make, problem, code):
    def fail(_request):
        raise problem(f"{KEY} {SECRET}")

    error = failure(make(fail))
    assert (error.code, error.is_temporary) == (code, True)


def test_an_answer_that_never_ends(make, monkeypatch):
    monkeypatch.setattr(openrouter, "QUESTION_SECONDS", 0.05)

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            while True:
                time.sleep(0.01)
                yield b" "

    assert failure(make(httpx.Response(200, stream=Trickle()))).code == "embedding_timeout"


def test_a_call_ends_in_time_whatever_is_slow(make, monkeypatch):
    """Connecting, sending and waiting each have their own timeout, which add up."""
    monkeypatch.setattr(openrouter, "QUESTION_SECONDS", 0.05)

    def slow(_request):
        time.sleep(0.5)
        return httpx.Response(200, json=answer())

    started = time.monotonic()
    assert failure(make(slow)).code == "embedding_timeout"
    assert time.monotonic() - started < 0.4


def test_an_answer_that_is_too_large(make, monkeypatch):
    monkeypatch.setattr(openrouter, "MAX_RESPONSE_BYTES", 10)
    assert failure(make(answer())).code == "embedding_invalid_response"


@pytest.mark.parametrize("size", [3, 5, 0, 3072])
def test_a_wrong_vector_size(make, size):
    """Never cut or filled up: the set size is not available."""
    error = failure(make(answer(size=size)))
    assert (error.code, error.is_temporary) == ("embedding_wrong_size", False)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b"null",
        b"{}",
        b'{"data": []}',
        b'{"data": [{"index": 0}]}',
        b'{"data": [{"index": 1, "embedding": [1, 1, 1, 1]}]}',
        b'{"data": [{"index": 0, "embedding": "AAAA"}]}',
        b'{"data": [{"index": 0, "embedding": [0, 0, 0, 0]}]}',
        b'{"data": [{"index": 0, "embedding": [NaN, 1, 1, 1]}]}',
        b'{"data": [{"index": 0, "embedding": [1e999, 1, 1, 1]}]}',
        b'{"data": [{"index": 0, "embedding": [1, 1, 1, 1]}, {"index": 0, "embedding": []}]}',
    ],
)
def test_answers_that_make_no_sense(make, body):
    error = failure(make(httpx.Response(200, content=body)))
    assert error.code in {"embedding_invalid_response", "embedding_wrong_size"}


def test_an_error_without_a_code(make):
    for error in ("text", None, {}, {"code": "429"}):
        assert failure(make({"error": error})).code == "embedding_unavailable"


# --- The key and the texts stay out of sight ------------------------------------


def test_logs_hold_numbers_only(make, capsys):
    configure_logging("DEBUG")
    try:
        embedder = make(answer(usage={"prompt_tokens": 7, "cost": 0.5, "note": SECRET}))
        embedder.embed_question(SECRET)
        failure(make(httpx.Response(401, json={"error": {"message": KEY}})))
    finally:
        logging.basicConfig(level="WARNING", force=True)
    out = capsys.readouterr().out
    entry = json.loads(next(line for line in out.splitlines() if "embeddings made" in line))
    assert (entry["texts"], entry["prompt_tokens"], entry["cost"]) == (1, 7, 0.5)
    assert KEY not in out and SECRET not in out and "Bearer" not in out


def test_the_key_is_not_shown(make):
    embedder = make(answer())
    assert KEY not in repr(embedder) + repr(vars(embedder)) + repr(embedder._client.headers)
    settings = make_settings(**COMPLETE)
    assert KEY not in repr(settings) + str(settings.model_dump())
    record = logging.LogRecord("app", 20, "", 0, "x", (), None)
    record.settings = settings
    assert KEY not in JsonFormatter().format(record)


# --- Settings -------------------------------------------------------------------

COMPLETE = {
    "embedding_provider": "openrouter",
    "qdrant_url": "http://qdrant.invalid:6333",
    "qdrant_api_key": "synthetic-key-31x",
    "llm_api_url": "https://openrouter.ai/api/v1",
    "llm_api_key": KEY,
    "llm_model": "openai/gpt-4.1-mini",
}


def test_real_embeddings_are_off_by_default():  # D41
    """Whatever else is set, or missing."""
    off = {name: value for name, value in COMPLETE.items() if name != "embedding_provider"}
    assert build_embedder(make_settings(**off)) is None
    assert build_embedder(make_settings()) is None
    odd = {"llm_api_url": "http://elsewhere.example", "llm_api_key": "replace-me"}
    assert make_settings(**odd).embedding_provider is EmbeddingProvider.OFF


def test_a_complete_setting():
    embedder = build_embedder(make_settings(**COMPLETE))
    assert isinstance(embedder, OpenRouterEmbedder) and embedder.leaves_our_systems
    # Never the chat model.
    assert (embedder.provider, embedder.model, embedder.dimensions) == ("openrouter", MODEL, 768)
    assert build_embedder(make_settings(**COMPLETE, embedding_model="a/b")).model == "a/b"


@pytest.mark.parametrize("missing", ["llm_api_url", "llm_api_key", "qdrant_url", "qdrant_api_key"])
def test_an_incomplete_setting_stops_the_start(missing):
    with pytest.raises(ValueError, match=missing.upper()) as error:
        make_settings(**COMPLETE | {missing: ""})
    assert KEY not in str(error.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://openrouter.ai/api/v1",
        "https://openrouter.ai.evil.example/api/v1",
        "https://evil.example/api/v1",
        "https://openrouter.ai@evil.example/api/v1",
        "https://user:pw@openrouter.ai/api/v1",
        "https://openrouter.ai:8443/api/v1",
        "https://api.openrouter.ai/api/v1",
        "https://openrouter.ai/api/v1?to=evil",
        "https://openrouter.ai/other",
        "openrouter.ai/api/v1",
    ],
)
def test_only_the_address_of_openrouter_is_accepted(url):
    with pytest.raises(ValueError, match="LLM_API_URL must be https://openrouter.ai") as error:
        make_settings(**COMPLETE | {"llm_api_url": url})
    assert "evil" not in str(error.value) and "user:pw" not in str(error.value)
    assert make_settings(**COMPLETE | {"llm_api_url": "https://openrouter.ai/api/v1/"})


@pytest.mark.parametrize("key", ["replace-me", "two words", "line\nbreak", "ünï"])
def test_a_key_that_cannot_be_one(key):
    with pytest.raises(ValueError, match="LLM_API_KEY") as error:
        make_settings(**COMPLETE | {"llm_api_key": key})
    assert key not in str(error.value)


def test_not_in_production_yet():  # D50: real people's questions
    with pytest.raises(ValueError, match="not allowed in production yet"):
        make_settings(**COMPLETE, environment="production")


@pytest.mark.parametrize(
    "wrong",
    [
        {"embedding_model": "no-provider"},
        {"embedding_model": "a/" + "b" * 64},
        {"embedding_dimensions": 0},
        {"embedding_min_score": 1.1},
        {"embedding_provider": "google"},
    ],
)
def test_wrong_values(wrong):
    with pytest.raises(ValueError, match="validation error"):
        make_settings(**COMPLETE | wrong)
