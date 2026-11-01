"""Alembic environment configuration for AgentTel Platform.

The project uses raw asyncpg (not SQLAlchemy ORM) for its data layer,
so we define a minimal SQLAlchemy MetaData object in ``agenttel_server.data.schema``
that mirrors the tables created in ``agenttel_server.platform.storage.postgres._PG_SCHEMA``.
This allows Alembic's autogenerate to diff the database against the declared
schema.

For migrations the runner uses a synchronous PostgreSQL connection via
psycopg2 (the default SQLAlchemy sync driver for PostgreSQL).
"""

import os
from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context

# ---- Alembic Config object -------------------------------------------
config = context.config

# Allow overriding the database URL via environment variable.
# Usage:
#   DATABASE_URL=postgresql://user:pass@host:5432/agenttel alembic upgrade head
_db_url_override = os.environ.get("DATABASE_URL", "")
if _db_url_override:
    if os.environ.get("DATABASE_PASSWORD_FILE"):
        # Compose keeps the password in a file; settings puts it in the URL.
        from agenttel_server.config import settings

        _db_url_override = settings.database_url
    # Alembic runs synchronously — strip async drivers if present
    _db_url_override = _db_url_override.replace("+asyncpg", "")
    # This option is interpolated, so a % in an encoded password has to be doubled.
    config.set_main_option("sqlalchemy.url", _db_url_override.replace("%", "%%"))

# Interpret the config file for Python logging if present.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# ---- Schema metadata -------------------------------------------------
# The MetaData lives in agenttel_server/data/schema.py alongside storage.py.
# It is importable because alembic.ini sets ``prepend_sys_path = .``,
# which adds the backend/ directory to sys.path.
from agenttel_server.data.schema import target_metadata  # noqa: E402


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
