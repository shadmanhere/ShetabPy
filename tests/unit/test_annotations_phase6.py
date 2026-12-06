"""Phase 6 tests: @Transactional ([db]), @OnBoot/@OnShutdown lifecycle, AOT parity, examples."""

from __future__ import annotations

import importlib
import importlib.util
import json
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from shetabpy import (
    GET,
    POST,
    ConfigurationError,
    Controller,
    DIError,
    Inject,
    OnBoot,
    OnShutdown,
    Provider,
    RouteValidationError,
    Scope,
    Service,
    Shetab,
)
from shetabpy.core.compiler import (
    build_application_bundle,
    build_compiled_artifacts,
    build_di_graph,
    build_registry,
)
from shetabpy.database import (
    DatabaseConfig,
    SQLAlchemyDatabase,
    Transactional,
    map_model,
    map_models,
    transaction,
)


class _TxBase(DeclarativeBase):
    pass


class _TxAccount(_TxBase):
    __tablename__ = "tx_accounts"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    balance: Mapped[int] = mapped_column(default=0)


class _AccountIn(BaseModel):
    name: str
    balance: int = 100
    fail: bool = False


class _AccountOut(BaseModel):
    id: int
    name: str
    balance: int


@Service(scope=Scope.REQUEST)
class _AccountService:
    def __init__(self, session: Inject[AsyncSession]) -> None:
        self.session = session

    @Transactional
    async def create_via_service(self, name: str, balance: int, *, fail: bool = False) -> int:
        assert self.session.in_transaction() is True
        row = _TxAccount(name=name, balance=balance)
        self.session.add(row)
        await self.session.flush()
        if fail:
            raise ValueError("service failure triggers rollback")
        return row.id


@Service(scope=Scope.APPLICATION)
class _TeardownProbe:
    pass


def _make_sqlite_db(tmp_path: Path, name: str = "tx.db") -> SQLAlchemyDatabase:
    db_file = tmp_path / name
    return SQLAlchemyDatabase(
        DatabaseConfig(url=f"sqlite+aiosqlite:///{db_file.as_posix()}", auto_commit=False)
    )


# ---------------------------------------------------------------------------
# 1. @Transactional on Routes, Controllers, and @Service Methods
# ---------------------------------------------------------------------------


async def test_transactional_route_commit_rollback_and_savepoint(tmp_path: Path) -> None:
    db = _make_sqlite_db(tmp_path, "route_tx.db")

    @Provider(scope=Scope.REQUEST)
    async def provide_session() -> AsyncIterator[AsyncSession]:
        async with db.session() as session:
            yield session

    @POST("/accounts", status_code=201)
    @Transactional
    async def create_account(
        payload: _AccountIn,
        session: Inject[AsyncSession],
    ) -> _AccountOut:
        row = _TxAccount(name=payload.name, balance=payload.balance)
        session.add(row)
        await session.flush()
        if payload.fail:
            raise RuntimeError("abort transaction")
        await session.refresh(row)
        return map_model(_AccountOut, row)

    @POST("/accounts/nested")
    @Transactional
    async def create_with_savepoint(
        payload: _AccountIn,
        session: Inject[AsyncSession],
    ) -> dict[str, object]:
        # Outer @Transactional opened a transaction; inner transaction() uses a savepoint.
        assert session.in_transaction() is True
        async with transaction(session):
            row = _TxAccount(name=payload.name, balance=payload.balance)
            session.add(row)
            await session.flush()
        return {"ok": True}

    @GET("/accounts")
    async def list_accounts(session: Inject[AsyncSession]) -> list[_AccountOut]:
        rows = (await session.execute(select(_TxAccount).order_by(_TxAccount.id))).scalars().all()
        return map_models(_AccountOut, rows)

    app = Shetab(
        routes=[create_account, create_with_savepoint, list_accounts],
        providers=[provide_session],
        auto_discover=False,
    )
    app.on_startup(db.startup)
    app.on_startup(lambda: db.create_all(_TxBase.metadata))
    app.on_shutdown(db.shutdown)

    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.post("/accounts", json={"name": "alice", "balance": 50})
            assert r1.status_code == 201
            assert r1.json()["name"] == "alice"

            r_fail = await client.post(
                "/accounts",
                json={"name": "bob-rolled-back", "balance": 99, "fail": True},
            )
            assert r_fail.status_code == 500

            r_nested = await client.post(
                "/accounts/nested",
                json={"name": "carol", "balance": 200},
            )
            assert r_nested.status_code == 200

            listed = await client.get("/accounts")
            assert listed.status_code == 200
            names = [item["name"] for item in listed.json()]
            assert names == ["alice", "carol"]


