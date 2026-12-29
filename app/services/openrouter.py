"""Embeddings and chat answers from OpenRouter (D50, D59).

The key goes to one fixed address over HTTPS and is never sent on after a
redirect. OpenRouter may use only providers that do not collect data. Errors
have fixed codes: nothing a provider says is passed on or logged.
"""

import json
import logging
import math
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from http import HTTPStatus
from types import UnionType
from typing import Any

import httpx
from pydantic import SecretStr

from app.core.config import OPENROUTER_URL
from app.services.chat_errors import ChatError, ChatRefusedError, UnusableAnswerError, Usage
from app.services.chat_request import ChatReply, ChatRequest
from app.services.embedding_errors import EmbeddingError
from app.services.spending import SpendingLimitError, SpendingRecord

logger = logging.getLogger(__name__)

QUESTION_SECONDS = 5
PASSAGES_SECONDS = 30
MAX_RESPONSE_BYTES = 50_000_000
MAX_CALLS = 40  # as many as the API has threads for requests

_KINDS: dict[int, tuple[str, bool]] = {
    401: ("invalid_key", False),
    402: ("no_credit", False),
    403: ("forbidden", False),
    # No provider offers the model without collecting data. This is never relaxed.
    404: ("no_provider", False),
    # The same, but it can also mean that those providers are overloaded.
    503: ("no_provider", True),
    408: ("timeout", True),
    504: ("timeout", True),
    524: ("timeout", True),
    429: ("rate_limited", True),
    529: ("overloaded", True),
}


