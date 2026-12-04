"""Architecture tests enforcing instance isolation and clean module boundaries."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

from shetabpy import HTTPScope, Shetab, ShetabConfig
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