async def test_transactional_controller_and_service_commit_rollback(tmp_path: Path) -> None:
    db = _make_sqlite_db(tmp_path, "ctrl_svc_tx.db")

    @Provider(scope=Scope.REQUEST)
    async def provide_session() -> AsyncIterator[AsyncSession]:
        async with db.session() as session:
            yield session

    @Controller("/ctrl-accounts")
    class AccountController:
        def __init__(self, session: Inject[AsyncSession]) -> None:
            self.session = session

        @POST("/direct")
        @Transactional
        async def create_direct(self, payload: _AccountIn) -> _AccountOut:
            row = _TxAccount(name=payload.name, balance=payload.balance)
            self.session.add(row)
            await self.session.flush()
            if payload.fail:
                raise RuntimeError("controller rollback")
            await self.session.refresh(row)
            return map_model(_AccountOut, row)

        @POST("/svc")
        async def via_service(
            self,
            payload: _AccountIn,
            svc: Inject[_AccountService],
        ) -> dict[str, int]:
            row_id = await svc.create_via_service(payload.name, payload.balance, fail=payload.fail)
            return {"id": row_id}

        @GET("/")
        async def list_all(self) -> list[_AccountOut]:
            rows = (
                (await self.session.execute(select(_TxAccount).order_by(_TxAccount.id)))
                .scalars()
                .all()
            )
            return map_models(_AccountOut, rows)

    app = Shetab(
        controllers=[AccountController],
        services=[_AccountService],
        providers=[provide_session],
        auto_discover=False,
    )
    app.on_startup(db.startup)
    app.on_startup(lambda: db.create_all(_TxBase.metadata))
    app.on_shutdown(db.shutdown)

    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            assert (
                await client.post("/ctrl-accounts/direct", json={"name": "c-ok", "balance": 10})
            ).status_code == 200
            assert (
                await client.post(
                    "/ctrl-accounts/direct",
                    json={"name": "c-fail", "balance": 10, "fail": True},
                )
            ).status_code == 500
            assert (
                await client.post("/ctrl-accounts/svc", json={"name": "s-ok", "balance": 20})
            ).status_code == 200
            assert (
                await client.post(
                    "/ctrl-accounts/svc",
                    json={"name": "s-fail", "balance": 20, "fail": True},
                )
            ).status_code == 500

            rows = (await client.get("/ctrl-accounts/")).json()
            assert [r["name"] for r in rows] == ["c-ok", "s-ok"]


def test_transactional_compile_time_validation_errors() -> None:
    @POST("/no-session")
    @Transactional
    async def missing_session() -> dict[str, bool]:
        return {"ok": True}

    with pytest.raises(RouteValidationError, match="Inject\\[AsyncSession\\]"):
        build_registry(functions=[missing_session])

    @POST("/sync-tx")
    @Transactional
    def sync_handler(session: Inject[AsyncSession]) -> dict[str, bool]:
        del session
        return {"ok": True}

    with pytest.raises(RouteValidationError, match="async def"):
        build_registry(functions=[sync_handler])

    @Service(scope=Scope.REQUEST)
    class BadServiceNoSession:
        @Transactional
        async def run(self) -> None:
            return None

    reg = build_registry()
    with pytest.raises(DIError, match="Inject\\[AsyncSession\\]"):
        build_di_graph(reg, services=[BadServiceNoSession])

    @Service(scope=Scope.REQUEST)
    class BadServiceSync:
        def __init__(self, session: Inject[AsyncSession]) -> None:
            self.session = session

        @Transactional
        def run_sync(self) -> None:
            return None

    with pytest.raises(DIError, match="async def"):
        build_di_graph(reg, services=[BadServiceSync])


