"""The background worker: deadlines, retries and recovery of refund requests (D27).

Run as `python -m app.cli worker`. It holds no rules: it finds requests that look
due and hands each to the service that locks it and checks again. So any number
of workers may run at once, and one that stops at any point loses nothing.
"""

import logging
import signal
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db import build_session_factory
from app.repositories import approvals as approval_repository
from app.repositories import cases as case_repository
from app.services import approvals, refunds
from app.services.approval_policy import ApprovalRules
from app.services.payment_provider import PaymentProvider, SimulatedPaymentProvider

logger = logging.getLogger(__name__)

BATCH_SIZE = 20
# A request that raised an error is left alone for this long, so that it cannot
# keep the worker from the others.
SKIP_SECONDS = 60
# Longer than handling any single request may take.
HEALTHY_SECONDS = 60
HEARTBEAT = Path(tempfile.gettempdir()) / "serviqra-worker-heartbeat"

Find = Callable[[Session, datetime, int, Collection[UUID]], Sequence[UUID]]


@dataclass(frozen=True)
class Job:
    name: str
    find: Find
    handle: Callable[[Session, UUID], object]


class Worker:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        rules: ApprovalRules,
        provider: PaymentProvider,
        *,
        poll_seconds: float,
        stop: threading.Event,
        heartbeat: Path = HEARTBEAT,
    ) -> None:
        self._session_factory = session_factory
        self._poll_seconds = poll_seconds
        self._stop = stop
        self._heartbeat = heartbeat
        self._skip_until: dict[UUID, float] = {}
        # Deadlines first: they never wait for the provider.
        self._jobs = (
            Job("expire", approval_repository.expired, approvals.expire_request),
            Job("mark_overdue", approval_repository.newly_overdue, approvals.mark_overdue),
            Job(
                "start",
                approval_repository.not_started,
                lambda session, id_: refunds.run_refund(session, rules, provider, id_),
            ),
            Job(
                "continue",
                approval_repository.unresolved,
                lambda session, id_: refunds.continue_refund(session, rules, provider, id_),
            ),
        )

    def run(self) -> None:
        """Work until asked to stop. The request being handled is always finished."""
        logger.info("worker started")
        while not self._stop.is_set():
            more = False
            try:
                more = self.run_once()
                self._beat()
            except Exception as exc:
                # Usually the database is away. The pool reconnects by itself.
                logger.error("worker cycle failed", extra={"error_type": type(exc).__name__})
            if not more:
                self._stop.wait(self._poll_seconds)
        logger.info("worker stopped")

    def run_once(self) -> bool:
        """One batch of each job. Returns whether there may be more to do right now."""
        more = False
        for job in self._jobs:
            due = self._find(job)
            for request_id in due:
                if self._stop.is_set():
                    return False
                self._handle(job, request_id)
                self._beat()
            more |= len(due) == BATCH_SIZE
        return more

    def _find(self, job: Job) -> Sequence[UUID]:
        now = time.monotonic()
        self._skip_until = {id_: until for id_, until in self._skip_until.items() if until > now}
        with self._session_factory() as session:
            clock = case_repository.clock(session)
            return job.find(session, clock, BATCH_SIZE, list(self._skip_until))

    def _handle(self, job: Job, request_id: UUID) -> None:
        details = {"job": job.name, "approval_id": str(request_id)}
        try:
            with self._session_factory() as session:
                job.handle(session, request_id)
        except Exception as exc:
            if _is_database_away(exc):
                raise
            # The type only: messages could hold the reason or the note.
            logger.error("worker job failed", extra=details | {"error_type": type(exc).__name__})
            self._skip_until[request_id] = time.monotonic() + SKIP_SECONDS
        else:
            logger.info("worker job done", extra=details)

    def _beat(self) -> None:
        self._heartbeat.touch()


def _is_database_away(exc: Exception) -> bool:
    """A lost or refused connection, which is not the fault of the request."""
    if not isinstance(exc, DBAPIError):
        return False
    sqlstate = getattr(exc.orig, "sqlstate", None)
    # 57P: the server is shutting down or starting. No state: it did not answer.
    return exc.connection_invalidated or sqlstate is None or sqlstate.startswith(("08", "57P"))


def is_healthy(poll_seconds: float, heartbeat: Path = HEARTBEAT) -> bool:
    """Whether the worker reached the database and made progress recently."""
    try:
        return time.time() - heartbeat.stat().st_mtime < HEALTHY_SECONDS + poll_seconds
    except FileNotFoundError:
        return False


def run(settings: Settings, engine: Engine) -> None:
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    HEARTBEAT.unlink(missing_ok=True)  # from before a restart
    session_factory = build_session_factory(engine)
    # The only provider there is. It never moves real money.
    provider = SimulatedPaymentProvider(session_factory)
    rules = ApprovalRules.of(settings)
    Worker(
        session_factory, rules, provider, poll_seconds=settings.worker_poll_seconds, stop=stop
    ).run()
    engine.dispose()
