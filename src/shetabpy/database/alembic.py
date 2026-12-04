"""Alembic configuration helpers and async env.py template generator."""

from __future__ import annotations

from alembic import command
from alembic.config import Config


def build_alembic_config(
    script_location: str,
    db_url: str,
    *,
    config_file: str | None = None,
) -> Config:
    """Create a programmatic Alembic Config targeting *script_location* and *db_url*."""
    cfg = Config(config_file) if config_file is not None else Config()
    cfg.set_main_option("script_location", script_location)
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def render_alembic_env_template(
    target_metadata_setup: str = "target_metadata = None",
) -> str:
    """Render an async SQLAlchemy 2.x Alembic env.py script with zero hardcoded paths."""
    return f'''"""Async Alembic environment generated for ShetabPy."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

{target_metadata_setup}


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={{"paramstyle": "named"}},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {{}}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
'''


def upgrade_head(alembic_cfg: Config) -> None:
    """Upgrade the target database schema to the latest Alembic revision ('head')."""
    command.upgrade(alembic_cfg, "head")


def downgrade(alembic_cfg: Config, revision: str = "base") -> None:
    """Downgrade the target database schema to *revision* (default 'base')."""
    command.downgrade(alembic_cfg, revision)
