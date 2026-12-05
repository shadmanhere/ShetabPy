"""Next.js Pages Router-style file-based routing scanner and handler builder."""

from __future__ import annotations

import inspect
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from shetabpy.core.metadata import RouteDefinition
from shetabpy.exceptions import RouteValidationError
from shetabpy.http.request import Request
from shetabpy.rendering.react.types import React
from shetabpy.routing.decorators import GET
from shetabpy.routing.matching import join_paths, normalize_path, structural_path_key

FILE_ROUTE_EXTENSIONS: frozenset[str] = frozenset({".tsx", ".ts", ".jsx", ".js"})
_FILE_ROUTE_MARKER = "__shetab_file_route__"


@dataclass(frozen=True, slots=True)
class FileRoute:
    """Single discovered file-based route mapping a React page to URL paths."""

    component: str
    file_path: str
    shetab_path: str
    react_router_path: str
    param_names: tuple[str, ...] = ()
    is_catchall: bool = False
    is_optional_catchall: bool = False
    layouts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FileRoutingManifest:
    """Discovered pages, nested layouts, and convention error/404 entries."""

    routes: tuple[FileRoute, ...] = ()
    layouts: dict[str, str] | None = None
    not_found_file: str | None = None
    error_file: str | None = None
    special_files: dict[str, str] | None = None

    @property
    def page_components(self) -> dict[str, str]:
        """Return `{component: file_path}` covering all pages, layouts, and error screens."""
        mapping: dict[str, str] = {}
        for route_item in self.routes:
            mapping[route_item.component] = route_item.file_path
        if self.special_files:
            mapping.update(self.special_files)
        return dict(sorted(mapping.items()))


def _parse_segment(
    segment: str,
    *,
    is_last: bool,
    rel_posix: str,
    seen_params: set[str],
) -> tuple[str, str, str | None, bool, bool]:
    """Return `(shetab_seg, rr_seg, param_name, is_catchall, is_optional_catchall)`."""
    if "[" not in segment and "]" not in segment:
        return (segment, segment, None, False, False)

    if segment.startswith("[[...") and segment.endswith("]]"):
        if not is_last:
            raise RouteValidationError(
                f"Optional catch-all segment {segment!r} in {rel_posix!r} "
                "must be the final route segment."
            )
        param_name = segment[5:-2]
        _validate_param_name(param_name, seen_params, rel_posix)
        return (f"{{*{param_name}}}", "*", param_name, True, True)

    if segment.startswith("[...") and segment.endswith("]"):
        if not is_last:
            raise RouteValidationError(
                f"Catch-all segment {segment!r} in {rel_posix!r} must be the final route segment."
            )
        param_name = segment[4:-1]
        _validate_param_name(param_name, seen_params, rel_posix)
        return (f"{{*{param_name}}}", "*", param_name, True, False)

    if segment.startswith("[") and segment.endswith("]"):
        param_name = segment[1:-1]
        if "[" in param_name or "]" in param_name or "." in param_name:
            raise RouteValidationError(
                f"Invalid dynamic route segment {segment!r} in {rel_posix!r}."
            )
        _validate_param_name(param_name, seen_params, rel_posix)
        return (f"{{{param_name}}}", f":{param_name}", param_name, False, False)

    raise RouteValidationError(
        f"Invalid file-route segment {segment!r} in {rel_posix!r}. "
        "Dynamic segments must occupy an entire filename segment (e.g. `[slug]`, `[...slug]`)."
    )


def _validate_param_name(param_name: str, seen_params: set[str], rel_posix: str) -> None:
    if not param_name or not param_name.isidentifier():
        raise RouteValidationError(
            f"Invalid file-route parameter name {param_name!r} in {rel_posix!r}."
        )
    if param_name in seen_params:
        raise RouteValidationError(
            f"Duplicate file-route parameter name {param_name!r} in {rel_posix!r}."
        )
    seen_params.add(param_name)


def _route_sort_key(route_item: FileRoute) -> tuple[int, int, str]:
    if route_item.is_catchall:
        tier = 2
    elif route_item.param_names:
        tier = 1
    else:
        tier = 0
    return (tier, -len(route_item.shetab_path.split("/")), route_item.shetab_path)