class _OpenRouter:
    """One call to a fixed address. Subclasses say what their errors are called."""

    provider = "openrouter"
    leaves_our_systems = True

    def __init__(
        self,
        key: SecretStr,
        *,
        model: str,
        spending: SpendingRecord | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.model, self._spending = model, spending
        self._threads = ThreadPoolExecutor(MAX_CALLS, thread_name_prefix="openrouter")
        self._client = httpx.Client(
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
            follow_redirects=False,
            trust_env=False,  # no proxy or password file from the environment
            transport=transport,
        )

    def _error(self, kind: str, *, is_temporary: bool = True) -> Exception:
        raise NotImplementedError

    def _post(self, path: str, body: dict[str, Any], seconds: float, highest: Decimal) -> Any:
        """The answer's JSON, if the call may still be paid for. `highest` is the most it costs.

        Without a known cost, `highest` stays in the record.
        """
        if self._spending is None:
            return self._in_time(path, body, seconds)
        try:
            entry = self._spending.reserve(self.model, highest)
        except SpendingLimitError:
            raise self._error("spending_limit", is_temporary=False) from None
        answer = self._in_time(path, body, seconds)
        cost = _usage(answer).cost
        if cost is not None:
            self._spending.settle(entry, cost)
        return answer

    def _in_time(self, path: str, body: dict[str, Any], seconds: float) -> Any:
        """Everything that goes wrong is an error of ours.

        The timeouts of `httpx` are for each step, such as connecting, and add up.
        So the call runs in a thread of its own, and is given up after `seconds`.
        """
        call = self._threads.submit(self._call, path, body, seconds)
        try:
            return call.result(timeout=seconds)
        except TimeoutError:
            call.cancel()  # if it has not started yet, it is never paid for
            raise self._error("timeout") from None

    def _call(self, path: str, body: dict[str, Any], seconds: float) -> Any:
        deadline = time.monotonic() + seconds
        content = bytearray()
        try:
            with self._client.stream(
                "POST", f"{OPENROUTER_URL}{path}", json=body, timeout=seconds
            ) as response:
                # The timeout above is only for each part, so a slow trickle has no end.
                for part in response.iter_bytes():
                    content += part
                    if time.monotonic() > deadline:
                        raise self._error("timeout")
                    if len(content) > MAX_RESPONSE_BYTES:
                        raise self._error("invalid_response")
        # Without the cause: its texts could hold what was sent.
        except httpx.TimeoutException:
            raise self._error("timeout") from None
        except httpx.HTTPError:
            raise self._error("unavailable") from None
        if response.status_code != HTTPStatus.OK:
            raise self._error_for(response.status_code)
        try:
            answer = json.loads(content)
        except ValueError:
            raise self._error("invalid_response") from None
        if isinstance(answer, dict) and "error" in answer:  # possible with a status of 200
            error = answer["error"]
            raise self._error_for(error.get("code") if isinstance(error, dict) else None)
        return answer

    def _error_for(self, status: object) -> Exception:
        if isinstance(status, int):
            if status in _KINDS:
                kind, is_temporary = _KINDS[status]
                return self._error(kind, is_temporary=is_temporary)
            if 300 <= status < 500:  # a redirect, or a request it will never accept
                return self._error("refused", is_temporary=False)
        return self._error("unavailable")


class OpenRouterEmbedder(_OpenRouter):
    def __init__(
        self,
        key: SecretStr,
        *,
        model: str,
        dimensions: int,
        min_score: float,
        price: Decimal = Decimal(0),
        spending: SpendingRecord | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(key, model=model, spending=spending, transport=transport)
        self._price = price
        self.dimensions = dimensions
        self.min_score = min_score

    def _error(self, kind: str, *, is_temporary: bool = True) -> EmbeddingError:
        return EmbeddingError(f"embedding_{kind}", is_temporary=is_temporary)

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        return self._embed(texts, "search_document", PASSAGES_SECONDS)

    def embed_question(self, text: str) -> list[float]:
        return self._embed([text], "search_query", QUESTION_SECONDS)[0]

    def _embed(self, texts: Sequence[str], kind: str, seconds: float) -> list[list[float]]:
        body = {
            "model": self.model,
            "input": list(texts),
            "input_type": kind,
            "dimensions": self.dimensions,
            "encoding_format": "float",
            "provider": {"data_collection": "deny"},
        }
        # A token has at least one byte.
        highest = (
            sum(len(text.encode(errors="replace")) for text in texts) * self._price / 1_000_000
        )
        answer = self._post("/embeddings", body, seconds, highest)
        vectors = self._vectors(answer, len(texts))
        _log_usage(answer, len(texts))
        return vectors

    def _vectors(self, answer: Any, count: int) -> list[list[float]]:
        try:
            rows = {row["index"]: row["embedding"] for row in answer["data"]}
            vectors = [[float(value) for value in rows[n]] for n in range(count)]
            is_complete = len(answer["data"]) == count
        except (KeyError, TypeError, ValueError):
            raise EmbeddingError("embedding_invalid_response") from None
        if any(len(vector) != self.dimensions for vector in vectors):
            # The model does not offer the size that is set.
            raise EmbeddingError("embedding_wrong_size", is_temporary=False)
        lengths = [math.hypot(*vector) for vector in vectors]
        if not is_complete or not all(math.isfinite(n) and n > 0 for n in lengths):
            raise EmbeddingError("embedding_invalid_response")
        # Shortened vectors do not always have length one.
        return [
            [value / length for value in vector]
            for vector, length in zip(vectors, lengths, strict=True)
        ]


def _log_usage(answer: dict[str, Any], count: int) -> None:
    usage = answer.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    # Numbers only: everything else in the answer is the provider's text.
    numbers = {
        name: usage[name]
        for name in ("prompt_tokens", "cost")
        if isinstance(usage.get(name), int | float)
    }
    logger.info("embeddings made", extra={"texts": count} | numbers)


class OpenRouterChat(_OpenRouter):
    """Answers in a fixed schema. It gets no tools, and no text of the answer is logged."""

    def __init__(
        self,
        key: SecretStr,
        *,
        model: str,
        input_price: Decimal,
        output_price: Decimal,
        spending: SpendingRecord | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(key, model=model, spending=spending, transport=transport)
        self._prices = (input_price, output_price)
        self._max_price = {"prompt": float(input_price), "completion": float(output_price)}

    def _error(self, kind: str, *, is_temporary: bool = True) -> ChatError:
        return ChatError(f"chat_{kind}", is_temporary=is_temporary)

    def complete(self, request: ChatRequest, *, max_tokens: int, seconds: float) -> ChatReply:
        body = {
            "model": self.model,
            "messages": request.messages,
            "response_format": request.response_format,
            "max_tokens": max_tokens,
            "reasoning": {"effort": "none"},
            "provider": {
                "data_collection": "deny",
                # Only providers that know the schema, and none that costs more.
                "require_parameters": True,
                "max_price": self._max_price,
            },
        }
        input_price, output_price = self._prices
        highest = (request.size_bytes * input_price + max_tokens * output_price) / 1_000_000
        answer = self._post("/chat/completions", body, seconds, highest)
        usage = _usage(answer)
        try:
            choice = answer["choices"][0]
            message, reason = choice["message"], choice["finish_reason"]
            content, refusal = message.get("content"), message.get("refusal")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ChatError("chat_invalid_response", usage=usage) from None
        if refusal or reason == "content_filter":
            raise ChatRefusedError(usage)
        if reason == "error":
            raise ChatError("chat_unavailable", usage=usage)
        if reason == "length":
            raise UnusableAnswerError("cut_off", usage)
        if not isinstance(content, str):
            raise UnusableAnswerError("empty", usage)
        return ChatReply(content, usage)


def _usage(answer: Any) -> Usage:
    usage = answer.get("usage") if isinstance(answer, dict) else None
    usage = usage if isinstance(usage, dict) else {}

    def number(name: str, kind: type | UnionType) -> Any:
        value = usage.get(name)
        is_number = isinstance(value, kind) and not isinstance(value, bool)
        return value if is_number and math.isfinite(value) and 0 <= value < 1_000_000_000 else None

    cost = number("cost", int | float)
    return Usage(
        input_tokens=number("prompt_tokens", int),
        output_tokens=number("completion_tokens", int),
        cost=None if cost is None or cost > 1000 else Decimal(str(cost)),
    )
