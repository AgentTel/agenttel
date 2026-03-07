"""Alembic environment configuration for AgentTel Platform.

The project uses raw aiosqlite (not SQLAlchemy ORM) for its data layer,
so we define a minimal SQLAlchemy MetaData object in ``app.data.schema``
that mirrors the tables created in ``app.data.storage._SCHEMA``.  This
allows Alembic's autogenerate to diff the database against the declared
schema.

For local development the migration runner uses a synchronous SQLite
connection.  When PostgreSQL is introduced for production the async
path can be activated by swapping to an async engine below.
"""

from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context

# ---- Alembic Config object -------------------------------------------
config = context.config

import os

# Allow overriding the database URL via environment variable.
# For PostgreSQL migrations, use:
#   DATABASE_URL=postgresql://user:pass@host:5432/agenttel alembic upgrade head
_db_url_override = os.environ.get("DATABASE_URL", "")
if _db_url_override:
    # Alembic runs synchronously — strip async drivers if present
    _db_url_override = _db_url_override.replace("+aiosqlite", "").replace("+asyncpg", "")
    # Ensure postgresql:// scheme (psycopg2 is the sync default)
    if _db_url_override.startswith("postgresql://"):
        _db_url_override = _db_url_override  # psycopg2 handles this natively
    config.set_main_option("sqlalchemy.url", _db_url_override)

# Interpret the config file for Python logging if present.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# ---- Schema metadata -------------------------------------------------
# The MetaData lives in app/data/schema.py alongside storage.py.
# It is importable because alembic.ini sets ``prepend_sys_path = .``,
# which adds the backend/ directory to sys.path.
from app.data.schema import target_metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL and not an Engine,
    though an Engine is acceptable here as well.  By skipping the
    Engine creation we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.
    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we create an Engine and associate a connection
    with the context.
    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