def _apply_prefix(route_prefix: str, path: str) -> str:
    if not route_prefix:
        return normalize_path(path) if "{" in path or "*" not in path else path
    if path == "/":
        return normalize_path(route_prefix)
    clean_prefix = normalize_path(route_prefix).rstrip("/")
    return f"{clean_prefix}/{path.lstrip('/')}"


def discover_file_routes(
    pages_dir: str | Path,
    *,
    route_prefix: str = "",
) -> FileRoutingManifest:
    """Scan *pages_dir* using Next.js Pages Router conventions and return a manifest."""
    root = Path(pages_dir)
    if not root.is_dir():
        return FileRoutingManifest(routes=(), layouts={})

    layouts: dict[str, str] = {}
    special_files: dict[str, str] = {}
    page_entries: list[tuple[str, str, list[str], str]] = []
    not_found_file: str | None = None
    error_file: str | None = None

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not d.startswith(".") and not d.startswith("_") and d != "node_modules"
        )
        for fname in sorted(filenames):
            if fname.startswith(".") or fname.endswith(".d.ts"):
                continue
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in FILE_ROUTE_EXTENSIONS:
                continue

            rel_path = fpath.relative_to(root)
            rel_no_ext = rel_path.with_suffix("").as_posix()
            parts = rel_no_ext.split("/")
            leaf = parts[-1]
            folder_key = "/".join(parts[:-1])

            if leaf == "_layout":
                layouts[folder_key] = rel_no_ext
                special_files[rel_no_ext] = fpath.as_posix()
                continue
            if rel_no_ext == "_error":
                error_file = rel_no_ext
                special_files[rel_no_ext] = fpath.as_posix()
                continue
            if leaf.startswith("_"):
                continue
            if rel_no_ext == "404":
                not_found_file = rel_no_ext
                special_files[rel_no_ext] = fpath.as_posix()
                continue

            page_entries.append((rel_no_ext, fpath.as_posix(), parts, folder_key))

    routes: list[FileRoute] = []
    seen_shetab_paths: dict[str, str] = {}

    for component, file_posix, parts, _folder_key in page_entries:
        trimmed = parts[:-1] if parts[-1] == "index" else list(parts)
        raw_parent_dirs = parts[:-1]

        ancestor_layouts: list[str] = []
        if "" in layouts:
            ancestor_layouts.append(layouts[""])
        for depth in range(len(raw_parent_dirs)):
            prefix_dir = "/".join(raw_parent_dirs[: depth + 1])
            if prefix_dir in layouts:
                ancestor_layouts.append(layouts[prefix_dir])
        layout_tuple = tuple(ancestor_layouts)

        shetab_segs: list[str] = []
        rr_segs: list[str] = []
        param_names: list[str] = []
        seen_params: set[str] = set()
        is_catchall = False
        is_optional = False

        for index, seg in enumerate(trimmed):
            is_last = index == len(trimmed) - 1
            s_seg, r_seg, pname, seg_catchall, seg_optional = _parse_segment(
                seg,
                is_last=is_last,
                rel_posix=component,
                seen_params=seen_params,
            )
            shetab_segs.append(s_seg)
            rr_segs.append(r_seg)
            if pname is not None:
                param_names.append(pname)
            if seg_catchall:
                is_catchall = True
            if seg_optional:
                is_optional = True

        if is_optional:
            base_shetab = "/" + "/".join(shetab_segs[:-1]) if shetab_segs[:-1] else "/"
            base_rr = "/" + "/".join(rr_segs[:-1]) if rr_segs[:-1] else "/"
            prefixed_base_shetab = (
                join_paths(route_prefix, base_shetab) if route_prefix else base_shetab
            )
            prefixed_base_rr = _apply_prefix(route_prefix, base_rr)
            _register_unique_file_route(
                routes,
                seen_shetab_paths,
                FileRoute(
                    component=component,
                    file_path=file_posix,
                    shetab_path=prefixed_base_shetab,
                    react_router_path=prefixed_base_rr,
                    param_names=tuple(param_names[:-1]),
                    is_catchall=False,
                    is_optional_catchall=True,
                    layouts=layout_tuple,
                ),
            )

        raw_shetab = "/" + "/".join(shetab_segs) if shetab_segs else "/"
        raw_rr = "/" + "/".join(rr_segs) if rr_segs else "/"
        prefixed_shetab = join_paths(route_prefix, raw_shetab) if route_prefix else raw_shetab
        prefixed_rr = _apply_prefix(route_prefix, raw_rr)
        _register_unique_file_route(
            routes,
            seen_shetab_paths,
            FileRoute(
                component=component,
                file_path=file_posix,
                shetab_path=prefixed_shetab,
                react_router_path=prefixed_rr,
                param_names=tuple(param_names),
                is_catchall=is_catchall,
                is_optional_catchall=is_optional,
                layouts=layout_tuple,
            ),
        )

    routes.sort(key=_route_sort_key)
    return FileRoutingManifest(
        routes=tuple(routes),
        layouts=layouts,
        not_found_file=not_found_file,
        error_file=error_file,
        special_files=special_files,
    )


