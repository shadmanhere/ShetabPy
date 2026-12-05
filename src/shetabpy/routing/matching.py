"""Path normalization, structural conflict keys, and two-tier O(1) + radix route matching."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from shetabpy.exceptions import RouteValidationError


def normalize_path(path: str) -> str:
    """Normalize and validate a route path template."""
    if not path:
        raise RouteValidationError("Route path must not be empty.")
    if not path.startswith("/"):
        raise RouteValidationError(f"Route path must start with '/': {path!r}")

    segments = [seg for seg in path.split("/") if seg]
    seen_params: set[str] = set()
    for index, segment in enumerate(segments):
        if "{" in segment or "}" in segment:
            if not (segment.startswith("{") and segment.endswith("}")):
                raise RouteValidationError(
                    f"Path parameter must occupy an entire path segment: {segment!r} in {path!r}"
                )
            inner = segment[1:-1]
            is_catchall = inner.startswith("*")
            if is_catchall:
                if index != len(segments) - 1:
                    raise RouteValidationError(
                        f"Catch-all parameter {segment!r} must be the final segment in {path!r}"
                    )
                param_name = inner[1:]
            else:
                param_name = inner
            if (
                not param_name
                or "{" in param_name
                or "}" in param_name
                or not param_name.isidentifier()
            ):
                raise RouteValidationError(
                    f"Invalid path parameter name {param_name!r} in {path!r}"
                )
            if param_name in seen_params:
                raise RouteValidationError(
                    f"Duplicate path parameter {param_name!r} in route {path!r}"
                )
            seen_params.add(param_name)

    if not segments:
        return "/"
    return "/" + "/".join(segments)


def join_paths(prefix: str, path: str) -> str:
    """Combine a router/controller prefix with a route path and normalize the result."""
    clean_prefix = prefix.strip()
    clean_path = path.strip()
    if clean_prefix and not clean_prefix.startswith("/"):
        raise RouteValidationError(f"Route prefix must start with '/': {prefix!r}")
    if clean_path and not clean_path.startswith("/"):
        raise RouteValidationError(f"Route path must start with '/': {path!r}")
    if not clean_prefix:
        return normalize_path(clean_path or "/")
    if clean_path in {"", "/"}:
        return normalize_path(clean_prefix)
    return normalize_path(f"{clean_prefix.rstrip('/')}/{clean_path.lstrip('/')}")


def extract_path_param_names(normalized_path: str) -> tuple[str, ...]:
    """Return ordered parameter names from a normalized route path."""
    if normalized_path == "/":
        return ()
    names: list[str] = []
    for segment in normalized_path.split("/")[1:]:
        if segment.startswith("{") and segment.endswith("}"):
            inner = segment[1:-1]
            names.append(inner[1:] if inner.startswith("*") else inner)
    return tuple(names)


def structural_path_key(normalized_path: str) -> str:
    """Convert parameter names to canonical '{}' / '{*}' placeholders for conflict detection."""
    if normalized_path == "/":
        return "/"
    parts = [
        ("{*}" if segment.startswith("{*") else "{}")
        if segment.startswith("{") and segment.endswith("}")
        else segment
        for segment in normalized_path.split("/")[1:]
    ]
    return "/" + "/".join(parts)


def _empty_params() -> dict[str, str]:
    return {}


@dataclass(frozen=True, slots=True)
class MatchResult[T]:
    """Result of matching an incoming HTTP method and path."""

    status: Literal["matched", "not_found", "method_not_allowed"]
    target: T | None = None
    path_params: dict[str, str] = field(default_factory=_empty_params)
    allowed_methods: tuple[str, ...] = ()


class _TrieNode[T]:
    __slots__ = (
        "catchall_handlers",
        "catchall_name",
        "handlers",
        "param_child",
        "param_name",
        "static_children",
    )

    def __init__(self) -> None:
        self.static_children: dict[str, _TrieNode[T]] = {}
        self.param_name: str | None = None
        self.param_child: _TrieNode[T] | None = None
        self.catchall_name: str | None = None
        self.catchall_handlers: dict[str, T] = {}
        self.handlers: dict[str, T] = {}


class RouteMatcher[T]:
    """Two-tier route matcher: O(1) static lookup table + compact segment trie."""

    def __init__(self) -> None:
        self._static: dict[str, dict[str, T]] = {}
        self._static_exact: dict[tuple[str, str], T] = {}
        self._root: _TrieNode[T] = _TrieNode[T]()

    def add(self, method: str, normalized_path: str, target: T) -> None:
        """Register *target* under *(method, normalized_path)*."""
        upper_method = method.upper()
        if "{" not in normalized_path:
            method_map = self._static.setdefault(normalized_path, {})
            method_map[upper_method] = target
            self._static_exact[(upper_method, normalized_path)] = target
            return

        node = self._root
        for segment in normalized_path.split("/")[1:]:
            if segment.startswith("{*") and segment.endswith("}"):
                param_name = segment[2:-1]
                if node.catchall_name is None:
                    node.catchall_name = param_name
                elif node.catchall_name != param_name:
                    raise RouteValidationError(
                        f"Conflicting catch-all parameter names {{{param_name}}} "
                        f"(existing {{{node.catchall_name}}}) in path {normalized_path!r}"
                    )
                node.catchall_handlers[upper_method] = target
                return
            if segment.startswith("{") and segment.endswith("}"):
                param_name = segment[1:-1]
                if node.param_child is None:
                    node.param_name = param_name
                    node.param_child = _TrieNode[T]()
                elif node.param_name != param_name:
                    raise RouteValidationError(
                        f"Conflicting parameter names at segment {{{param_name}}} "
                        f"(existing {{{node.param_name}}}) in path {normalized_path!r}"
                    )
                node = node.param_child
            else:
                child = node.static_children.get(segment)
                if child is None:
                    child = _TrieNode[T]()
                    node.static_children[segment] = child
                node = child
        node.handlers[upper_method] = target

    def match_static(self, method: str, path: str) -> T | None:
        """Fast O(1) lookup for exact static routes without MatchResult allocation."""
        return self._static_exact.get((method, path))

    def match(self, method: str, path: str) -> MatchResult[T]:
        """Match an incoming HTTP method and raw path."""
        upper_method = method.upper()
        normalized = path if path == "/" else (path.rstrip("/") or "/")

        # Tier 1: O(1) exact static path lookup.
        static_handlers = self._static.get(normalized)
        if static_handlers is not None:
            direct = static_handlers.get(upper_method)
            if direct is None and upper_method == "HEAD":
                direct = static_handlers.get("GET")
            if direct is not None:
                return MatchResult(status="matched", target=direct)

        # Tier 2: Segment trie lookup for parameterized routes.
        segments = [] if normalized == "/" else normalized.split("/")[1:]
        trie_match = self._match_trie(self._root, segments, 0)
        if trie_match is not None:
            trie_handlers, params = trie_match
            target = trie_handlers.get(upper_method)
            if target is None and upper_method == "HEAD":
                target = trie_handlers.get("GET")
            if target is not None:
                return MatchResult(status="matched", target=target, path_params=params)

        allowed: set[str] = set()
        if static_handlers is not None:
            allowed.update(static_handlers.keys())
        if trie_match is not None:
            allowed.update(trie_match[0].keys())

        if allowed:
            return MatchResult(
                status="method_not_allowed",
                allowed_methods=tuple(sorted(allowed)),
            )
        return MatchResult(status="not_found")

    def _match_trie(
        self,
        node: _TrieNode[T],
        segments: list[str],
        index: int,
    ) -> tuple[dict[str, T], dict[str, str]] | None:
        if index == len(segments):
            if node.handlers:
                return (node.handlers, {})
            return None

        segment = segments[index]
        static_child = node.static_children.get(segment)
        if static_child is not None:
            result = self._match_trie(static_child, segments, index + 1)
            if result is not None:
                return result

        if node.param_child is not None and node.param_name is not None:
            result = self._match_trie(node.param_child, segments, index + 1)
            if result is not None:
                handlers, params = result
                merged_params = {node.param_name: segment, **params}
                return (handlers, merged_params)

        if node.catchall_handlers and node.catchall_name is not None:
            return (node.catchall_handlers, {node.catchall_name: "/".join(segments[index:])})

        return None
