"""Alembic environment — async engine, URL sourced from application settings."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.models_registry import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Never read the URL from alembic.ini: one source of truth, and no credentials
# in a committed file.
config.set_main_option("sqlalchemy.url", get_settings().database_url_str)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    partitions: set[str] | None = None

    def include_name(name: str | None, type_: str, parent_names: object) -> bool:
        """Hide child partitions, which the worker creates and drops.

        Autogenerate would otherwise propose dropping every one. Decided from
        the catalog, not the name, so a stray table is still reported.
        """
        nonlocal partitions
        if type_ != "table":
            return True
        if partitions is None:
            # Queried on first use: running it before `configure` would open a
            # transaction that Alembic then leaves uncommitted.
            partitions = set(
                connection.scalars(text("SELECT relname FROM pg_class WHERE relispartition"))
            )
        return name not in partitions

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_name=include_name,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
