"""Reproducible in-process multi-mode rendering benchmarks for ShetabPy.

Measures AOT-compiled request throughput (req/s), P50/P95/P99 latency (us), and
steady-state Python heap peak allocation (`tracemalloc`, KiB) across all rendering modes:

  1. JSON API baseline (`/api/json`)
  2. Native Python HTML (`render="python"`, `SafeHTML` / `html_format`) (`/python-html`)
  3. Precompiled Jinja2 Template (`render="template"`, `ModuleLoader`) (`/template`)
  4. Static Site Generation (`render="ssg"`, O(1) static HTML dispatch) (`/ssg`)
  5. React SSR via persistent Vite + Node worker pool (`render="react"`) (`/react-ssr`)

Run:
    uv run python benchmarks/bench_rendering.py --iterations 500
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from shetabpy import Shetab
from shetabpy.core.asgi import ASGIEvent, HTTPScope, Receive, Send
from shetabpy.core.compiler import build_application_bundle, build_compiled_artifacts
from shetabpy.deployment.adapters import load_compiled_app_from_path
from shetabpy.rendering.react.types import ReactConfig
from shetabpy.rendering.templates.engine import TemplateConfig

ASGIHandler = Callable[[HTTPScope, Receive, Send], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class RenderingBenchResult:
    """Latency, throughput, and traced memory metrics for one rendering mode."""

    mode: str
    route: str
    latencies_us: tuple[float, ...]
    elapsed_s: float
    peak_kib: float

    @property
    def iterations(self) -> int:
        return len(self.latencies_us)

    @property
    def rps(self) -> float:
        return self.iterations / self.elapsed_s if self.elapsed_s > 0 else 0.0

    @property
    def p50_us(self) -> float:
        return statistics.median(self.latencies_us)

    def percentile_us(self, pct: float) -> float:
        idx = min(
            self.iterations - 1,
            max(0, math.ceil((pct / 100.0) * self.iterations) - 1),
        )
        return self.latencies_us[idx]


def _make_scope(path: str) -> HTTPScope:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"bench.local")],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 80),
    }


def _link_example_node_modules(repo_root: Path, dst_dir: Path) -> bool:
    src_nm = repo_root / "examples" / "multi_mode_app" / "node_modules"
    if not (src_nm / "vite" / "bin" / "vite.js").is_file():
        return False
    dst_nm = dst_dir / "node_modules"
    if dst_nm.exists():
        return True
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(dst_nm), str(src_nm)],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0
    dst_nm.symlink_to(src_nm, target_is_directory=True)
    return True


def _write_bench_workspace(work_dir: Path, *, include_react: bool) -> None:
    (work_dir / "bench_routes.py").write_text(
        """from __future__ import annotations

from shetabpy import GET, HTML, React, SafeHTML, Template, html_format


@GET("/api/json")
async def json_baseline() -> dict[str, object]:
    return {"mode": "json", "items": ["alpha", "beta", "gamma"]}


@GET("/python-html", render="python")
async def python_html_route(visitor: str = "Developer") -> SafeHTML:
    return html_format(
        "<!DOCTYPE html><html><head><title>Python HTML</title></head>"
        "<body><h1>Hello {visitor}</h1><ul><li>alpha</li><li>beta</li><li>gamma</li></ul>"
        "</body></html>",
        visitor=visitor,
    )


@GET("/template", render="template")
async def template_route() -> Template:
    return Template(
        "page.html",
        {"title": "Jinja2 Template", "visitor": "Developer", "items": ["alpha", "beta", "gamma"]},
    )


@GET("/ssg", render="ssg")
async def ssg_route() -> HTML:
    return HTML(
        "<!DOCTYPE html><html><head><title>Static SSG</title></head>"
        "<body><h1>Static SSG Page</h1><ul><li>alpha</li><li>beta</li><li>gamma</li></ul>"
        "</body></html>"
    )
""",
        encoding="utf-8",
    )

    if include_react:
        existing = (work_dir / "bench_routes.py").read_text(encoding="utf-8")
        (work_dir / "bench_routes.py").write_text(
            existing
            + """

@GET("/react-ssr", render="react")
async def react_ssr_route() -> React:
    return React(
        "BenchPage",
        props={"title": "React SSR", "visitor": "Developer", "items": ["alpha", "beta", "gamma"]},
        title="React SSR Benchmark",
    )
""",
            encoding="utf-8",
        )

    templates_dir = work_dir / "templates"
    templates_dir.mkdir(parents=True, exist_ok=True)
    (templates_dir / "page.html").write_text(
        "<!DOCTYPE html><html><head><title>{{ title }}</title></head>"
        "<body><h1>Hello {{ visitor }}</h1>"
        "<ul>{% for item in items %}<li>{{ item }}</li>{% endfor %}</ul>"
        "</body></html>",
        encoding="utf-8",
    )

    if include_react:
        pages_dir = work_dir / "frontend" / "pages"
        pages_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "package.json").write_text(
            '{"name": "shetab-bench-rendering", "private": true, "type": "module"}\n',
            encoding="utf-8",
        )
        (pages_dir / "BenchPage.tsx").write_text(
            """interface BenchPageProps {
  title: string;
  visitor: string;
  items: string[];
}

