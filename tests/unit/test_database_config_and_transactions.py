"""Unit tests for DatabaseConfig, SQLAlchemyDatabase pooling, transactions, and DTO mapping."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy import String, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import NullPool

from shetabpy.database import (
    DatabaseConfig,
    SQLAlchemyDatabase,
    map_model,
    map_models,
    transaction,
)


class _UnitBase(DeclarativeBase):
    pass


class _ItemORM(_UnitBase):
    __tablename__ = "unit_items"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(80))
    internal_secret: Mapped[str] = mapped_column(String(80))


class _ItemOut(BaseModel):
    id: int
    title: str


def test_database_config_defaults_env_and_immutability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_cfg = DatabaseConfig()
    assert default_cfg.url == "sqlite+aiosqlite:///:memory:"
    assert default_cfg.pool_size == 5
    assert default_cfg.use_null_pool is False

    with pytest.raises(ValidationError):
        default_cfg.pool_size = 10  # type: ignore[misc]

    monkeypatch.setenv("SHETAB_DB_URL", "sqlite+aiosqlite:///test.db")
    monkeypatch.setenv("SHETAB_DB_POOL_SIZE", "12")
    monkeypatch.setenv("SHETAB_DB_USE_NULL_POOL", "true")
    monkeypatch.setenv("SHETAB_DB_AUTO_COMMIT", "true")

    env_cfg = DatabaseConfig()
    assert env_cfg.url == "sqlite+aiosqlite:///test.db"
    assert env_cfg.pool_size == 12
    assert env_cfg.use_null_pool is True
    assert env_cfg.auto_commit is True


async def test_null_pool_and_ping_lifecycle() -> None:
    db = SQLAlchemyDatabase(DatabaseConfig(use_null_pool=True))
    assert isinstance(db.engine.pool, NullPool)
    assert await db.ping() is True
    await db.shutdown()


async def test_transaction_commit_rollback_and_nested_savepoint() -> None:
    db = SQLAlchemyDatabase(DatabaseConfig())
    await db.create_all(_UnitBase.metadata)

    try:
        async with db.session() as session:
            async with transaction(session):
                session.add(_ItemORM(title="first", internal_secret="s1"))

            with pytest.raises(RuntimeError, match="abort"):
                async with transaction(session):
                    session.add(_ItemORM(title="rolled-back", internal_secret="s2"))
                    raise RuntimeError("abort")

        # Nested savepoint inside an active outer transaction.
        async with db.session() as session, transaction(session):
            session.add(_ItemORM(title="outer-kept", internal_secret="s3"))
            with pytest.raises(ValueError, match="inner fail"):
                async with transaction(session):
                    session.add(_ItemORM(title="inner-reverted", internal_secret="s4"))
                    raise ValueError("inner fail")

        async with db.session() as check_session:
            rows = (
                (await check_session.execute(select(_ItemORM).order_by(_ItemORM.id)))
                .scalars()
                .all()
            )
            dtos = map_models(_ItemOut, rows)
            single = map_model(_ItemOut, rows[0])

        assert [(d.id, d.title) for d in dtos] == [(1, "first"), (2, "outer-kept")]
        assert single == _ItemOut(id=1, title="first")
        assert "internal_secret" not in dtos[0].model_dump()
    finally:
        await db.shutdown()
