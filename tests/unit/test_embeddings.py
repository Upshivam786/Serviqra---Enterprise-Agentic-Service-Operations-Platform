"""The fake embeddings, and what may leave our systems (Phase 4 design, section 13)."""

import math
import socket

import pytest

from app.core.config import EmbeddingProvider
from app.services.embeddings import FakeEmbedder, build_embedder, may_embed
from tests.conftest import make_settings


def similarity(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_the_same_text_gives_the_same_vector():
    # Fixed, or passages embedded before a restart could not be found after it.
    vector = FakeEmbedder().embed_question("Return window")
    assert [i for i, value in enumerate(vector) if value] == [
        i for i, value in enumerate(FakeEmbedder().embed_passages(["return, WINDOW!"])[0]) if value
    ]
    assert vector == FakeEmbedder().embed_question("Return window")


@pytest.mark.parametrize("text", ["Return window", "?!", "", "退货", "a " * 10_000])
def test_every_vector_has_length_one(text):
    vector = FakeEmbedder().embed_question(text)
    assert len(vector) == FakeEmbedder.dimensions
    assert math.isclose(similarity(vector, vector), 1)


def test_shared_words_make_texts_similar():
    embedder = FakeEmbedder()
    returns, shipping = embedder.embed_passages(
        ["Items may be returned within 30 days.", "Parcels travel by truck."]
    )
    question = embedder.embed_question("Within how many days can items be returned?")
    assert similarity(question, returns) > embedder.min_score > similarity(question, shipping)


def test_what_may_leave_our_systems():  # D41
    inside, outside = FakeEmbedder(), FakeEmbedder()
    outside.leaves_our_systems = True
    assert may_embed(inside, is_sample=False) and may_embed(inside, is_sample=True)
    assert may_embed(outside, is_sample=True) and not may_embed(outside, is_sample=False)


def test_which_embeddings_the_settings_choose():
    assert build_embedder(make_settings()) is None
    fake = make_settings(
        embedding_provider=EmbeddingProvider.FAKE,
        qdrant_url="http://127.0.0.1:1",
        qdrant_api_key="synthetic-test-key",
    )
    assert isinstance(build_embedder(fake), FakeEmbedder)


def test_tests_cannot_reach_the_network():
    with pytest.raises(RuntimeError, match="network"):
        socket.create_connection(("aiplatform.googleapis.com", 443), timeout=1)
    with socket.socket() as connection, pytest.raises(RuntimeError, match="network"):
        connection.connect(("203.0.113.1", 443))
