"""ShetabPy CLI (`shetabpy`) entrypoint for build, check, and route inspection."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from shetabpy.config import ShetabConfig
from shetabpy.core.compiler import (
    build_application_components,
    build_compiled_artifacts,
    build_registry,
)
from shetabpy.core.discovery import load_pyproject_scan_config
from shetabpy.core.metadata import RouteDefinition
from shetabpy.exceptions import ShetabError
from shetabpy.typescript import render_openapi_json, render_typescript_definitions


def _ensure_cwd_on_sys_path() -> None:
    cwd_str = str(Path.cwd())
    if cwd_str not in sys.path:
        sys.path.insert(0, cwd_str)


def _resolve_scan_and_output(
    scan_args: Sequence[str] | None,
    output_arg: str | None = None,
) -> tuple[tuple[str, ...], Path]:
    pyproject_scan, pyproject_output = load_pyproject_scan_config()
    scan_modules = tuple(scan_args) if scan_args else pyproject_scan
    if not scan_modules:
        raise ShetabError(
            "No modules specified to scan. Pass --scan <module> or configure "
            "[tool.shetabpy].scan in pyproject.toml."
        )

    raw_output = output_arg if output_arg is not None else pyproject_output
    output_path = Path(raw_output)
    if output_path.is_absolute():
        raise ShetabError("Output directory must be a project-relative path, not absolute.")
    return (scan_modules, output_path)


def _format_routes_table(routes: tuple[RouteDefinition, ...]) -> str:
    if not routes:
        return "No routes registered."

    headers = ("METHOD", "PATH", "NAME", "STATUS", "MODE", "HANDLER")
    rows = [
        (
            r.method,
            r.normalized_path,
            r.name,
            str(r.status_code),
            "async" if r.is_async else "sync",
            f"{r.handler_module}:{r.handler_qualname}",
        )
        for r in routes
    ]
    widths = [
        max(len(headers[idx]), *(len(row[idx]) for row in rows)) for idx in range(len(headers))
    ]
    lines = [
        "  ".join(headers[idx].ljust(widths[idx]) for idx in range(len(headers))),
        "  ".join("-" * widths[idx] for idx in range(len(headers))),
    ]
    for row in rows:
        lines.append("  ".join(row[idx].ljust(widths[idx]) for idx in range(len(headers))))
    return "\n".join(lines)


def _cmd_build(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    output_arg: str | None = getattr(args, "output", None)
    scan_modules, output_dir = _resolve_scan_and_output(scan_arg, output_arg)

    config = ShetabConfig()
    registry, di_graph = build_application_components(scan=scan_modules, config=config)
    result = build_compiled_artifacts(
        registry,
        output_dir=output_dir,
        di_graph=di_graph,
        max_body_bytes=config.max_request_body_bytes,
    )
    print(
        f"Built {result.route_count} route(s): "
        f"{result.compiled_app_path.as_posix()}, "
        f"{result.manifest_path.as_posix()}, "
        f"{result.types_path.as_posix()}, "
        f"{result.openapi_path.as_posix()}"
    )
    return 0


def _cmd_check(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    scan_modules, _ = _resolve_scan_and_output(scan_arg)

    registry, di_graph = build_application_components(scan=scan_modules)
    print(
        f"Check passed: {len(registry.routes)} route(s) and "
        f"{len(di_graph.providers)} provider(s) validated across {len(scan_modules)} target(s)."
    )
    return 0


def _cmd_routes(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    as_json = bool(getattr(args, "json", False))
    scan_modules, _ = _resolve_scan_and_output(scan_arg)

    registry = build_registry(scan=scan_modules)
    if as_json:
        payload = [
            {
                "method": r.method,
                "path": r.normalized_path,
                "name": r.name,
                "status_code": r.status_code,
                "async": r.is_async,
                "tags": list(r.tags),
                "handler": f"{r.handler_module}:{r.handler_qualname}",
            }
            for r in registry.routes
        ]
        print(json.dumps(payload, indent=2))
    else:
        print(_format_routes_table(registry.routes))
    return 0


def _cmd_generate_types(args: argparse.Namespace) -> int:
    _ensure_cwd_on_sys_path()
    scan_arg: list[str] | None = getattr(args, "scan", None)
    output_arg: str | None = getattr(args, "output", None)
    openapi_arg: str | None = getattr(args, "openapi", None)
    no_openapi = bool(getattr(args, "no_openapi", False))

    scan_modules, default_dir = _resolve_scan_and_output(scan_arg)
    types_path = Path(output_arg) if output_arg is not None else default_dir / "types.ts"
    if types_path.is_absolute():
        raise ShetabError("TypeScript output path must be a project-relative path, not absolute.")

    openapi_path = Path(openapi_arg) if openapi_arg is not None else default_dir / "openapi.json"
    if not no_openapi and openapi_path.is_absolute():
        raise ShetabError("OpenAPI output path must be a project-relative path, not absolute.")

    registry = build_registry(scan=scan_modules)
    types_path.parent.mkdir(parents=True, exist_ok=True)
    types_path.write_text(render_typescript_definitions(registry), encoding="utf-8")

    generated = [types_path.as_posix()]
    if not no_openapi:
        openapi_path.parent.mkdir(parents=True, exist_ok=True)
        openapi_path.write_text(render_openapi_json(registry), encoding="utf-8")
        generated.append(openapi_path.as_posix())

    print(f"Generated {len(registry.routes)} route contract(s): {', '.join(generated)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the root ArgumentParser for the `shetabpy` CLI."""
    parser = argparse.ArgumentParser(
        prog="shetabpy",
        description="ShetabPy AOT compiler and developer CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser_cmd = subparsers.add_parser(
        "build",
        help="Compile routes and emit AOT artifacts (.shetab/compiled_app.py).",
    )
    build_parser_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    build_parser_cmd.add_argument(
        "--output",
        default=None,
        help="Relative output directory for AOT build artifacts (default: .shetab).",
    )
    build_parser_cmd.set_defaults(func=_cmd_build)

    check_parser_cmd = subparsers.add_parser(
        "check",
        help="Validate routes, signatures, and duplicate conflicts without writing files.",
    )
    check_parser_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    check_parser_cmd.set_defaults(func=_cmd_check)

    routes_parser_cmd = subparsers.add_parser(
        "routes",
        help="Inspect discovered and compiled routes.",
    )
    routes_parser_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    routes_parser_cmd.add_argument(
        "--json",
        action="store_true",
        help="Print compiled route metadata as JSON.",
    )
    routes_parser_cmd.set_defaults(func=_cmd_routes)

    generate_parser = subparsers.add_parser(
        "generate",
        help="Generate static application artifacts.",
    )
    generate_subparsers = generate_parser.add_subparsers(dest="generate_target", required=True)
    gen_types_cmd = generate_subparsers.add_parser(
        "types",
        help="Generate TypeScript definitions and static OpenAPI JSON.",
    )
    gen_types_cmd.add_argument(
        "--scan",
        action="append",
        help="Module or package name to scan (repeatable).",
    )
    gen_types_cmd.add_argument(
        "--output",
        default=None,
        help="Relative output file path for TypeScript definitions (default: .shetab/types.ts).",
    )
    gen_types_cmd.add_argument(
        "--openapi",
        default=None,
        help="Relative output file path for OpenAPI JSON (default: .shetab/openapi.json).",
    )
    gen_types_cmd.add_argument(
        "--no-openapi",
        action="store_true",
        help="Skip emitting OpenAPI JSON.",
    )
    gen_types_cmd.set_defaults(func=_cmd_generate_types)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the `shetabpy` CLI and return a process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    handler = args.func
    try:
        return int(handler(args))
    except ShetabError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