# ---------------------------------------------------------------------------
# 2. Core Apps Never Import SQLAlchemy
# ---------------------------------------------------------------------------


def test_core_app_with_on_boot_never_imports_sqlalchemy(tmp_path: Path) -> None:
    script = f"""
import asyncio
import sys
import httpx
from shetabpy import GET, OnBoot, OnShutdown, Shetab, StorageConfig

events = []

@OnBoot(order=1)
async def boot() -> None:
    events.append("boot")

@OnShutdown(order=1)
def down() -> None:
    events.append("down")

@GET("/ping")
async def ping() -> dict[str, bool]:
    return {{"ok": True}}

app = Shetab(
    routes=[ping],
    startup_hooks=[boot],
    shutdown_hooks=[down],
    storage=StorageConfig(backend="filesystem", dir={str(tmp_path / "u")!r}),
    auto_discover=False,
)

async def main() -> None:
    async with app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/ping")
            assert resp.status_code == 200
    assert events == ["boot", "down"]

asyncio.run(main())
assert "sqlalchemy" not in sys.modules
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 3. @OnBoot & @OnShutdown Ordering, Validation, Discovery & Isolation
# ---------------------------------------------------------------------------


async def test_on_boot_and_on_shutdown_ordering_validation_and_isolation() -> None:
    with pytest.raises(ConfigurationError, match="order must be an int"):
        OnBoot(order=True)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="order must be an int"):
        OnShutdown(order="1")  # type: ignore[arg-type]

    @OnBoot
    def bad_hook(required_arg: int) -> None:
        del required_arg

    with pytest.raises(ConfigurationError, match="zero required arguments"):
        Shetab(startup_hooks=[bad_hook], auto_discover=False)  # type: ignore[list-item]

    events: list[str] = []

    @OnBoot(order=10)
    async def boot_late() -> None:
        events.append("boot:10")

    @OnBoot(order=-5)
    def boot_early() -> None:
        events.append("boot:-5")

    @OnBoot
    async def boot_default() -> None:
        events.append("boot:0")

    @OnShutdown(order=-2)
    def down_first() -> None:
        events.append("down:-2")

    @OnShutdown(order=5)
    async def down_last() -> None:
        events.append("down:5")

    @Provider(scope=Scope.APPLICATION)
    async def provide_probe() -> AsyncIterator[_TeardownProbe]:
        events.append("di:startup")
        try:
            yield _TeardownProbe()
        finally:
            events.append("di:shutdown")

    @GET("/probe")
    async def probe(item: Inject[_TeardownProbe]) -> dict[str, bool]:
        del item
        return {"ok": True}

    app_a = Shetab(
        routes=[probe],
        providers=[provide_probe],
        startup_hooks=[boot_late, boot_early, boot_default],
        shutdown_hooks=[down_last, down_first],
        auto_discover=False,
    )
    app_b = Shetab(routes=[], auto_discover=False)

    async with app_b:
        assert events == []

    async with app_a:
        # DI startup runs before user @OnBoot hooks; user @OnBoot runs in order (-5, 0, 10)
        assert events == ["di:startup", "boot:-5", "boot:0", "boot:10"]

    # User @OnShutdown runs in ascending order (-2, 5) BEFORE DI/storage/cache teardown
    assert events == [
        "di:startup",
        "boot:-5",
        "boot:0",
        "boot:10",
        "down:-2",
        "down:5",
        "di:shutdown",
    ]


# ---------------------------------------------------------------------------
# 4. AOT .shetab/compiled_app.py Parity (@Transactional + @OnBoot/@OnShutdown)
# ---------------------------------------------------------------------------


async def test_aot_compiled_app_transactional_and_lifecycle_parity(tmp_path: Path) -> None:
    module_name = "aot_phase6_sample_mod"
    db_path = tmp_path / "aot_phase6.db"
    sample_file = tmp_path / f"{module_name}.py"
    sample_file.write_text(
        f"""
