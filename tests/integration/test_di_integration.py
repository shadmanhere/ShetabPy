"""Integration tests for Phase 3 DI lifecycles, concurrent isolation, overrides, and AOT."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Protocol

import httpx
import pytest
from pydantic import BaseModel

from shetabpy import (
    GET,
    Controller,
    Inject,
    Provider,
    Scope,
    Service,
    Shetab,
    ShetabConfig,
)
from shetabpy.core.compiler import build_application_components, build_compiled_artifacts


class GreetingRepo(Protocol):
    def greet(self, name: str) -> str: ...


class RequestUnitOfWork:
    def __init__(self, seq: int) -> None:
        self.seq = seq
        self.closed = False


_lifecycle_events: list[str] = []
_uow_counter = 0


@Provider(scope=Scope.APPLICATION)
async def provide_app_pool() -> AsyncIterator[dict[str, str]]:
    _lifecycle_events.append("app:start")
    try:
        yield {"name": "main-pool"}
    finally:
        _lifecycle_events.append("app:stop")


@Provider(scope=Scope.REQUEST)
async def provide_uow() -> AsyncIterator[RequestUnitOfWork]:
    global _uow_counter
    _uow_counter += 1
    uow = RequestUnitOfWork(_uow_counter)
    _lifecycle_events.append(f"uow:open:{uow.seq}")
    try:
        yield uow
    finally:
        uow.closed = True
        _lifecycle_events.append(f"uow:close:{uow.seq}")


@Service(scope=Scope.REQUEST, provides=GreetingRepo)
class LiveGreetingRepo:
    def __init__(self, uow: Inject[RequestUnitOfWork], config: Inject[ShetabConfig]) -> None:
        self.uow = uow
        self.config = config

    def greet(self, name: str) -> str:
        return f"[{self.config.app_name}#{self.uow.seq}] Hello, {name}"


@Service(scope=Scope.TRANSIENT)
class RequestStamp:
    _seq = 0

    def __init__(self) -> None:
        type(self)._seq += 1
        self.id = type(self)._seq


@Controller("/greet")
class GreetController:
    def __init__(self, repo: Inject[GreetingRepo], uow: Inject[RequestUnitOfWork]) -> None:
        self.repo = repo
        self.uow = uow

    @GET("/{name}")
    async def say_hello(
        self,
        name: str,
        stamp_a: Inject[RequestStamp],
        stamp_b: Inject[RequestStamp],
        pool: Inject[dict[str, str]],
    ) -> dict[str, object]:
        await asyncio.sleep(0.01)
        return {
            "greeting": self.repo.greet(name),
            "uow_seq": self.uow.seq,
            "same_uow_in_repo": isinstance(self.repo, LiveGreetingRepo)
            and self.repo.uow is self.uow,
            "transient_distinct": stamp_a is not stamp_b,
            "pool": pool["name"],
        }


@GET("/crash")
async def crash_with_uow(uow: Inject[RequestUnitOfWork]) -> dict[str, int]:
    del uow
    raise RuntimeError("boom inside handler")


class FakeGreetingRepo:
    def greet(self, name: str) -> str:
        return f"[FAKE] Hi, {name}"


class ProbeOut(BaseModel):
    message: str


async def test_in_memory_di_scopes_concurrency_teardown_and_overrides() -> None:
    global _uow_counter
    _uow_counter = 0
    _lifecycle_events.clear()

    app = Shetab(
        config=ShetabConfig(app_name="ShetabDI"),
        controllers=[GreetController],
        routes=[crash_with_uow],
        services=[LiveGreetingRepo, RequestStamp],
        providers=[provide_app_pool, provide_uow],
        auto_discover=False,
    )

    async with app:
        assert _lifecycle_events == ["app:start"]
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            responses = await asyncio.gather(*(client.get(f"/greet/user{idx}") for idx in range(5)))
            crash_resp = await client.get("/crash")

            with app.override(GreetingRepo, FakeGreetingRepo):
                override_resp = await client.get("/greet/ada")

    # Application pool started once and stopped once at shutdown.
    assert _lifecycle_events[0] == "app:start"
    assert _lifecycle_events[-1] == "app:stop"

    # All 5 concurrent requests saw distinct UOWs, same UOW inside repo & controller,
    # distinct TRANSIENT stamps, and every UOW closed.
    seen_seqs: set[int] = set()
    for idx, resp in enumerate(responses):
        assert resp.status_code == 200
        body = resp.json()
        assert body["same_uow_in_repo"] is True
        assert body["transient_distinct"] is True
        assert body["pool"] == "main-pool"
        seq = body["uow_seq"]
        seen_seqs.add(seq)
        assert body["greeting"] == f"[ShetabDI#{seq}] Hello, user{idx}"
    assert len(seen_seqs) == 5

    # Crash route still triggered UOW teardown.
    assert crash_resp.status_code == 500
    assert "uow:close:6" in _lifecycle_events

    # Override worked cleanly inside `with app.override(...)`.
    assert override_resp.status_code == 200
    assert override_resp.json()["greeting"] == "[FAKE] Hi, ada"


async def test_aot_build_with_di_generates_portable_app_and_serves_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "aot_di_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "app_mod.py").write_text(
        """from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from pydantic import BaseModel

