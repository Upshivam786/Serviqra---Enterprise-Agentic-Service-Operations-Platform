"""Turning text into vectors, so that similar texts can be found (design, section 13).

The fake makes no network calls. OpenRouter is used only when the settings say so
(D50), and gets only what `may_embed` allows (D41).
"""

import math
import re
from collections.abc import Sequence
from hashlib import blake2b
from typing import Protocol

from app.core.config import EmbeddingProvider, Settings
from app.models import SearchIndex
from app.services.embedding_errors import EmbeddingError
from app.services.openrouter import OpenRouterEmbedder
from app.services.spending import SpendingRecord
from app.services.text_splitter import SPLITTER_VERSION

__all__ = ["Embedder", "EmbeddingError", "FakeEmbedder", "OpenRouterEmbedder"]


class Embedder(Protocol):
    provider: str
    model: str
    dimensions: int
    min_score: float  # below this, a passage is not about the question
    leaves_our_systems: bool

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_question(self, text: str) -> list[float]: ...


class FakeEmbedder:
    """Counts words in hashed places. The same text always gives the same vector.

    Texts that share words are similar, so development and tests work without a
    provider. It knows nothing about meaning.
    """

    provider = EmbeddingProvider.FAKE.value
    model = "hashed-words-1"
    dimensions = 768
    min_score = 0.2  # above what one word in the same place by chance gives
    leaves_our_systems = False

    def embed_passages(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    def embed_question(self, text: str) -> list[float]:
        return self._embed(text)

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimensions
        for word in re.findall(r"\w+", text.casefold()) or [text]:
            number = int.from_bytes(blake2b(word.encode(), digest_size=8).digest())
            # No signs: opposite ones could cancel out to a vector without a direction.
            vector[number % self.dimensions] += 1.0
        length = math.sqrt(sum(value * value for value in vector))
        return [value / length for value in vector]


def build_embedder(settings: Settings) -> Embedder | None:
    """None while embeddings are off. Calls nothing yet."""
    if settings.embedding_provider is EmbeddingProvider.OFF:
        return None
    if settings.embedding_provider is EmbeddingProvider.FAKE:
        return FakeEmbedder()
    return OpenRouterEmbedder(
        settings.llm_api_key,
        model=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        min_score=settings.embedding_min_score,
        price=settings.embedding_price,
        spending=SpendingRecord.of(settings),
    )


def describes(embedder: Embedder, index: SearchIndex) -> bool:
    """Whether the index holds this embedder's vectors. Others are never compared."""
    ours = (embedder.provider, embedder.model, embedder.dimensions, SPLITTER_VERSION)
    return ours == (index.provider, index.model, index.dimensions, index.splitter_version)


def may_embed(embedder: Embedder, *, is_sample: bool) -> bool:
    """D41: only sample data may leave our systems."""
    return is_sample or not embedder.leaves_our_systems