def _register_unique_file_route(
    routes: list[FileRoute],
    seen_paths: dict[str, str],
    candidate: FileRoute,
) -> None:
    skey = structural_path_key(candidate.shetab_path)
    existing = seen_paths.get(skey)
    if existing is not None:
        raise RouteValidationError(
            f"Duplicate file-based route {candidate.shetab_path!r} from {candidate.component!r} "
            f"(already defined by {existing!r})."
        )
    seen_paths[skey] = candidate.component
    routes.append(candidate)


def filter_unshadowed_file_routes(
    manifest: FileRoutingManifest,
    existing_routes: Sequence[RouteDefinition],
) -> tuple[FileRoute, ...]:
    """Return file routes that are not overridden by an explicit Python route."""
    occupied: set[str] = set()
    for route_def in existing_routes:
        if route_def.method == "GET":
            occupied.add(route_def.normalized_path)
            occupied.add(structural_path_key(route_def.normalized_path))

    return tuple(
        item
        for item in manifest.routes
        if item.shetab_path not in occupied
        and structural_path_key(item.shetab_path) not in occupied
    )


def _make_bound_handler(route_item: FileRoute) -> Callable[..., object]:
    comp = route_item.component
    pnames = route_item.param_names

    async def _file_page_handler(*args: object, **kwargs: object) -> React:
        del args
        raw_req = kwargs.pop("request", None)
        query_dict = dict(raw_req.query_params) if isinstance(raw_req, Request) else {}
        path_params = {name: str(kwargs[name]) for name in pnames if name in kwargs}
        return React(comp, props={"params": path_params, "query": query_dict})

    sig_params = [
        inspect.Parameter(
            name,
            inspect.Parameter.KEYWORD_ONLY,
            annotation=str,
        )
        for name in pnames
    ]
    sig_params.append(
        inspect.Parameter(
            "request",
            inspect.Parameter.KEYWORD_ONLY,
            annotation=Request,
        )
    )
    _file_page_handler.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        parameters=sig_params,
        return_annotation=React,
    )
    _file_page_handler.__annotations__ = {
        **{name: str for name in pnames},
        "request": Request,
        "return": React,
    }
    safe_ident = comp.replace("/", "__").replace("[", "_").replace("]", "_").replace(".", "_")
    _file_page_handler.__name__ = f"__file_route_{safe_ident}"
    _file_page_handler.__qualname__ = _file_page_handler.__name__
    setattr(_file_page_handler, _FILE_ROUTE_MARKER, route_item)
    return GET(route_item.shetab_path, render="react")(_file_page_handler)


def build_file_route_handlers(
    file_routes: Sequence[FileRoute],
) -> list[Callable[..., object]]:
    """Synthesize typed async GET handlers for in-memory Shetab registration."""
    return [_make_bound_handler(item) for item in file_routes]


def get_file_route_marker(handler: object) -> FileRoute | None:
    """Return the FileRoute marker if *handler* was synthesized for file-based routing."""
    marker = getattr(handler, _FILE_ROUTE_MARKER, None)
    return marker if isinstance(marker, FileRoute) else None


__all__ = [
    "FILE_ROUTE_EXTENSIONS",
    "FileRoute",
    "FileRoutingManifest",
    "build_file_route_handlers",
    "discover_file_routes",
    "filter_unshadowed_file_routes",
    "get_file_route_marker",
]
