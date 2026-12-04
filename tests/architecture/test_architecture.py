"""Architecture tests enforcing instance isolation and clean module boundaries."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import httpx
import pytest

from shetabpy import GET, HTTPScope, Inject, Scope, Service, Shetab, ShetabConfig
from shetabpy.core import compiler, discovery
from shetabpy.core.asgi import Send


async def test_multiple_app_instances_have_no_shared_mutable_state() -> None:
    app_a = Shetab(config=ShetabConfig(app_name="AppA"))
    app_b = Shetab(config=ShetabConfig(app_name="AppB"))

    app_a.state.set("db", "pool_a")
    assert app_b.state.contains("db") is False

    started: list[str] = []
    app_a.on_startup(lambda: started.append("a"))

    @app_a.exception_handler(ValueError)
    async def handle_value_error(scope: HTTPScope, exc: ValueError, send: Send) -> None:
        del scope, exc, send

    await app_b.startup()
    assert started == []
    assert app_b.lifecycle.state == "running"
    assert app_a.lifecycle.state == "created"
    assert app_b.config.app_name == "AppB"

    await app_a.startup()
    assert started == ["a"]
    await app_a.shutdown()
    await app_b.shutdown()


def test_no_circular_module_imports_in_shetabpy() -> None:
    src_root = Path(__file__).resolve().parents[2] / "src" / "shetabpy"
    py_files = sorted(src_root.rglob("*.py"))
    assert py_files

    graph: dict[str, set[str]] = {}
    for file_path in py_files:
        rel = file_path.relative_to(src_root.parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        module_name = ".".join(parts)

        # Ensure every module can be imported cleanly on its own.
        importlib.import_module(module_name)

        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("shetabpy"):
                        deps.add(alias.name)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module is not None
                and node.module.startswith("shetabpy")
            ):
                deps.add(node.module)
        graph[module_name] = deps

    # DFS cycle detection over static intra-package imports.
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(mod: str) -> None:
        if mod in visited:
            return
        if mod in visiting:
            raise AssertionError(f"Circular dependency detected involving {mod}")
        visiting.add(mod)
        for dep in graph.get(mod, ()):
            visit(dep)
        visiting.remove(mod)
        visited.add(mod)

    for module in graph:
        visit(module)


async def test_no_route_discovery_or_recompilation_during_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @GET("/fast")
    async def fast_route() -> dict[str, bool]:
        return {"fast": True}

    app = Shetab(routes=[fast_route], auto_discover=False)

    def forbidden(*args: object, **kwargs: object) -> object:
        del args, kwargs
        raise AssertionError("Discovery/compilation must never run during HTTP requests.")

    monkeypatch.setattr(discovery, "discover_from_modules", forbidden)
    monkeypatch.setattr(discovery, "discover_caller_module", forbidden)
    monkeypatch.setattr(compiler, "build_registry", forbidden)
    monkeypatch.setattr(compiler, "compile_registry", forbidden)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/fast")

    assert response.status_code == 200
    assert response.json() == {"fast": True}


@Service(scope=Scope.APPLICATION)
class _IsolatedGreetingSvc:
    def value(self) -> str:
        return "real"


class _FakeIsolatedGreetingSvc:
    def value(self) -> str:
        return "fake-a"


async def test_di_overrides_and_containers_are_isolated_per_app_instance() -> None:
    @GET("/svc")
    async def endpoint(svc: Inject[_IsolatedGreetingSvc]) -> dict[str, str]:
        return {"val": svc.value()}

    app_a = Shetab(routes=[endpoint], services=[_IsolatedGreetingSvc], auto_discover=False)
    app_b = Shetab(routes=[endpoint], services=[_IsolatedGreetingSvc], auto_discover=False)

    app_a.override(_IsolatedGreetingSvc, _FakeIsolatedGreetingSvc)

    async with app_a, app_b:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_a),
            base_url="http://testserver",
        ) as client_a:
            resp_a = await client_a.get("/svc")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_b),
            base_url="http://testserver",
        ) as client_b:
            resp_b = await client_b.get("/svc")

    assert resp_a.json() == {"val": "fake-a"}
    assert resp_b.json() == {"val": "real"}


async def test_middleware_pipeline_is_precomputed_not_rebuilt_per_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @GET("/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    app = Shetab(routes=[ping], auto_discover=False)

    def forbidden_rebuild() -> object:
        raise AssertionError("Middleware pipeline must not be rebuilt during requests.")

    monkeypatch.setattr(app, "_build_pipeline", forbidden_rebuild)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/ping")

    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
