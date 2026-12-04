"""Integration tests for SQLAlchemy 2.x async DI sessions, rollback, and concurrency."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shetabpy import GET, POST, Inject, Shetab
from shetabpy.database import (
    DatabaseConfig,
    create_sqlalchemy_providers,
    map_model,
    map_models,
    transaction,
)


class _IntegrationBase(DeclarativeBase):
    pass


class _UserORM(_IntegrationBase):
    __tablename__ = "integration_users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100))
    secret_note: Mapped[str] = mapped_column(String(100), default="private")


class _UserIn(BaseModel):
    name: str


class _UserOut(BaseModel):
    id: int
    name: str


def _build_crud_app(config: DatabaseConfig) -> Shetab:
    db, db_providers = create_sqlalchemy_providers(config)

    @POST("/users", status_code=201)
    async def create_user(data: _UserIn, session: Inject[AsyncSession]) -> _UserOut:
        row = _UserORM(name=data.name, secret_note="top-secret")
        if config.auto_commit:
            session.add(row)
            await session.flush()
        else:
            async with transaction(session):
                session.add(row)
        await session.refresh(row)
        return map_model(_UserOut, row)

    @POST("/users-crash")
    async def crash_after_insert(data: _UserIn, session: Inject[AsyncSession]) -> _UserOut:
        row = _UserORM(name=data.name)
        session.add(row)
        await session.flush()
        raise RuntimeError("boom after insert")

    @GET("/users")
    async def list_users(session: Inject[AsyncSession]) -> list[_UserOut]:
        rows = (await session.execute(select(_UserORM).order_by(_UserORM.id))).scalars().all()
        return map_models(_UserOut, rows)

    @GET("/session-id")
    async def session_id(session: Inject[AsyncSession]) -> dict[str, int]:
        await asyncio.sleep(0.01)
        return {"session_id": id(session)}

    app = Shetab(
        routes=[create_user, crash_after_insert, list_users, session_id],
        providers=db_providers,
        auto_discover=False,
    )

    @app.on_startup
    async def _init_schema() -> None:
        await db.create_all(_IntegrationBase.metadata)

    return app


async def test_crud_rollback_dto_isolation_and_concurrent_sessions() -> None:
    app = _build_crud_app(DatabaseConfig())

    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.post("/users", json={"name": "Ada"})
            r2 = await client.post("/users", json={"name": "Grace"})
            r_crash = await client.post("/users-crash", json={"name": "ShouldRollback"})
            r_list = await client.get("/users")
            concurrent_sessions = await asyncio.gather(
                *(client.get("/session-id") for _ in range(10))
            )

    assert r1.status_code == 201
    assert r1.json() == {"id": 1, "name": "Ada"}
    assert "secret_note" not in r1.json()
    assert r2.status_code == 201
    assert r_crash.status_code == 500

    assert r_list.status_code == 200
    assert r_list.json() == [
        {"id": 1, "name": "Ada"},
        {"id": 2, "name": "Grace"},
    ]

    # Every concurrent request received its own distinct AsyncSession.
    session_ids = {resp.json()["session_id"] for resp in concurrent_sessions}
    assert len(session_ids) == 10


async def test_auto_commit_and_null_pool_file_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    app = _build_crud_app(
        DatabaseConfig(
            url="sqlite+aiosqlite:///app.db",
            use_null_pool=True,
            auto_commit=True,
        )
    )

    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            ok = await client.post("/users", json={"name": "Linus"})
            crash = await client.post("/users-crash", json={"name": "Reverted"})
            listed = await client.get("/users")

    assert ok.status_code == 201
    assert crash.status_code == 500
    assert listed.json() == [{"id": 1, "name": "Linus"}]
