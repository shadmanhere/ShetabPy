"""Reproducible in-process ASGI performance benchmarks for ShetabPy.

Measures:
- Compilation & startup time
- Throughput (req/s), median, P95, and P99 latency for:
  1. Static GET JSON (`/static`)
  2. Parameterized GET + query coercion (`/items/42?verbose=true`)
  3. POST Pydantic JSON validation + serialization (`/submit`)
  4. Dependency Injection route (`/di`: application singleton + request-scoped service)
- Compares minimal raw ASGI baseline, Starlette, FastAPI, ShetabPy (in-memory compiled),
  and ShetabPy (AOT compiled artifact).

Run:
    uv run --group bench python benchmarks/bench_asgi.py --iterations 2000
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import importlib.util
import json
import math
import statistics
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Annotated, Protocol, cast

from pydantic import BaseModel

from shetabpy import GET, POST, Inject, Scope, Service, Shetab
from shetabpy.core.asgi import ASGIEvent, HTTPScope, Receive, Send
from shetabpy.core.compiler import build_application_components, build_compiled_artifacts

ASGIHandler = Callable[[HTTPScope, Receive, Send], Awaitable[None]]


class BenchPayload(BaseModel):
    name: str
    count: int


@Service(scope=Scope.APPLICATION)
class BenchAppConfig:
    def __init__(self) -> None:
        self.app_name = "BenchApp"


@Service(scope=Scope.REQUEST)
class BenchRequestTracker:
    def __init__(self, cfg: Inject[BenchAppConfig]) -> None:
        self.cfg = cfg
        self.kind = "request-scoped"


class BenchResult:
    def __init__(self, label: str, latencies_us: list[float], elapsed_s: float) -> None:
        self.label = label
        self.latencies_us = sorted(latencies_us)
        self.elapsed_s = elapsed_s
        self.iterations = len(latencies_us)

    @property
    def rps(self) -> float:
        return self.iterations / self.elapsed_s if self.elapsed_s > 0 else 0.0

    @property
    def p50_us(self) -> float:
        return statistics.median(self.latencies_us)

    def percentile_us(self, pct: float) -> float:
        idx = min(self.iterations - 1, max(0, math.ceil((pct / 100.0) * self.iterations) - 1))
        return self.latencies_us[idx]


async def _measure_asgi(
    label: str,
    app: ASGIHandler,
    scope: HTTPScope,
    body: bytes,
    iterations: int,
    warmup: int = 150,
) -> BenchResult:
    async def noop_send(message: dict[str, object]) -> None:
        del message

    async def run_once() -> None:
        sent = False

        async def receive() -> ASGIEvent:
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await app(scope, receive, noop_send)

    for _ in range(warmup):
        await run_once()

    latencies_us: list[float] = []
    t_total_start = time.perf_counter()
    for _ in range(iterations):
        t0 = time.perf_counter()
        await run_once()
        latencies_us.append((time.perf_counter() - t0) * 1_000_000.0)
    elapsed_s = time.perf_counter() - t_total_start
    return BenchResult(label, latencies_us, elapsed_s)


def _make_minimal_asgi() -> ASGIHandler:
    app_cfg = BenchAppConfig()

    async def app(scope: HTTPScope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if path == "/static":
            payload = b'{"ok":true}'
        elif path.startswith("/items/"):
            item_id = path.rsplit("/", 1)[-1]
            payload = json.dumps({"id": int(item_id), "verbose": True}).encode()
        elif path == "/submit":
            ev = await receive()
            raw = cast("bytes", ev.get("body", b"{}"))
            parsed = BenchPayload.model_validate_json(raw)
            payload = parsed.model_dump_json().encode()
        elif path == "/di":
            tracker = BenchRequestTracker(app_cfg)
            payload = json.dumps({"app": tracker.cfg.app_name, "kind": tracker.kind}).encode()
        else:
            payload = b"{}"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload, "more_body": False})

    return app


class _StarletteRequest(Protocol):
    @property
    def path_params(self) -> Mapping[str, object]: ...
    @property
    def query_params(self) -> Mapping[str, str]: ...
    async def body(self) -> bytes: ...


class _FastAPIApp(Protocol):
    def get(self, path: str) -> Callable[[Callable[..., object]], Callable[..., object]]: ...
    def post(self, path: str) -> Callable[[Callable[..., object]], Callable[..., object]]: ...


def _make_starlette_app() -> ASGIHandler | None:
    if importlib.util.find_spec("starlette") is None:
        return None
    st_apps = importlib.import_module("starlette.applications")
    st_responses = importlib.import_module("starlette.responses")
    st_routing = importlib.import_module("starlette.routing")

    starlette_cls = cast("Callable[..., ASGIHandler]", st_apps.Starlette)
    json_resp_cls = cast("Callable[..., object]", st_responses.JSONResponse)
    raw_resp_cls = cast("Callable[..., object]", st_responses.Response)
    route_cls = cast("Callable[..., object]", st_routing.Route)
    app_cfg = BenchAppConfig()

    async def static_ep(request: _StarletteRequest) -> object:
        del request
        return json_resp_cls({"ok": True})

    async def param_ep(request: _StarletteRequest) -> object:
        verbose = request.query_params.get("verbose", "false").lower() in {"1", "true", "yes"}
        return json_resp_cls({"id": int(str(request.path_params["item_id"])), "verbose": verbose})

    async def post_ep(request: _StarletteRequest) -> object:
        raw = await request.body()
        parsed = BenchPayload.model_validate_json(raw)
        return raw_resp_cls(content=parsed.model_dump_json(), media_type="application/json")

    async def di_ep(request: _StarletteRequest) -> object:
        del request
        tracker = BenchRequestTracker(app_cfg)
        return json_resp_cls({"app": tracker.cfg.app_name, "kind": tracker.kind})

    return starlette_cls(
        routes=[
            route_cls("/static", static_ep, methods=["GET"]),
            route_cls("/items/{item_id:int}", param_ep, methods=["GET"]),
            route_cls("/submit", post_ep, methods=["POST"]),
            route_cls("/di", di_ep, methods=["GET"]),
        ]
    )


def _make_fastapi_app() -> ASGIHandler | None:
    if importlib.util.find_spec("fastapi") is None:
        return None
    fastapi_mod = importlib.import_module("fastapi")
    fastapi_cls = cast("Callable[[], _FastAPIApp]", fastapi_mod.FastAPI)
    depends_fn = cast("Callable[[Callable[..., object]], object]", fastapi_mod.Depends)

    app = fastapi_cls()
    app_cfg = BenchAppConfig()

    def provide_cfg() -> BenchAppConfig:
        return app_cfg

    def provide_tracker(
        cfg: Annotated[BenchAppConfig, depends_fn(provide_cfg)],
    ) -> BenchRequestTracker:
        return BenchRequestTracker(cfg)

    @app.get("/static")
    async def static_ep() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/items/{item_id}")
    async def param_ep(item_id: int, verbose: bool = False) -> dict[str, object]:
        return {"id": item_id, "verbose": verbose}

    @app.post("/submit")
    async def post_ep(data: BenchPayload) -> BenchPayload:
        return data

    @app.get("/di")
    async def di_ep(
        tracker: Annotated[BenchRequestTracker, depends_fn(provide_tracker)],
    ) -> dict[str, str]:
        return {"app": tracker.cfg.app_name, "kind": tracker.kind}

    return cast("ASGIHandler", app)


def _make_shetab_in_memory() -> tuple[Shetab, float]:
    @GET("/static")
    async def static_ep() -> dict[str, bool]:
        return {"ok": True}

    @GET("/items/{item_id}")
    async def param_ep(item_id: int, verbose: bool = False) -> dict[str, object]:
        return {"id": item_id, "verbose": verbose}

    @POST("/submit")
    async def post_ep(data: BenchPayload) -> BenchPayload:
        return data

    @GET("/di")
    async def di_ep(tracker: Inject[BenchRequestTracker]) -> dict[str, str]:
        return {"app": tracker.cfg.app_name, "kind": tracker.kind}

    t0 = time.perf_counter()
    app = Shetab(
        routes=[static_ep, param_ep, post_ep, di_ep],
        services=[BenchAppConfig, BenchRequestTracker],
        auto_discover=False,
    )
    compile_ms = (time.perf_counter() - t0) * 1000.0
    return (app, compile_ms)


def _make_shetab_aot(tmp_dir: Path) -> tuple[Shetab, float]:
    pkg_dir = tmp_dir / "bench_aot_pkg"
    pkg_dir.mkdir(exist_ok=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "routes.py").write_text(
        """from __future__ import annotations

