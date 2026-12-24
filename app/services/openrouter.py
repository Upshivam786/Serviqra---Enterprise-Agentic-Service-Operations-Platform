"""Embeddings from OpenRouter (D50).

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
from http import HTTPStatus
from typing import Any

import httpx
from pydantic import SecretStr

from app.core.config import OPENROUTER_URL
from app.services.embedding_errors import EmbeddingError

logger = logging.getLogger(__name__)

QUESTION_SECONDS = 5
PASSAGES_SECONDS = 30
MAX_RESPONSE_BYTES = 50_000_000
MAX_CALLS = 40  # as many as the API has threads for requests

_CODES: dict[int, tuple[str, bool]] = {
    401: ("embedding_invalid_key", False),
    402: ("embedding_no_credit", False),
    403: ("embedding_forbidden", False),
    # No provider offers the model without collecting data. This is never relaxed.
    404: ("embedding_no_provider", False),
    # The same, but it can also mean that those providers are overloaded.
    503: ("embedding_no_provider", True),
    408: ("embedding_timeout", True),
    504: ("embedding_timeout", True),
    524: ("embedding_timeout", True),
    429: ("embedding_rate_limited", True),
    529: ("embedding_overloaded", True),
}


class OpenRouterEmbedder:
    provider = "openrouter"
    leaves_our_systems = True

    def __init__(
        self,
        key: SecretStr,
        *,
        model: str,
        dimensions: int,
        min_score: float,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.model = model
        self.dimensions = dimensions
        self.min_score = min_score
        self._threads = ThreadPoolExecutor(MAX_CALLS, thread_name_prefix="openrouter")
        self._client = httpx.Client(
            headers={"Authorization": f"Bearer {key.get_secret_value()}"},
            follow_redirects=False,
            trust_env=False,  # no proxy or password file from the environment
            transport=transport,
        )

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
        answer = self._post(body, seconds)
        vectors = self._vectors(answer, len(texts))
        _log_usage(answer, len(texts))
        return vectors

    def _post(self, body: dict[str, Any], seconds: float) -> Any:
        """The answer's JSON. Everything that goes wrong is an EmbeddingError.

        The timeouts of `httpx` are for each step, such as connecting, and add up.
        So the call runs in a thread of its own, and is given up after `seconds`.
        """
        call = self._threads.submit(self._call, body, seconds)
        try:
            return call.result(timeout=seconds)
        except TimeoutError:
            call.cancel()  # if it has not started yet, it is never paid for
            raise EmbeddingError("embedding_timeout") from None

    def _call(self, body: dict[str, Any], seconds: float) -> Any:
        deadline = time.monotonic() + seconds
        content = bytearray()
        try:
            with self._client.stream(
                "POST", f"{OPENROUTER_URL}/embeddings", json=body, timeout=seconds
            ) as response:
                # The timeout above is only for each part, so a slow trickle has no end.
                for part in response.iter_bytes():
                    content += part
                    if time.monotonic() > deadline:
                        raise EmbeddingError("embedding_timeout")
                    if len(content) > MAX_RESPONSE_BYTES:
                        raise EmbeddingError("embedding_invalid_response")
        # Without the cause: its texts could hold what was sent.
        except httpx.TimeoutException:
            raise EmbeddingError("embedding_timeout") from None
        except httpx.HTTPError:
            raise EmbeddingError("embedding_unavailable") from None
        if response.status_code != HTTPStatus.OK:
            raise _error_for(response.status_code)
        try:
            answer = json.loads(content)
        except ValueError:
            raise EmbeddingError("embedding_invalid_response") from None
        if isinstance(answer, dict) and "error" in answer:  # possible with a status of 200
            error = answer["error"]
            raise _error_for(error.get("code") if isinstance(error, dict) else None)
        return answer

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


def _error_for(status: object) -> EmbeddingError:
    if isinstance(status, int):
        if status in _CODES:
            code, is_temporary = _CODES[status]
            return EmbeddingError(code, is_temporary=is_temporary)
        if 300 <= status < 500:  # a redirect, or a request it will never accept
            return EmbeddingError("embedding_refused", is_temporary=False)
    return EmbeddingError("embedding_unavailable")