from __future__ import annotations
from collections.abc import AsyncIterator
from pydantic import BaseModel
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from shetabpy import GET, POST, Inject, OnBoot, OnShutdown, Provider, Scope, Service
from shetabpy.database import (
    DatabaseConfig,
    SQLAlchemyDatabase,
    Transactional,
    map_model,
    map_models,
)

class Base(DeclarativeBase):
    pass

class ItemRow(Base):
    __tablename__ = "aot_items"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80))

class ItemIn(BaseModel):
    name: str
    fail: bool = False

class ItemOut(BaseModel):
    id: int
    name: str

EVENTS: list[str] = []
db = SQLAlchemyDatabase(DatabaseConfig(url="sqlite+aiosqlite:///{db_path.as_posix()}"))

@OnBoot(order=-1)
async def boot_db() -> None:
    EVENTS.append("boot:-1")
    await db.startup()
    await db.create_all(Base.metadata)

@OnBoot(order=2)
def boot_ready() -> None:
    EVENTS.append("boot:2")

@OnShutdown(order=1)
def shutdown_first() -> None:
    EVENTS.append("shutdown:1")

@OnShutdown(order=5)
async def shutdown_db() -> None:
    EVENTS.append("shutdown:5")
    await db.shutdown()

@Provider(scope=Scope.REQUEST)
async def provide_session() -> AsyncIterator[AsyncSession]:
    async with db.session() as session:
        yield session

@Service(scope=Scope.REQUEST)
class ItemSvc:
    def __init__(self, session: Inject[AsyncSession]) -> None:
        self.session = session

    @Transactional
    async def save_item(self, name: str, *, fail: bool = False) -> ItemOut:
        row = ItemRow(name=name)
        self.session.add(row)
        await self.session.flush()
        if fail:
            raise RuntimeError("svc rollback")
        await self.session.refresh(row)
        return map_model(ItemOut, row)

@POST("/items/route")
@Transactional
async def create_route_tx(payload: ItemIn, session: Inject[AsyncSession]) -> ItemOut:
    row = ItemRow(name=payload.name)
    session.add(row)
    await session.flush()
    if payload.fail:
        raise RuntimeError("route rollback")
    await session.refresh(row)
    return map_model(ItemOut, row)

@POST("/items/svc")
async def create_svc_tx(payload: ItemIn, svc: Inject[ItemSvc]) -> ItemOut:
    return await svc.save_item(payload.name, fail=payload.fail)

@GET("/items")
async def list_items(session: Inject[AsyncSession]) -> list[ItemOut]:
    rows = (await session.execute(select(ItemRow).order_by(ItemRow.id))).scalars().all()
    return map_models(ItemOut, rows)
