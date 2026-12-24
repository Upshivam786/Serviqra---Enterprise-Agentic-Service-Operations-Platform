"""Database engine and session management."""

import time
from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import Request
from sqlalchemy import Connection, Engine, create_engine, event, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import ORMExecuteState, Session, sessionmaker

from app.core.config import DatabaseSettings

# How long to wait for a free connection when all are in use.
POOL_TIMEOUT_SECONDS = 5


def build_engine(settings: DatabaseSettings) -> Engine:
    """Create an engine. No connection is opened until first use."""
    return create_engine(
        settings.database_url,
        pool_pre_ping=True,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        # Keep bound values (emails, password hashes) out of logs and errors.
        hide_parameters=True,
        connect_args={"connect_timeout": 5, "options": "-c timezone=utc"},
    )


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def get_session(request: Request) -> Iterator[Session]:
    """FastAPI dependency. Services commit; anything uncommitted rolls back."""
    with request.app.state.session_factory() as session:
        yield session


def is_database_away(exc: Exception) -> bool:
    """A lost or refused connection, which is not the fault of the request."""
    if not isinstance(exc, DBAPIError):
        return False
    sqlstate = getattr(exc.orig, "sqlstate", None)
    # 57P: the server is shutting down or starting. No state: it did not answer.
    return exc.connection_invalidated or sqlstate is None or sqlstate.startswith(("08", "57P"))


class TimeLimitExceededError(Exception):
    """The time was up before the transaction was committed, so nothing of it is saved."""


@contextmanager
def time_limit(session: Session, seconds: float) -> Iterator[None]:
    """Stop the session's work after this long, whatever it is doing.

    Once the time is up, no query starts and nothing is committed. The database
    itself cancels a statement that is still running.
    """
    deadline = time.monotonic() + seconds

    # Always the time that is left, so a call of many statements is limited as a whole.
    def check(*_args: object) -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeLimitExceededError
        return left

    def limit_statements(connection: Connection) -> None:
        milliseconds = max(1, int(check() * 1000))  # 0 would mean no limit
        connection.execute(select(func.set_config("statement_timeout", str(milliseconds), True)))

    def before_query(state: ORMExecuteState) -> None:
        limit_statements(state.session.connection())

    def before_flush(session: Session, *_args: object) -> None:
        limit_statements(session.connection())

    listeners = {
        "do_orm_execute": before_query,
        "before_flush": before_flush,
        "before_commit": check,
    }
    for name, listener in listeners.items():
        event.listen(session, name, listener)
    try:
        yield
    finally:
        for name, listener in listeners.items():
            event.remove(session, name, listener)