from shetabpy import GET, Controller, Inject, Provider, Scope, Service, ShetabConfig


class OutModel(BaseModel):
    text: str
    closed_before_return: bool


class Session:
    def __init__(self) -> None:
        self.closed = False


class Greeter(Protocol):
    def hello(self) -> str: ...


@Provider(scope=Scope.REQUEST)
async def provide_session() -> AsyncIterator[Session]:
    sess = Session()
    try:
        yield sess
    finally:
        sess.closed = True


@Service(scope=Scope.APPLICATION, provides=Greeter)
class ConfigGreeter:
    def __init__(self, config: Inject[ShetabConfig]) -> None:
        self.app_name = config.app_name

    def hello(self) -> str:
        return f"hi from {self.app_name}"


@Controller("/api")
class ApiController:
    def __init__(self, greeter: Inject[Greeter]) -> None:
        self.greeter = greeter

    @GET("/hello")
    async def hello(self, sess: Inject[Session]) -> OutModel:
        return OutModel(text=self.greeter.hello(), closed_before_return=sess.closed)
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    cfg = ShetabConfig(app_name="AotDIApp")
    registry, di_graph = build_application_components(scan=[pkg_name], config=cfg)
    build_res = build_compiled_artifacts(registry, output_dir=Path(".shetab"), di_graph=di_graph)

    compiled_text = build_res.compiled_app_path.read_text(encoding="utf-8")
    manifest_text = build_res.manifest_path.read_text(encoding="utf-8")
    abs_path_pattern = re.compile(r"(?:[A-Za-z]:[/\\]|/Users/|/home/)")
    assert not abs_path_pattern.search(compiled_text)
    assert not abs_path_pattern.search(manifest_text)

    manifest = json.loads(manifest_text)
    assert manifest["provider_count"] >= 3

    spec = importlib.util.spec_from_file_location(
        "generated_di_compiled_app",
        build_res.compiled_app_path,
    )
    assert spec is not None
    assert spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)

    compiled_app = compiled_mod.create_compiled_app(cfg)
    assert isinstance(compiled_app, Shetab)

    async with compiled_app:
        transport = httpx.ASGITransport(app=compiled_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/api/hello")

    assert resp.status_code == 200
    assert resp.json() == {"text": "hi from AotDIApp", "closed_before_return": False}


async def test_aot_inlined_di_graph_scopes_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "aot_inline_di_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "app_mod.py").write_text(
        """from __future__ import annotations

from shetabpy import GET, Inject, Provider, Scope, Service, ShetabConfig


@Service(scope=Scope.APPLICATION)
class AppBanner:
    def __init__(self, config: Inject[ShetabConfig]) -> None:
        self.app_name = config.app_name


@Service(scope=Scope.REQUEST)
class RequestTrace:
    _seq = 0

    def __init__(self) -> None:
        type(self)._seq += 1
        self.seq = type(self)._seq


@Service(scope=Scope.REQUEST)
class AuditHelper:
    def __init__(self, trace: Inject[RequestTrace], banner: Inject[AppBanner]) -> None:
        self.trace = trace
        self.banner = banner


@Provider(scope=Scope.TRANSIENT)
def build_nonce() -> str:
    return "live-nonce"


@GET("/inlined")
async def inlined_route(
    trace: Inject[RequestTrace],
    helper: Inject[AuditHelper],
    nonce_a: Inject[str],
    nonce_b: Inject[str],
) -> dict[str, object]:
    return {
        "app": helper.banner.app_name,
        "shared_req": trace is helper.trace,
        "trace_seq": trace.seq,
        "nonces": [nonce_a, nonce_b],
    }
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == pkg_name or name.startswith(f"{pkg_name}."):
            del sys.modules[name]

    cfg = ShetabConfig(app_name="InlinedDI")
    registry, di_graph = build_application_components(scan=[pkg_name], config=cfg)
    build_res = build_compiled_artifacts(registry, output_dir=Path(".shetab"), di_graph=di_graph)
    compiled_text = build_res.compiled_app_path.read_text(encoding="utf-8")

    # Fast path must inline get_singleton + direct construction without RequestScope allocation.
    assert "if not container.has_overrides:" in compiled_text
    assert "container.get_singleton(" in compiled_text

    spec = importlib.util.spec_from_file_location(
        "generated_inline_di_app",
        build_res.compiled_app_path,
    )
    assert spec is not None
    assert spec.loader is not None
    compiled_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiled_mod)

    compiled_app = compiled_mod.create_compiled_app(cfg)
    assert isinstance(compiled_app, Shetab)

    async with compiled_app:
        transport = httpx.ASGITransport(app=compiled_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.get("/inlined")
            r2 = await client.get("/inlined")
            with compiled_app.override(str, "overridden-nonce"):
                r_ov = await client.get("/inlined")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r_ov.status_code == 200

    b1 = r1.json()
    b2 = r2.json()
    b_ov = r_ov.json()
    assert b1["app"] == "InlinedDI"
    assert b1["shared_req"] is True
    assert b1["nonces"] == ["live-nonce", "live-nonce"]
    assert b2["trace_seq"] == b1["trace_seq"] + 1
    assert b_ov["nonces"] == ["overridden-nonce", "overridden-nonce"]
