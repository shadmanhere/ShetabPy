"""Build-time template discovery, reference validation, and AOT precompilation."""

from __future__ import annotations

import ast
import inspect
import os
import textwrap
from collections.abc import Sequence
from pathlib import Path

from shetabpy.core.metadata import RouteDefinition
from shetabpy.exceptions import CompilationError
from shetabpy.rendering.templates.engine import TemplateConfig, import_jinja2

TEMPLATE_EXTENSIONS: frozenset[str] = frozenset(
    {".html", ".htm", ".jinja", ".jinja2", ".j2", ".xml", ".txt"}
)


def discover_templates(directories: Sequence[str]) -> tuple[str, ...]:
    """Discover all templates under *directories* as deterministic relative POSIX names."""
    found: set[str] = set()
    for raw_dir in directories:
        root = Path(raw_dir)
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fpath = Path(dirpath) / fname
                if fpath.suffix.lower() in TEMPLATE_EXTENSIONS or not fpath.suffix:
                    found.add(fpath.relative_to(root).as_posix())
    return tuple(sorted(found))


def extract_static_template_references(
    routes: Sequence[RouteDefinition],
) -> tuple[tuple[RouteDefinition, str], ...]:
    """Extract literal `Template("...")` names referenced by route handlers."""
    refs: list[tuple[RouteDefinition, str]] = []
    for route_def in routes:
        if route_def.render_mode not in ("template", "ssg"):
            continue
        try:
            source = textwrap.dedent(inspect.getsource(route_def.handler))
            tree = ast.parse(source)
        except (OSError, TypeError, SyntaxError):
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            func_name = (
                func.id
                if isinstance(func, ast.Name)
                else func.attr
                if isinstance(func, ast.Attribute)
                else None
            )
            if func_name != "Template":
                continue

            tpl_name: str | None = None
            if (
                node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                tpl_name = node.args[0].value
            else:
                for kw in node.keywords:
                    if (
                        kw.arg == "name"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        tpl_name = kw.value.value
                        break

            if tpl_name is not None:
                refs.append((route_def, tpl_name))
    return tuple(refs)


def validate_template_references(
    routes: Sequence[RouteDefinition],
    config: TemplateConfig,
) -> tuple[str, ...]:
    """Discover templates and verify all statically referenced templates exist."""
    discovered = discover_templates(config.directories)
    discovered_set = set(discovered)
    refs = extract_static_template_references(routes)
    for route_def, tpl_name in refs:
        normalized = tpl_name.lstrip("/")
        if normalized not in discovered_set and tpl_name not in discovered_set:
            dirs_display = ", ".join(config.directories)
            raise CompilationError(
                f"Route {route_def.method} {route_def.normalized_path!r} references missing "
                f"template {tpl_name!r} (searched directories: {dirs_display})."
            )
    return discovered


def precompile_templates(
    config: TemplateConfig,
    output_dir: Path,
) -> tuple[str, ...]:
    """Compile all templates under *config.directories* into *output_dir* Python modules."""
    import_jinja2()
    import jinja2

    discovered = discover_templates(config.directories)
    output_dir.mkdir(parents=True, exist_ok=True)
    for existing in output_dir.glob("tmpl_*.py"):
        existing.unlink()

    if not discovered:
        return ()

    autoescape_setting = (
        jinja2.select_autoescape(default_for_string=True, default=True)
        if config.autoescape
        else False
    )
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(list(config.directories)),
        autoescape=autoescape_setting,
        undefined=jinja2.StrictUndefined if config.strict_undefined else jinja2.Undefined,
    )
    try:
        env.compile_templates(
            target=str(output_dir),
            zip=None,
            ignore_errors=False,
        )
    except Exception as exc:
        raise CompilationError(f"Failed to precompile Jinja2 templates: {exc}") from exc

    return discovered


__all__ = [
    "TEMPLATE_EXTENSIONS",
    "discover_templates",
    "extract_static_template_references",
    "precompile_templates",
    "validate_template_references",
]
