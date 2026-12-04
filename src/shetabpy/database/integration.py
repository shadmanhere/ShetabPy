"""SQLAlchemy 2.x async engine, connection pooling, and DI session providers."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager

from sqlalchemy import MetaData, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool, StaticPool

from shetabpy.database.interfaces import DatabaseConfig
from shetabpy.di.providers import Provider
from shetabpy.di.scopes import Inject, Scope


def _is_sqlite_url(url: str) -> bool:
    return url.lower().startswith("sqlite")


def _is_sqlite_memory_url(url: str) -> bool:
    lowered = url.lower()
    return _is_sqlite_url(lowered) and (
        ":memory:" in lowered or lowered.rstrip("/") == "sqlite+aiosqlite://"
    )


def _create_configured_engine(config: DatabaseConfig) -> AsyncEngine:
    if config.use_null_pool:
        return create_async_engine(
            config.url,
            echo=config.echo,
            poolclass=NullPool,
        )

    if _is_sqlite_memory_url(config.url):
        return create_async_engine(
            config.url,
            echo=config.echo,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )

    if _is_sqlite_url(config.url):
        return create_async_engine(
            config.url,
            echo=config.echo,
            pool_pre_ping=config.pool_pre_ping,
            pool_recycle=config.pool_recycle,
        )

    return create_async_engine(
        config.url,
        echo=config.echo,
        pool_size=config.pool_size,
        max_overflow=config.max_overflow,
        pool_timeout=config.pool_timeout,
        pool_recycle=config.pool_recycle,
        pool_pre_ping=config.pool_pre_ping,
    )


class SQLAlchemyDatabase:
    """Async SQLAlchemy 2.x adapter managing engine, pool, and request-scoped sessions."""

    def __init__(self, config: DatabaseConfig | None = None) -> None:
        self.config: DatabaseConfig = config if config is not None else DatabaseConfig()
        self._engine: AsyncEngine = _create_configured_engine(self.config)
        self._session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self._engine,
            expire_on_commit=False,
        )

    @property
    def engine(self) -> AsyncEngine:
        """Return the configured SQLAlchemy AsyncEngine."""
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Return the configured async_sessionmaker for AsyncSession."""
        return self._session_factory

    async def startup(self) -> None:
        """Verify database connectivity on application startup."""
        await self.ping()

    async def shutdown(self) -> None:
        """Dispose of the connection pool on application shutdown."""
        await self._engine.dispose()

    async def ping(self) -> bool:
        """Execute a lightweight connectivity check."""
        async with self._engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True

    async def create_all(self, metadata: MetaData) -> None:
        """Create database tables for *metadata* (convenience helper for dev/tests)."""
        async with self._engine.begin() as conn:
            await conn.run_sync(metadata.create_all)

    async def drop_all(self, metadata: MetaData) -> None:
        """Drop database tables for *metadata*."""
        async with self._engine.begin() as conn:
            await conn.run_sync(metadata.drop_all)

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession]:
        """Open a request-scoped AsyncSession with deterministic rollback/close cleanup."""
        async with self._session_factory() as db_session:
            try:
                yield db_session
                if self.config.auto_commit and db_session.in_transaction():
                    await db_session.commit()
            except BaseException:
                if db_session.in_transaction():
                    await db_session.rollback()
                raise

    def providers(self) -> tuple[Callable[..., object], ...]:
        """Return DI @Provider callables wiring config, engine, factory, and AsyncSession."""
        db_instance = self

        @Provider(scope=Scope.APPLICATION)
        def provide_db_config() -> DatabaseConfig:
            return db_instance.config

        @Provider(scope=Scope.APPLICATION)
        async def provide_database() -> AsyncIterator[SQLAlchemyDatabase]:
            await db_instance.startup()
            try:
                yield db_instance
            finally:
                await db_instance.shutdown()

        @Provider(scope=Scope.APPLICATION)
        def provide_engine(db: Inject[SQLAlchemyDatabase]) -> AsyncEngine:
            return db.engine

        @Provider(scope=Scope.APPLICATION)
        def provide_session_factory(
            db: Inject[SQLAlchemyDatabase],
        ) -> async_sessionmaker[AsyncSession]:
            return db.session_factory

        @Provider(scope=Scope.REQUEST)
        async def provide_session(
            factory: Inject[async_sessionmaker[AsyncSession]],
        ) -> AsyncIterator[AsyncSession]:
            async with factory() as db_session:
                try:
                    yield db_session
                    if db_instance.config.auto_commit and db_session.in_transaction():
                        await db_session.commit()
                except BaseException:
                    if db_session.in_transaction():
                        await db_session.rollback()
                    raise

        return (
            provide_db_config,
            provide_database,
            provide_engine,
            provide_session_factory,
            provide_session,
        )


def create_sqlalchemy_providers(
    config: DatabaseConfig | None = None,
) -> tuple[SQLAlchemyDatabase, tuple[Callable[..., object], ...]]:
    """Create a SQLAlchemyDatabase adapter along with its ready-to-register DI providers."""
    db = SQLAlchemyDatabase(config)
    return (db, db.providers())
