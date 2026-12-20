"""Database engine and session management."""

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import DatabaseSettings


def build_engine(settings: DatabaseSettings) -> Engine:
    """Create an engine. No connection is opened until first use."""
    return create_engine(
        settings.database_url,
        pool_pre_ping=True,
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
