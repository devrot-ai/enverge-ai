"""Alembic environment for installed and source-checkout migrations."""

from __future__ import annotations

import os
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import Connection

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

from forge.db.models import Base, get_configured_database_url  # noqa: E402

target_metadata = Base.metadata


def get_url() -> str:
    configured_url = config.attributes.get("database_url")
    if isinstance(configured_url, str) and configured_url:
        return configured_url
    environment_url = os.environ.get("FORGELAB_DATABASE_URL") or os.environ.get("FORGELAB_DB_URL")
    if environment_url:
        return environment_url
    if any(
        os.environ.get(name)
        for name in (
            "FORGELAB_DATABASE_HOST",
            "FORGELAB_DATABASE_PORT",
            "FORGELAB_DATABASE_USERNAME",
            "FORGELAB_DATABASE_PASSWORD",
            "FORGELAB_DATABASE_NAME",
            "FORGELAB_DB",
            "FORGELAB_DB_PATH",
        )
    ):
        return get_configured_database_url(Path.cwd())
    return config.get_main_option("sqlalchemy.url") or "sqlite:///forgelab.db"


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _run_migrations(connection)
        return

    connectable = create_engine(get_url(), poolclass=pool.NullPool)
    with connectable.connect() as migration_connection:
        _run_migrations(migration_connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
