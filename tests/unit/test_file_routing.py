"""Unit tests for catch-all RouteMatcher patterns and Next.js Pages file-based routing."""

from __future__ import annotations

from pathlib import Path

import pytest

from shetabpy import GET, HTML, discover_file_routes
from shetabpy.exceptions import RouteValidationError
from shetabpy.rendering.react.routing import filter_unshadowed_file_routes
from shetabpy.routing.matching import (
    RouteMatcher,
    extract_path_param_names,
    normalize_path,
    structural_path_key,
)
from shetabpy.routing.registry import RouteRegistry


def test_route_matcher_catchall_normalization_and_priority() -> None:
    assert normalize_path("/docs/{*slug}") == "/docs/{*slug}"
    assert extract_path_param_names("/docs/{*slug}") == ("slug",)
    assert structural_path_key("/docs/{*slug}") == "/docs/{*}"
    assert structural_path_key("/docs/{slug}") == "/docs/{}"

    with pytest.raises(RouteValidationError, match="final segment"):
        normalize_path("/docs/{*slug}/edit")

    with pytest.raises(RouteValidationError, match="Duplicate"):
        normalize_path("/{slug}/{*slug}")

    matcher: RouteMatcher[str] = RouteMatcher()
    matcher.add("GET", "/docs/intro", "static_intro")
    matcher.add("GET", "/docs/{id}", "single_param")
    matcher.add("GET", "/docs/{*slug}", "catchall_docs")

    assert matcher.match("GET", "/docs/intro").target == "static_intro"

    single = matcher.match("GET", "/docs/42")
    assert single.status == "matched"
    assert single.target == "single_param"
    assert single.path_params == {"id": "42"}

    deep = matcher.match("GET", "/docs/42/advanced/routing")
    assert deep.status == "matched"
    assert deep.target == "catchall_docs"
    assert deep.path_params == {"slug": "42/advanced/routing"}

    # Missing root segment does not match required catch-all.
    assert matcher.match("GET", "/docs").status == "not_found"

    # Method mismatch on catch-all yields 405 Method Not Allowed.
    post_res = matcher.match("POST", "/docs/a/b")
    assert post_res.status == "method_not_allowed"
    assert post_res.allowed_methods == ("GET",)


def test_discover_file_routes_nextjs_pages_conventions(tmp_path: Path) -> None:
    pages = tmp_path / "frontend" / "pages"
    (pages / "blog").mkdir(parents=True)
    (pages / "docs").mkdir(parents=True)
    (pages / "guides").mkdir(parents=True)
    (pages / "_components").mkdir(parents=True)

    (pages / "_layout.tsx").write_text("export default function Root() {}", encoding="utf-8")
    (pages / "404.tsx").write_text("export default function NotFound() {}", encoding="utf-8")
    (pages / "_error.tsx").write_text("export default function Err() {}", encoding="utf-8")
    (pages / "_components" / "Card.tsx").write_text(
        "export default function Card() {}", encoding="utf-8"
    )
    (pages / "index.tsx").write_text("export default function Home() {}", encoding="utf-8")
    (pages / "about.tsx").write_text("export default function About() {}", encoding="utf-8")
    (pages / "blog" / "_layout.tsx").write_text(
        "export default function BlogLayout() {}", encoding="utf-8"
    )
    (pages / "blog" / "index.tsx").write_text(
        "export default function BlogIndex() {}", encoding="utf-8"
    )
    (pages / "blog" / "[slug].tsx").write_text(
        "export default function Post() {}", encoding="utf-8"
    )
    (pages / "docs" / "[...slug].tsx").write_text(
        "export default function Docs() {}", encoding="utf-8"
    )
    (pages / "guides" / "[[...slug]].tsx").write_text(
        "export default function Guides() {}", encoding="utf-8"
    )

    manifest = discover_file_routes(pages)
    assert manifest.not_found_file == "404"
    assert manifest.error_file == "_error"
    assert manifest.layouts == {"": "_layout", "blog": "blog/_layout"}

    by_path = {r.shetab_path: r for r in manifest.routes}
    assert set(by_path) == {
        "/",
        "/about",
        "/blog",
        "/blog/{slug}",
        "/docs/{*slug}",
        "/guides",
        "/guides/{*slug}",
    }

    assert by_path["/"].react_router_path == "/"
    assert by_path["/"].layouts == ("_layout",)
    assert by_path["/blog"].layouts == ("_layout", "blog/_layout")
    assert by_path["/blog/{slug}"].react_router_path == "/blog/:slug"
    assert by_path["/blog/{slug}"].param_names == ("slug",)
    assert by_path["/docs/{*slug}"].react_router_path == "/docs/*"
    assert by_path["/docs/{*slug}"].is_catchall is True
    assert by_path["/guides"].is_optional_catchall is True
    assert by_path["/guides/{*slug}"].react_router_path == "/guides/*"
    assert by_path["/guides/{*slug}"].is_optional_catchall is True


def test_discover_file_routes_with_prefix_validation_and_override(tmp_path: Path) -> None:
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "index.tsx").write_text("export default function Home() {}", encoding="utf-8")
    (pages / "[slug].tsx").write_text("export default function Page() {}", encoding="utf-8")

    prefixed = discover_file_routes(pages, route_prefix="/portal")
    paths = {r.shetab_path: r.react_router_path for r in prefixed.routes}
    assert paths == {"/portal": "/portal", "/portal/{slug}": "/portal/:slug"}

    # Explicit Python route shadows matching file route.
    @GET("/portal/{post_id}", render="python")
    async def explicit_override(post_id: str) -> HTML:
        return HTML(post_id)

    registry = RouteRegistry()
    registry.add_function(explicit_override)
    unshadowed = filter_unshadowed_file_routes(prefixed, registry.routes)
    assert [r.shetab_path for r in unshadowed] == ["/portal"]

    # Invalid file segment and duplicate route checks.
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "pre-[id].tsx").write_text("", encoding="utf-8")
    with pytest.raises(RouteValidationError, match="Invalid file-route segment"):
        discover_file_routes(bad_dir)

    dup_dir = tmp_path / "dup"
    (dup_dir / "blog").mkdir(parents=True)
    (dup_dir / "blog.tsx").write_text("", encoding="utf-8")
    (dup_dir / "blog" / "index.tsx").write_text("", encoding="utf-8")
    with pytest.raises(RouteValidationError, match="Duplicate file-based route"):
        discover_file_routes(dup_dir)
