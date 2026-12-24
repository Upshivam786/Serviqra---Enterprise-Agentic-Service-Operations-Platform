"""The copies of the vectors in Qdrant (Phase 4 design, sections 5 and 6).

A point holds only the ID of its passage and of its version: no text, title or
reader. PostgreSQL decides what may be found, and Qdrant can be refilled from it.
"""

import warnings
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from uuid import UUID

from qdrant_client import QdrantClient, models
from qdrant_client.common.client_exceptions import QdrantException
from qdrant_client.http.exceptions import ApiException

from app.core.config import Settings

TIMEOUT_SECONDS = 10
VERSION_ID = "version_id"


class VectorStoreError(Exception):
    """Qdrant did not answer, or refused. Never holds its message."""


class VectorStore:
    def __init__(self, client: QdrantClient) -> None:
        self._client = client

    def has_collection(self, name: str) -> bool:
        with _errors():
            return self._client.collection_exists(name)

    def create_collection(self, name: str, dimensions: int) -> None:
        """Do nothing if it exists, for example because another worker was faster."""
        with _errors():
            if not self._client.collection_exists(name):
                try:
                    self._client.create_collection(
                        name,
                        vectors_config=models.VectorParams(
                            size=dimensions, distance=models.Distance.COSINE
                        ),
                        # Searches compare every allowed point, so no approximate index.
                        hnsw_config=models.HnswConfigDiff(m=0),
                    )
                except ApiException:
                    if not self._client.collection_exists(name):
                        raise
            # Repeated safely, in case a crash came between the two.
            self._client.create_payload_index(
                name, VERSION_ID, models.PayloadSchemaType.UUID, wait=True
            )

    def upsert(
        self, collection: str, version_id: UUID, points: Sequence[tuple[UUID, list[float]]]
    ) -> None:
        """Write (passage ID, vector) and wait until they are applied. Safe to repeat."""
        with _errors():
            self._client.upsert(
                collection,
                [
                    models.PointStruct(
                        id=str(chunk_id), vector=vector, payload={VERSION_ID: str(version_id)}
                    )
                    for chunk_id, vector in points
                ],
                wait=True,
            )

    def count(self, collection: str, version_id: UUID) -> int:
        with _errors():
            return self._client.count(collection, _of(version_id), exact=True).count

    def delete(self, collection: str, version_id: UUID) -> None:
        """Remove every point of a version, and wait. Safe to repeat."""
        with _errors():
            if self._client.collection_exists(collection):
                self._client.delete(
                    collection, models.FilterSelector(filter=_of(version_id)), wait=True
                )


def _of(version_id: UUID) -> models.Filter:
    match = models.MatchValue(value=str(version_id))
    return models.Filter(must=[models.FieldCondition(key=VERSION_ID, match=match)])


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except (ApiException, QdrantException):  # also when there is no connection
        raise VectorStoreError from None


def build_vector_store(settings: Settings) -> VectorStore:
    with warnings.catch_warnings():
        # The key goes over plain HTTP, but only inside the Docker network.
        warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
        client = QdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key.get_secret_value(),
            timeout=TIMEOUT_SECONDS,
            check_compatibility=False,  # it would call Qdrant right here
        )
    return VectorStore(client)