""",
        encoding="utf-8",
    )

    sys.path.insert(0, str(tmp_path))
    try:
        mod = importlib.import_module(module_name)
        bundle = build_application_bundle(scan=[module_name])
        out_dir = tmp_path / ".shetab"
        artifacts = build_compiled_artifacts(
            bundle.registry,
            output_dir=out_dir,
            di_graph=bundle.di_graph,
            startup_hooks=bundle.startup_hooks,
            shutdown_hooks=bundle.shutdown_hooks,
        )

        manifest = json.loads(artifacts.manifest_path.read_text(encoding="utf-8"))
        assert manifest["startup_hooks"] == [
            f"{module_name}:boot_db",
            f"{module_name}:boot_ready",
        ]
        assert manifest["shutdown_hooks"] == [
            f"{module_name}:shutdown_first",
            f"{module_name}:shutdown_db",
        ]
        route_tx_entry = next(r for r in manifest["routes"] if r["path"] == "/items/route")
        assert route_tx_entry["transactional"] is True

        spec = importlib.util.spec_from_file_location(
            "compiled_phase6_aot",
            artifacts.compiled_app_path,
        )
        assert spec is not None and spec.loader is not None
        compiled_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(compiled_mod)
        compiled_app: Shetab = compiled_mod.create_compiled_app()

        async with compiled_app:
            assert mod.EVENTS == ["boot:-1", "boot:2"]
            transport = httpx.ASGITransport(app=compiled_app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                assert (await client.post("/items/route", json={"name": "r-ok"})).status_code == 200
                assert (
                    await client.post("/items/route", json={"name": "r-fail", "fail": True})
                ).status_code == 500
                assert (await client.post("/items/svc", json={"name": "s-ok"})).status_code == 200
                assert (
                    await client.post("/items/svc", json={"name": "s-fail", "fail": True})
                ).status_code == 500

                listed = (await client.get("/items")).json()
                assert [item["name"] for item in listed] == ["r-ok", "s-ok"]

        assert mod.EVENTS == ["boot:-1", "boot:2", "shutdown:1", "shutdown:5"]
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop(module_name, None)
        sys.modules.pop("compiled_phase6_aot", None)


# ---------------------------------------------------------------------------
# 5. Example Smoke Test (examples/annotations_app.py)
# ---------------------------------------------------------------------------


_REPO_ROOT = str(Path(__file__).resolve().parents[2])


async def test_examples_annotations_app_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "demo.db"
    monkeypatch.setenv("SHETAB_DB_URL", f"sqlite+aiosqlite:///{db_file.as_posix()}")
    monkeypatch.setenv("SHETAB_CACHE_BACKEND", "memory")
    monkeypatch.setenv("SHETAB_STORAGE_BACKEND", "filesystem")
    monkeypatch.setenv("SHETAB_STORAGE_DIR", str(tmp_path / "uploads"))

    sys.path.insert(0, _REPO_ROOT)
    try:
        sys.modules.pop("examples.annotations_app", None)
        demo_mod = importlib.import_module("examples.annotations_app")
        demo_app: Shetab = demo_mod.app

        async with demo_app:
            transport = httpx.ASGITransport(app=demo_app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://testserver",
            ) as client:
                unauth = await client.post("/v1/notes/", json={"title": "blocked"})
                assert unauth.status_code == 401

                forbidden = await client.post(
                    "/v1/notes/",
                    json={"title": "blocked"},
                    headers={"Authorization": "Bearer demo-reader"},
                )
                assert forbidden.status_code == 403

                created = await client.post(
                    "/v1/notes/",
                    json={"title": "Hello Annotations"},
                    headers={"Authorization": "Bearer demo-admin"},
                )
                assert created.status_code == 201
                note_id = created.json()["id"]

                attached = await client.post(
                    f"/v1/notes/{note_id}/attachment",
                    headers={"Authorization": "Bearer demo-admin"},
                    files={"file": ("readme.txt", b"attachment-data", "text/plain")},
                )
                assert attached.status_code == 200
                assert attached.json()["attachment_key"] is not None

                listed = await client.get("/v1/notes/?page-size=5")
                assert listed.status_code == 200
                assert listed.headers["x-content-source"] == "notes-catalog"
                assert listed.headers["x-annotations-demo"] == "1"
                assert "max-age=30" in listed.headers["cache-control"]
                assert len(listed.json()) == 1

                who = await client.get("/v1/whoami", headers={"X-Forwarded-For": "203.0.113.9"})
                assert who.status_code == 200
                assert who.json()["client_ip"] is None or isinstance(who.json()["client_ip"], str)
                assert who.json()["csrf_token"] is not None
    finally:
        if _REPO_ROOT in sys.path:
            sys.path.remove(_REPO_ROOT)
        sys.modules.pop("examples.annotations_app", None)
