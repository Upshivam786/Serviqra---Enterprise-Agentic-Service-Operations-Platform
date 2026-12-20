from alembic import context

from app.core.config import DatabaseSettings
from app.db import build_engine
from app.models import Base


def run_migrations() -> None:
    # Tests pass their own settings; otherwise read the environment.
    settings = context.config.attributes.get("settings") or DatabaseSettings()
    engine = build_engine(settings)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Offline migrations are not supported")
run_migrations()
