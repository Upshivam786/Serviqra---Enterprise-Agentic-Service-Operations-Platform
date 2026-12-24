"""The copies of the vectors in Qdrant (Phase 4 design, sections 5 and 6).

A point holds only the ID of its passage and of its version: no text, title or
reader. PostgreSQL decides what may be found, and Qdrant can be refilled from it.
"""

import warnings
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from uuid import UUID

import httpx
from qdrant_client import QdrantClient, models
from qdrant_client.common.client_exceptions import QdrantException
from qdrant_client.http.exceptions import ApiException

from app.core.config import Settings

TIMEOUT_SECONDS = 10
VERSION_ID = "version_id"
MAX_VERSIONS = 100_000  # how many `version_ids` can tell apart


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

    def search(
        self,
        collection: str,
        version_ids: Collection[UUID],
        vector: list[float],
        *,
        min_score: float,
        limit: int,
        without: Collection[UUID] = (),
    ) -> list[UUID]:
        """The IDs of the closest passages of these versions only, best first."""
        found = self.search_scored(
            collection, version_ids, vector, min_score=min_score, limit=limit, without=without
        )
        return [chunk_id for chunk_id, _ in found]

    def search_scored(
        self,
        collection: str,
        version_ids: Collection[UUID],
        vector: list[float],
        *,
        min_score: float,
        limit: int,
        without: Collection[UUID] = (),
    ) -> list[tuple[UUID, float]]:
        """The same, with the score of each."""
        if not version_ids:
            raise ValueError("a search needs the versions it may look in")
        allowed = models.MatchAny(any=[str(version_id) for version_id in version_ids])
        excluded = models.HasIdCondition(has_id=[str(chunk_id) for chunk_id in without])
        with _errors():
            found = self._client.query_points(
                collection,
                query=vector,
                query_filter=models.Filter(
                    must=[models.FieldCondition(key=VERSION_ID, match=allowed)],
                    must_not=[excluded] if without else None,
                ),
                # Every allowed point is compared, so that no other one has any influence.
                search_params=models.SearchParams(exact=True),
                score_threshold=min_score,
                limit=limit,
                with_payload=False,
            )
        return [(UUID(str(point.id)), point.score) for point in found.points]

    def chunk_ids(self, collection: str, version_id: UUID) -> set[UUID]:
        """The passages that are here for a version."""
        found: set[UUID] = set()
        offset = None
        with _errors():
            while True:
                points, offset = self._client.scroll(
                    collection,
                    _of(version_id),
                    limit=1000,
                    offset=offset,
                    with_payload=False,
                )
                found |= {UUID(str(point.id)) for point in points}
                if offset is None:
                    return found

    def version_ids(self, collection: str) -> set[UUID]:
        """Every version that has a point here."""
        with _errors():
            facet = self._client.facet(collection, VERSION_ID, limit=MAX_VERSIONS, exact=True)
        return {UUID(str(hit.value)) for hit in facet.hits}

    def delete_others(self, collection: str, version_id: UUID, keep: Collection[UUID]) -> None:
        """Remove the version's points that are not passages of it, and wait."""
        kept = models.HasIdCondition(has_id=[str(chunk_id) for chunk_id in keep])
        others = models.Filter(must=_of(version_id).must, must_not=[kept])
        with _errors():
            self._client.delete(collection, models.FilterSelector(filter=others), wait=True)

    def delete_collection(self, name: str) -> None:
        """Safe to repeat."""
        with _errors():
            if self._client.collection_exists(name):
                self._client.delete_collection(name)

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


def connect(url: str, api_key: str, *, timeout_seconds: int = TIMEOUT_SECONDS) -> QdrantClient:
    """A client that keeps its connections, whatever the host. Calls nothing yet."""
    with warnings.catch_warnings():
        # The key goes over plain HTTP, but only inside the Docker network.
        warnings.filterwarnings("ignore", message="Api key is used with an insecure connection")
        return QdrantClient(
            url=url,
            api_key=api_key,
            timeout=timeout_seconds,
            check_compatibility=False,  # it would call Qdrant right here
            # Qdrant closes a connection after 5 idle seconds. Given up earlier here,
            # none is used at the moment it closes, which would look like an outage.
            limits=httpx.Limits(keepalive_expiry=2),
        )


def build_vector_store(
    settings: Settings, *, timeout_seconds: int = TIMEOUT_SECONDS
) -> VectorStore:
    key = settings.qdrant_api_key.get_secret_value()
    return VectorStore(connect(settings.qdrant_url, key, timeout_seconds=timeout_seconds))