from pydantic import BaseModel

from shetabpy import GET, POST, Inject, Scope, Service


class BenchPayload(BaseModel):
    name: str
    count: int


@Service(scope=Scope.APPLICATION)
class BenchAppConfig:
    def __init__(self) -> None:
        self.app_name = "BenchApp"


@Service(scope=Scope.REQUEST)
class BenchRequestTracker:
    def __init__(self, cfg: Inject[BenchAppConfig]) -> None:
        self.cfg = cfg
        self.kind = "request-scoped"


@GET("/static")
async def static_ep() -> dict[str, bool]:
    return {"ok": True}


@GET("/items/{item_id}")
async def param_ep(item_id: int, verbose: bool = False) -> dict[str, object]:
    return {"id": item_id, "verbose": verbose}


@POST("/submit")
async def post_ep(data: BenchPayload) -> BenchPayload:
    return data


@GET("/di")
async def di_ep(tracker: Inject[BenchRequestTracker]) -> dict[str, str]:
    return {"app": tracker.cfg.app_name, "kind": tracker.kind}
""",
        encoding="utf-8",
    )

    if str(tmp_dir) not in sys.path:
        sys.path.insert(0, str(tmp_dir))

    t0 = time.perf_counter()
    registry, di_graph = build_application_components(scan=["bench_aot_pkg"])
    artifacts = build_compiled_artifacts(
        registry,
        output_dir=tmp_dir / ".shetab",
        di_graph=di_graph,
    )
    compile_ms = (time.perf_counter() - t0) * 1000.0

    spec = importlib.util.spec_from_file_location("bench_compiled_app", artifacts.compiled_app_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return (cast("Shetab", mod.app), compile_ms)


async def run_benchmarks(iterations: int) -> None:
    static_scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/static",
        "query_string": b"",
        "headers": (),
    }
    param_scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/items/42",
        "query_string": b"verbose=true",
        "headers": (),
    }
    post_scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/submit",
        "query_string": b"",
        "headers": (
            (b"content-type", b"application/json"),
            (b"content-length", b"27"),
        ),
    }
    di_scope: HTTPScope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/di",
        "query_string": b"",
        "headers": (),
    }
    post_body = b'{"name":"widget","count":5}'

    minimal_app = _make_minimal_asgi()
    starlette_app = _make_starlette_app()
    fastapi_app = _make_fastapi_app()
    shetab_mem, mem_compile_ms = _make_shetab_in_memory()

    with tempfile.TemporaryDirectory() as tmp:
        shetab_aot, aot_compile_ms = _make_shetab_aot(Path(tmp))

        async with AsyncExitStack() as stack:
            await stack.enter_async_context(shetab_mem)
            await stack.enter_async_context(shetab_aot)

            targets: list[tuple[str, ASGIHandler]] = [("minimal-asgi", minimal_app)]
            if starlette_app is not None:
                targets.append(("starlette", starlette_app))
            else:
                print("[skip] starlette not installed in current environment")
            if fastapi_app is not None:
                targets.append(("fastapi", fastapi_app))
            else:
                print("[skip] fastapi not installed in current environment")
            targets.append(("shetabpy-inmem", cast("ASGIHandler", shetab_mem)))
            targets.append(("shetabpy-aot", cast("ASGIHandler", shetab_aot)))

            print(
                f"\nCompilation timings: in-memory={mem_compile_ms:.2f}ms | "
                f"aot-build={aot_compile_ms:.2f}ms"
            )
            print(
                f"Running {iterations} iterations per scenario "
                "(in-process ASGI, single worker, persistent mode):\n"
            )
            header = (
                f"{'SCENARIO':<14} {'TARGET':<16} {'REQ/S':>10} "
                f"{'P50 (us)':>10} {'P95 (us)':>10} {'P99 (us)':>10}"
            )
            print(header)
            print("-" * len(header))

            scenarios: list[tuple[str, HTTPScope, bytes]] = [
                ("GET /static", static_scope, b""),
                ("GET /items/42", param_scope, b""),
                ("POST /submit", post_scope, post_body),
                ("GET /di", di_scope, b""),
            ]

            for sc_name, sc_scope, sc_body in scenarios:
                for target_name, handler in targets:
                    res = await _measure_asgi(target_name, handler, sc_scope, sc_body, iterations)
                    print(
                        f"{sc_name:<14} {target_name:<16} {res.rps:>10.1f} "
                        f"{res.p50_us:>10.1f} {res.percentile_us(95):>10.1f} "
                        f"{res.percentile_us(99):>10.1f}"
                    )


def main() -> int:
    parser = argparse.ArgumentParser(description="ShetabPy ASGI in-process benchmark runner.")
    parser.add_argument("--iterations", type=int, default=2000, help="Iterations per scenario.")
    args = parser.parse_args()
    asyncio.run(run_benchmarks(int(args.iterations)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