export default function BenchPage({ title, visitor, items }: BenchPageProps) {
  return (
    <main>
      <h1>{title}</h1>
      <p>Hello {visitor}</p>
      <ul>
        {items.map((item) => (
          <li key={item}>{item}</li>
        ))}
      </ul>
    </main>
  );
}
""",
            encoding="utf-8",
        )


def _setup_compiled_app(
    work_dir: Path,
    repo_root: Path,
) -> tuple[Shetab, float, bool]:
    has_react = _link_example_node_modules(repo_root, work_dir)
    _write_bench_workspace(work_dir, include_react=has_react)

    t0 = time.perf_counter()
    sys.path.insert(0, str(work_dir))
    prev_cwd = Path.cwd()
    try:
        os.chdir(work_dir)
        sys.modules.pop("bench_routes", None)
        bundle = build_application_bundle(scan=["bench_routes"])
        artifacts = build_compiled_artifacts(
            bundle.registry,
            output_dir=Path(".shetab"),
            di_graph=bundle.di_graph,
            templates_config=TemplateConfig(directories=("templates",)),
            react_config=(
                ReactConfig(frontend_dir="frontend", pages_dir="frontend/pages")
                if has_react
                else None
            ),
            build_frontend=has_react,
            build_ssg=True,
        )
        compiled_app = load_compiled_app_from_path(artifacts.compiled_app_path)
    finally:
        os.chdir(prev_cwd)
        if str(work_dir) in sys.path:
            sys.path.remove(str(work_dir))
    build_ms = (time.perf_counter() - t0) * 1000.0
    return (compiled_app, build_ms, has_react)


async def _measure_route(
    mode: str,
    route: str,
    app: ASGIHandler,
    *,
    iterations: int,
    warmup: int,
) -> RenderingBenchResult:
    scope = _make_scope(route)

    async def noop_send(message: dict[str, object]) -> None:
        del message

    async def run_once(*, validate: bool = False) -> None:
        sent = False
        status_codes = [0]

        async def receive() -> ASGIEvent:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def checked_send(message: dict[str, object]) -> None:
            if message.get("type") == "http.response.start":
                raw_status = message.get("status", 0)
                status_codes[0] = raw_status if isinstance(raw_status, int) else 0

        await app(scope, receive, checked_send if validate else noop_send)
        if validate and status_codes[0] != 200:
            raise RuntimeError(f"Expected 200 OK for {route}, got HTTP {status_codes[0]}.")

    for index in range(warmup):
        await run_once(validate=index == 0)

    latencies_us: list[float] = []
    tracemalloc.start()
    try:
        t_start = time.perf_counter()
        for _ in range(iterations):
            t0 = time.perf_counter_ns()
            await run_once()
            latencies_us.append((time.perf_counter_ns() - t0) / 1000.0)
        elapsed_s = time.perf_counter() - t_start
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    return RenderingBenchResult(
        mode=mode,
        route=route,
        latencies_us=tuple(sorted(latencies_us)),
        elapsed_s=elapsed_s,
        peak_kib=peak_bytes / 1024.0,
    )


async def _run_suite(
    app: Shetab,
    work_dir: Path,
    *,
    include_react: bool,
    iterations: int,
    warmup: int,
) -> list[RenderingBenchResult]:
    prev_cwd = Path.cwd()
    os.chdir(work_dir)
    try:
        async with app:
            asgi = cast("ASGIHandler", app)
            cases: list[tuple[str, str]] = [
                ("JSON baseline", "/api/json"),
                ("Native Python HTML", "/python-html"),
                ("Precompiled Jinja2", "/template"),
                ("Static SSG HTML", "/ssg"),
            ]
            if include_react:
                cases.append(("React SSR (Node Pool)", "/react-ssr"))

            results: list[RenderingBenchResult] = []
            for mode, route in cases:
                res = await _measure_route(
                    mode,
                    route,
                    asgi,
                    iterations=iterations,
                    warmup=warmup,
                )
                results.append(res)
            return results
    finally:
        os.chdir(prev_cwd)


def _format_table(results: list[RenderingBenchResult]) -> str:
    header = (
        f"{'Rendering Mode':<24} {'Route':<14} {'Req/s':>10} "
        f"{'P50 (us)':>10} {'P95 (us)':>10} {'P99 (us)':>10} {'Peak KiB':>10}"
    )
    lines = [header, "-" * len(header)]
    for res in results:
        lines.append(
            f"{res.mode:<24} {res.route:<14} {res.rps:>10.1f} "
            f"{res.p50_us:>10.1f} {res.percentile_us(95):>10.1f} "
            f"{res.percentile_us(99):>10.1f} {res.peak_kib:>10.1f}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark ShetabPy multi-mode rendering")
    parser.add_argument("--iterations", type=int, default=500, help="Iterations per route")
    parser.add_argument("--warmup", type=int, default=50, help="Warmup iterations per route")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as raw_tmp:
        work_dir = Path(raw_tmp)
        app, build_ms, has_react = _setup_compiled_app(work_dir, repo_root)
        results = asyncio.run(
            _run_suite(
                app,
                work_dir,
                include_react=has_react,
                iterations=args.iterations,
                warmup=args.warmup,
            )
        )

    print("ShetabPy Multi-Mode Rendering Benchmark")
    print(f"Python: {platform.python_version()} | OS: {platform.system()} {platform.release()}")
    print(
        f"Iterations: {args.iterations} | Warmup: {args.warmup} | "
        f"AOT Build Time (incl. SSG{' + Vite' if has_react else ''}): {build_ms:.1f} ms"
    )
    if not has_react:
        print("Note: React SSR skipped (examples/multi_mode_app/node_modules not present).")
    print()
    print(_format_table(results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
