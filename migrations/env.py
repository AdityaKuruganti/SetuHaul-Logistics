from alembic import context
from sqlalchemy import create_engine

from setuhaul.config import get_settings


def _url() -> str:
    # An explicit URL (set by the CLI / tests) wins over settings.
    return (
        context.config.attributes.get("url")
        or context.config.get_main_option("sqlalchemy.url")
        or get_settings().database_url
    )


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        context.configure(connection=connection, target_metadata=None)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(_url())
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=None)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations_online()
