"""The knowledge worker: reads uploaded files and makes approved versions searchable.

Run as `python -m app.cli knowledge-worker`, apart from the worker for refunds, so
that a large or harmful file never delays one. Several may run at once.
"""

import ctypes
import logging
import tempfile
import threading
from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db import build_session_factory
from app.models import SearchIndex
from app.repositories import cases as case_repository
from app.repositories import documents as document_repository
from app.repositories import knowledge_index as index_repository
from app.services import documents, knowledge_indexing, knowledge_rebuild
from app.services.embeddings import Embedder, build_embedder, describes
from app.services.knowledge_policy import MAX_ATTEMPTS
from app.services.knowledge_rebuild import RebuildError
from app.services.vector_store import VectorStore, build_vector_store
from app.worker import Job, JobLoop, stop_on_signals

logger = logging.getLogger(__name__)

# How often Qdrant is compared with PostgreSQL, besides after each start.
REPAIR_EVERY = timedelta(hours=1)
HEARTBEAT = Path(tempfile.gettempdir()) / "serviqra-knowledge-worker-heartbeat"


class KnowledgeWorker(JobLoop):
    name = "knowledge worker"
    id_name = "version_id"

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        embedder: Embedder | None,
        store: VectorStore | None,
        *,
        poll_seconds: float,
        stop: threading.Event,
        heartbeat: Path = HEARTBEAT,
    ) -> None:
        super().__init__(session_factory, poll_seconds=poll_seconds, stop=stop, heartbeat=heartbeat)
        self._settings = settings
        self._embedder = embedder
        self._store = store
        self._index: SearchIndex | None = None
        self._repair_at: datetime | None = None  # at once after a start
        self._jobs = (Job("read", self._find_unread, self._read),)
        if embedder is not None and store is not None:
            self._jobs += (
                Job("repair", self._find_repair, self._repair),
                Job("index", self._find_waiting, self._index_version),
                Job("delete_points", self._find_finished, self._delete_points),
            )

    def _find_unread(
        self, session: Session, _now: datetime, limit: int, skip: Collection[UUID]
    ) -> Sequence[UUID]:
        return document_repository.unread(session, limit, skip)

    def _read(self, session: Session, version_id: UUID) -> None:
        documents.read_version(session, self._settings, version_id)

    def _find_repair(
        self, session: Session, now: datetime, _limit: int, skip: Collection[UUID]
    ) -> Sequence[UUID]:
        index = index_repository.active(session)
        is_due = self._repair_at is None or self._repair_at <= now
        if index is None or index.id in skip or not is_due or not describes(self._embedder, index):
            return []
        return [index.id]

    def _repair(self, session: Session, index_id: UUID) -> None:
        now = case_repository.clock(session)
        index = session.get_one(SearchIndex, index_id)
        try:
            knowledge_rebuild.repair(
                session, self._embedder, self._store, index, on_progress=self._beat
            )
        except RebuildError as exc:
            if exc.code != "already_running":
                raise
        self._repair_at = now + REPAIR_EVERY

    def _find_waiting(
        self, session: Session, now: datetime, limit: int, skip: Collection[UUID]
    ) -> Sequence[UUID]:
        # Every time, because a rebuild can replace it.
        self._index = knowledge_indexing.open_index(session, self._embedder)
        return index_repository.waiting(session, self._index.id, now, MAX_ATTEMPTS, limit, skip)

    def _index_version(self, session: Session, version_id: UUID) -> None:
        knowledge_indexing.index_version(
            session, self._embedder, self._store, self._index, version_id, on_progress=self._beat
        )

    def _find_finished(
        self, session: Session, now: datetime, limit: int, skip: Collection[UUID]
    ) -> Sequence[UUID]:
        return index_repository.finished(session, self._index.id, now, limit, skip)

    def _delete_points(self, session: Session, version_id: UUID) -> None:
        knowledge_indexing.delete_points(session, self._store, self._index, version_id)


def hide_memory() -> None:
    """Keep the process that reads files from looking up our secrets in /proc.

    It runs as the same user, which could otherwise open this one's environment.
    """
    pr_set_dumpable = 4
    if ctypes.CDLL(None, use_errno=True).prctl(pr_set_dumpable, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl failed")


def run(settings: Settings, engine: Engine) -> None:
    hide_memory()
    stop = stop_on_signals()
    HEARTBEAT.unlink(missing_ok=True)  # from before a restart
    embedder = build_embedder(settings)
    if embedder is None:
        logger.info("embeddings are off: files are read, but nothing can be published")
    KnowledgeWorker(
        build_session_factory(engine),
        settings,
        embedder,
        build_vector_store(settings) if embedder else None,
        poll_seconds=settings.worker_poll_seconds,
        stop=stop,
    ).run()
    engine.dispose()
