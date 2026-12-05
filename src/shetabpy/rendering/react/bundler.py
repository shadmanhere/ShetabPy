"""React page discovery, AST reference validation, and Vite bundler adapter."""

from __future__ import annotations

import ast
import inspect
import json
import os
import subprocess
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, cast

from shetabpy.core.metadata import RouteDefinition
from shetabpy.exceptions import CompilationError, ConfigurationError
from shetabpy.rendering.images.types import ImageConfig, ImageManifest
from shetabpy.rendering.react.routing import FileRoute, FileRoutingManifest, discover_file_routes
from shetabpy.rendering.react.types import ReactConfig

FRONTEND_EXTENSIONS: frozenset[str] = frozenset({".tsx", ".ts", ".jsx", ".js", ".css"})
PAGE_EXTENSIONS: frozenset[str] = frozenset({".tsx", ".ts", ".jsx", ".js"})

_WORKER_MJS_SOURCE = """import readline from "node:readline";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ssrBundleUrl = pathToFileURL(path.resolve(__dirname, "ssr-entry.mjs")).href;
const { renderPage } = await import(ssrBundleUrl);

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  if (!line.trim()) return;
  let reqId = null;
  try {
    const req = JSON.parse(line);
    reqId = req.id ?? null;
    if (req.type === "ping") {
      process.stdout.write(JSON.stringify({ id: reqId, ok: true, pid: process.pid }) + "\\n");
      return;
    }
    const html = renderPage(req.component, req.props || {}, req.location || "/");
    process.stdout.write(JSON.stringify({ id: reqId, html }) + "\\n");
  } catch (err) {
    const message = err instanceof Error ? err.stack || err.message : String(err);
    process.stdout.write(JSON.stringify({ id: reqId, error: message }) + "\\n");
  }
});
"""


def discover_react_pages(pages_dir: str | Path) -> dict[str, str]:
    """Discover React page files under *pages_dir* returning `{component: posix_path}`."""
    root = Path(pages_dir)
    if not root.is_dir():
        return {}

    pages: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d != "node_modules")
        for fname in sorted(filenames):
            if fname.startswith(".") or fname.startswith("_") or fname.endswith(".d.ts"):
                continue
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in PAGE_EXTENSIONS:
                continue
            rel_to_pages = fpath.relative_to(root).with_suffix("").as_posix()
            pages[rel_to_pages] = fpath.as_posix()
    return dict(sorted(pages.items()))


def extract_static_react_references(
    routes: Sequence[RouteDefinition],
) -> tuple[tuple[RouteDefinition, str], ...]:
    """Extract literal `React("Component", ...)` targets referenced in route handlers."""
    refs: list[tuple[RouteDefinition, str]] = []
    for route_def in routes:
        if route_def.render_mode not in ("react", "ssg"):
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
            if func_name != "React":
                continue

            comp_name: str | None = None
            if (
                node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                comp_name = node.args[0].value
            else:
                for kw in node.keywords:
                    if (
                        kw.arg == "component"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        comp_name = kw.value.value
                        break
            if comp_name is not None:
                refs.append((route_def, comp_name))
    return tuple(refs)


def validate_react_references(
    routes: Sequence[RouteDefinition],
    config: ReactConfig,
) -> dict[str, str]:
    """Discover React pages and verify statically referenced components exist."""
    pages = discover_react_pages(config.pages_dir)
    if config.file_routing:
        manifest = discover_file_routes(config.pages_dir, route_prefix=config.route_prefix)
        pages.update(manifest.page_components)
    refs = extract_static_react_references(routes)
    for route_def, comp_name in refs:
        normalized = comp_name.strip("/")
        if normalized not in pages:
            raise CompilationError(
                f"Route {route_def.method} {route_def.normalized_path!r} references missing "
                f"React page {comp_name!r} in {config.pages_dir!r}."
            )
    return dict(sorted(pages.items()))


@dataclass(frozen=True, slots=True)
class FrontendBuildResult:
    """Summary of a completed frontend client + SSR bundle build."""

    pages: dict[str, str]
    assets_dir: str
    ssr_dir: str
    manifest_path: str
    worker_script_path: str


class FrontendBundler(Protocol):
    """Adapter interface for frontend client and SSR bundle compilation."""

    def build(
        self,
        config: ReactConfig,
        *,
        output_dir: Path,
        pages: Mapping[str, str],
    ) -> FrontendBuildResult:
        """Build client hydration assets + manifest and SSR worker bundle."""
        ...


def _find_vite_entrypoint(frontend_dir: Path) -> Path:
    candidates = [
        Path("node_modules/vite/bin/vite.js"),
        frontend_dir / "node_modules/vite/bin/vite.js",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ConfigurationError(
        "Vite executable (`node_modules/vite/bin/vite.js`) was not found. "
        "Install React + Vite in your project (`npm install react react-dom vite`)."
    )


def _detect_react_router(frontend_dir: Path) -> tuple[bool, str]:
    """Return `(is_installed, static_router_import_pkg)` for react-router-dom."""
    candidates = [
        Path("node_modules/react-router-dom/package.json"),
        frontend_dir / "node_modules/react-router-dom/package.json",
    ]
    for pkg_json_path in candidates:
        if not pkg_json_path.is_file():
            continue
        try:
            raw = json.loads(pkg_json_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return (True, "react-router-dom")
        if isinstance(raw, dict):
            pkg = cast("dict[str, object]", raw)
            exports = pkg.get("exports")
            if isinstance(exports, dict) and "./server" in cast("dict[str, object]", exports):
                return (True, "react-router-dom/server")
        return (True, "react-router-dom")
    return (False, "react-router-dom")


def _relative_import_specifier(from_dir: Path, target_file: Path) -> str:
    rel = Path(os.path.relpath(target_file.resolve(), from_dir.resolve())).as_posix()
    if not rel.startswith("."):
        return f"./{rel}"
    return rel


def _empty_layout_children() -> dict[str, _LayoutNode]:
    return {}


def _empty_layout_routes() -> list[FileRoute]:
    return []


@dataclass(slots=True)
class _LayoutNode:
    layout_comp: str | None = None
    children: dict[str, _LayoutNode] = field(default_factory=_empty_layout_children)
    routes: list[FileRoute] = field(default_factory=_empty_layout_routes)


def _insert_route_into_layout_tree(root: _LayoutNode, route_item: FileRoute) -> None:
    node = root
    for layout_comp in route_item.layouts:
        child = node.children.get(layout_comp)
        if child is None:
            child = _LayoutNode(layout_comp=layout_comp)
            node.children[layout_comp] = child
        node = child
    node.routes.append(route_item)


def _render_layout_tree_jsx(
    node: _LayoutNode,
    *,
    component_vars: Mapping[str, str],
    indent: int,
    include_wildcard_at_root: bool,
) -> list[str]:
    pad = " " * indent
    lines: list[str] = []

    for child_layout, child_node in node.children.items():
        layout_var = component_vars[child_layout]
        lines.append(f"{pad}<Route element={{<{layout_var} />}}>")
        lines.extend(
            _render_layout_tree_jsx(
                child_node,
                component_vars=component_vars,
                indent=indent + 2,
                include_wildcard_at_root=False,
            )
        )
        if child_node is node.children.get("_layout") and include_wildcard_at_root:
            lines.append(f'{pad}  <Route path="*" element={{<WildcardFallback {{...props}} />}} />')
        lines.append(f"{pad}</Route>")

    for route_item in node.routes:
        comp_json = json.dumps(route_item.component)
        lines.append(
            f"{pad}<Route "
            f"path={json.dumps(route_item.react_router_path)} "
            f"element={{<RoutePage componentName={comp_json} {{...props}} />}} "
            f"/>"
        )

    if include_wildcard_at_root and "_layout" not in node.children:
        lines.append(f'{pad}<Route path="*" element={{<WildcardFallback {{...props}} />}} />')

    return lines


def _build_shetab_router_source(
    *,
    all_pages: Mapping[str, str],
    entries_dir: Path,
    file_manifest: FileRoutingManifest,
) -> tuple[str, dict[str, str]]:
    import_lines: list[str] = [
        'import React, { createContext, useContext } from "react";',
        'import { Outlet, Route, Routes, useLocation, useParams } from "react-router-dom";',
    ]
    component_vars: dict[str, str] = {}
    map_entries: list[str] = []

    for idx, (comp_name, page_rel_path) in enumerate(sorted(all_pages.items())):
        import_spec = _relative_import_specifier(entries_dir, Path(page_rel_path))
        var_name = f"Page_{idx}"
        component_vars[comp_name] = var_name
        import_lines.append(f"import {var_name} from {json.dumps(import_spec)};")
        map_entries.append(f"  {json.dumps(comp_name)}: {var_name},")

    tree = _LayoutNode()
    for route_item in file_manifest.routes:
        _insert_route_into_layout_tree(tree, route_item)

    if (
        file_manifest.layouts
        and "" in file_manifest.layouts
        and file_manifest.layouts[""] not in tree.children
    ):
        root_layout = file_manifest.layouts[""]
        tree.children[root_layout] = _LayoutNode(layout_comp=root_layout)

    route_jsx_lines = _render_layout_tree_jsx(
        tree,
        component_vars=component_vars,
        indent=8,
        include_wildcard_at_root=True,
    )

    not_found_var = (
        component_vars.get(file_manifest.not_found_file)
        if file_manifest.not_found_file is not None
        else None
    )
    error_var = (
        component_vars.get(file_manifest.error_file)
        if file_manifest.error_file is not None
        else None
    )

    not_found_decl = (
        "const NotFoundPage: React.ComponentType<Record<string, unknown>> | null = "
        f"{not_found_var};"
        if not_found_var is not None
        else "const NotFoundPage: React.ComponentType<Record<string, unknown>> | null = null;"
    )
    error_decl = (
        f"const CustomErrorPage: React.ComponentType<{{ error?: unknown }}> | null = {error_var};"
        if error_var is not None
        else "const CustomErrorPage: React.ComponentType<{ error?: unknown }> | null = null;"
    )

    lines = [
        *import_lines,
        "",
        "const ShetabPropsContext = createContext<Record<string, unknown>>({});",
        "",
        "export function useShetabProps<T = Record<string, unknown>>(): T {",
        "  return useContext(ShetabPropsContext) as T;",
        "}",
        "",
        "export interface ShetabAppProps {",
        "  initialComponent: string;",
        "  initialProps: Record<string, unknown>;",
        "  initialLocation: string;",
        "}",
        "",
        "const PAGES: Record<string, React.ComponentType<Record<string, unknown>>> = {",
        *map_entries,
        "};",
        not_found_decl,
        error_decl,
        "",
        "export interface ShetabErrorBoundaryProps {",
        "  children: React.ReactNode;",
        "  fallback?: React.ReactNode | ((error: unknown) => React.ReactNode);",
        "  onError?: (error: unknown, info: React.ErrorInfo) => void;",
        "}",
        "",
        "export class ShetabErrorBoundary extends React.Component<",
        "  ShetabErrorBoundaryProps,",
        "  { hasError: boolean; error: unknown }",
        "> {",
        "  constructor(props: ShetabErrorBoundaryProps) {",
        "    super(props);",
        "    this.state = { hasError: false, error: null };",
        "  }",
        "  static getDerivedStateFromError(error: unknown) {",
        "    return { hasError: true, error };",
        "  }",
        "  componentDidCatch(error: unknown, info: React.ErrorInfo) {",
        "    this.props.onError?.(error, info);",
        '    console.error("[ShetabPy] React render error:", error, info);',
        "  }",
        "  render() {",
        "    if (this.state.hasError) {",
        '      if (typeof this.props.fallback === "function") {',
        "        return this.props.fallback(this.state.error);",
        "      }",
        "      if (this.props.fallback !== undefined) {",
        "        return this.props.fallback;",
        "      }",
        "      if (CustomErrorPage) {",
        "        return React.createElement(CustomErrorPage, { error: this.state.error });",
        "      }",
        "      return React.createElement(",
        '        "div",',
        '        { className: "shetab-error", role: "alert" },',
        '        "Render Error"',
        "      );",
        "    }",
        "    return this.props.children;",
        "  }",
        "}",
        "",
        "function RoutePage({",
        "  componentName,",
        "  initialComponent,",
        "  initialProps,",
        "  initialLocation,",
        "}: ShetabAppProps & { componentName: string }) {",
        "  const loc = useLocation();",
        "  const rrParams = useParams();",
        "  const Page = PAGES[componentName];",
        "  if (!Page) {",
        "    return null;",
        "  }",
        "  const currentLoc = loc.pathname + loc.search;",
        "  const useServerProps =",
        "    currentLoc === initialLocation && componentName === initialComponent;",
        "  const resolvedProps: Record<string, unknown> = useServerProps",
        "    ? initialProps",
        "    : {",
        "        params: rrParams,",
        "        query: Object.fromEntries(new URLSearchParams(loc.search).entries()),",
        "      };",
        "  return (",
        "    <ShetabPropsContext.Provider value={resolvedProps}>",
        "      <Page {...resolvedProps} />",
        "    </ShetabPropsContext.Provider>",
        "  );",
        "}",
        "",
        "function WildcardFallback(props: ShetabAppProps) {",
        "  const loc = useLocation();",
        "  const currentLoc = loc.pathname + loc.search;",
        '  if (currentLoc === props.initialLocation && props.initialComponent !== "404") {',
        "    const DirectPage = PAGES[props.initialComponent];",
        "    if (DirectPage) {",
        "      return (",
        "        <ShetabPropsContext.Provider value={props.initialProps}>",
        "          <DirectPage {...props.initialProps} />",
        "        </ShetabPropsContext.Provider>",
        "      );",
        "    }",
        "  }",
        "  if (NotFoundPage) {",
        "    return React.createElement(NotFoundPage, props.initialProps);",
        "  }",
        '  return React.createElement("div", { className: "shetab-not-found" }, "404 Not Found");',
        "}",
        "",
        "export function ShetabRouterApp(props: ShetabAppProps) {",
        "  return (",
        "    <ShetabErrorBoundary>",
        "      <Routes>",
        *route_jsx_lines,
        "      </Routes>",
        "    </ShetabErrorBoundary>",
        "  );",
        "}",
        "",
    ]
    return ("\n".join(lines), component_vars)


def _build_shetab_image_tsx(
    images_config: ImageConfig | None,
    image_manifest: ImageManifest | None,
) -> str:
    cfg = images_config if images_config is not None else ImageConfig()
    manifest_dict = image_manifest.to_dict() if image_manifest is not None else {}
    return f"""import React, {{ useState }} from "react";

interface ImageManifestItem {{
  src: string;
  width: number;
  height: number;
  format: string;
  blur_data_url?: string;
}}

const IMAGE_ENDPOINT = {json.dumps(cfg.endpoint)};
const ALLOWED_WIDTHS: number[] = {json.dumps(list(cfg.allowed_widths))};
const DEFAULT_QUALITY = {cfg.default_quality};
const GLOBAL_UNOPTIMIZED = {json.dumps(cfg.unoptimized)};
const IMAGE_MANIFEST: Record<string, ImageManifestItem> = {json.dumps(manifest_dict)};

export interface ImageLoaderParams {{
  src: string;
  width: number;
  quality?: number;
}}

export interface ImageProps
  extends Omit<
    React.ImgHTMLAttributes<HTMLImageElement>,
    "src" | "width" | "height" | "placeholder"
  > {{
  src: string;
  alt: string;
  width?: number;
  height?: number;
  fill?: boolean;
  sizes?: string;
  quality?: number;
  priority?: boolean;
  placeholder?: "empty" | "blur";
  blurDataURL?: string;
  unoptimized?: boolean;
  loader?: (params: ImageLoaderParams) => string;
}}

function normalizeManifestKey(src: string): string {{
  if (src.startsWith("/")) return src;
  if (
    src.startsWith("http://") ||
    src.startsWith("https://") ||
    src.startsWith("data:")
  ) {{
    return src;
  }}
  return "/" + src.replace(/^\\/+/, "");
}}

export function getImageUrl({{
  src,
  width,
  quality = DEFAULT_QUALITY,
}}: ImageLoaderParams): string {{
  return `${{IMAGE_ENDPOINT}}?url=${{encodeURIComponent(src)}}&w=${{width}}&q=${{quality}}`;
}}

function selectWidths(targetWidth?: number): number[] {{
  if (!targetWidth) {{
    return ALLOWED_WIDTHS.filter((w) => w >= 384);
  }}
  const upper = targetWidth * 2;
  const filtered = ALLOWED_WIDTHS.filter((w) => w >= targetWidth && w <= upper);
  if (filtered.length > 0) return filtered;
  let nearest = ALLOWED_WIDTHS[0] ?? targetWidth;
  let bestDiff = Math.abs(nearest - targetWidth);
  for (const w of ALLOWED_WIDTHS) {{
    const diff = Math.abs(w - targetWidth);
    if (diff < bestDiff) {{
      nearest = w;
      bestDiff = diff;
    }}
  }}
  return [nearest];
}}

export function Image({{
  src,
  alt,
  width,
  height,
  fill = false,
  sizes,
  quality = DEFAULT_QUALITY,
  priority = false,
  placeholder = "empty",
  blurDataURL,
  unoptimized,
  loader = getImageUrl,
  loading,
  decoding,
  style,
  onLoad,
  ...rest
}}: ImageProps) {{
  const [loaded, setLoaded] = useState(false);
  const manifestItem = IMAGE_MANIFEST[normalizeManifestKey(src)];
  const resolvedWidth = width ?? manifestItem?.width;
  const resolvedHeight =
    height ??
    (manifestItem
      ? resolvedWidth && manifestItem.width > 0
        ? Math.max(1, Math.round(manifestItem.height * (resolvedWidth / manifestItem.width)))
        : manifestItem.height
      : undefined);
  const resolvedBlur = blurDataURL ?? manifestItem?.blur_data_url;
  const skipOpt = (unoptimized ?? GLOBAL_UNOPTIMIZED) || src.startsWith("data:");

  let finalSrc = src;
  let finalSrcSet: string | undefined = undefined;
  if (!skipOpt) {{
    const widths = selectWidths(resolvedWidth);
    const fallbackWidth = widths[widths.length - 1] ?? resolvedWidth ?? 640;
    finalSrc = loader({{ src, width: fallbackWidth, quality }});
    finalSrcSet = widths
      .map((w) => `${{loader({{ src, width: w, quality }})}} ${{w}}w`)
      .join(", ");
  }}

  const mergedStyle: React.CSSProperties = {{
    ...(fill
      ? {{
          position: "absolute",
          height: "100%",
          width: "100%",
          inset: 0,
          objectFit: "cover",
        }}
      : {{}}),
    ...(placeholder === "blur" && resolvedBlur && !loaded
      ? {{
          backgroundSize: "cover",
          backgroundPosition: "center",
          backgroundImage: `url("${{resolvedBlur}}")`,
        }}
      : {{}}),
    ...style,
  }};

  const handleLoad: React.ReactEventHandler<HTMLImageElement> = (evt) => {{
    setLoaded(true);
    if (onLoad) onLoad(evt);
  }};

  return React.createElement("img", {{
    ...rest,
    src: finalSrc,
    srcSet: finalSrcSet,
    alt,
    sizes,
    width: fill ? undefined : resolvedWidth,
    height: fill ? undefined : resolvedHeight,
    loading: loading ?? (priority ? "eager" : "lazy"),
    decoding: decoding ?? (priority ? "sync" : "async"),
    fetchPriority: priority ? "high" : undefined,
    style: Object.keys(mergedStyle).length > 0 ? mergedStyle : undefined,
    onLoad: handleLoad,
  }});
}}

export default Image;
"""


class ViteBundler:
    """Vite-backed FrontendBundler building client hydration and SSR bundles."""

    def build(
        self,
        config: ReactConfig,
        *,
        output_dir: Path,
        pages: Mapping[str, str],
        images_config: ImageConfig | None = None,
        image_manifest: ImageManifest | None = None,
    ) -> FrontendBuildResult:
        """Run `vite build` (client + manifest) and `vite build --ssr`, writing worker.mjs."""
        frontend_dir = Path(config.frontend_dir)
        vite_js = _find_vite_entrypoint(frontend_dir)
        has_router, static_router_pkg = (
            _detect_react_router(frontend_dir) if config.router else (False, "react-router-dom")
        )
        if config.file_routing and not has_router:
            raise ConfigurationError(
                "ReactConfig.file_routing=True requires `react-router-dom` in node_modules. "
                "Install it with `npm install react-router-dom`."
            )

        file_manifest = (
            discover_file_routes(config.pages_dir, route_prefix=config.route_prefix)
            if config.file_routing
            else FileRoutingManifest(routes=(), layouts={})
        )
        all_pages = dict(pages)
        if config.file_routing:
            all_pages.update(file_manifest.page_components)
        if not all_pages:
            raise ConfigurationError(f"No React page components found under {config.pages_dir!r}.")

        entries_dir = output_dir / ".vite-entries"
        entries_dir.mkdir(parents=True, exist_ok=True)
        assets_dir = output_dir / "assets"
        ssr_dir = output_dir / "ssr"

        (entries_dir / "shetab-image.tsx").write_text(
            _build_shetab_image_tsx(images_config, image_manifest),
            encoding="utf-8",
        )

        client_inputs: dict[str, str] = {}
        if has_router:
            router_src, _ = _build_shetab_router_source(
                all_pages=all_pages,
                entries_dir=entries_dir,
                file_manifest=file_manifest,
            )
            (entries_dir / "shetab-router.tsx").write_text(router_src, encoding="utf-8")

            for comp_name in sorted(all_pages.keys()):
                safe_slug = (
                    comp_name.replace("/", "__")
                    .replace(".", "_")
                    .replace("[", "_")
                    .replace("]", "_")
                )
                hydrate_file = entries_dir / f"hydrate_{safe_slug}.tsx"
                hydrate_file.write_text(
                    f"""import React from "react";
import {{ hydrateRoot }} from "react-dom/client";
import {{ BrowserRouter }} from "react-router-dom";
import {{ ShetabRouterApp }} from "./shetab-router";

function safeParseJsonScript<T>(el: HTMLElement | null, fallback: T): T {{
  if (!el || !el.textContent) {{
    return fallback;
  }}
  try {{
    return JSON.parse(el.textContent) as T;
  }} catch (err) {{
    console.error("[ShetabPy] Failed to parse hydration JSON payload:", err);
    return fallback;
  }}
}}

const rootEl = document.getElementById("root");
const propsEl = document.getElementById("__shetab_props__");
const routerEl = document.getElementById("__shetab_router__");
const initialProps = safeParseJsonScript<Record<string, unknown>>(propsEl, {{}});
const routerMeta = safeParseJsonScript<{{ component?: string; location?: string }}>(
  routerEl,
  {{}}
);
const initialComponent = routerMeta.component || {json.dumps(comp_name)};
const initialLocation = routerMeta.location || window.location.pathname + window.location.search;

if (rootEl) {{
  hydrateRoot(
    rootEl,
    <BrowserRouter>
      <ShetabRouterApp
        initialComponent={{initialComponent}}
        initialProps={{initialProps}}
        initialLocation={{initialLocation}}
      />
    </BrowserRouter>
  );
}}
""",
                    encoding="utf-8",
                )
                client_inputs[comp_name] = hydrate_file.as_posix()

            ssr_entry_file = entries_dir / "ssr-entry.tsx"
            ssr_entry_file.write_text(
                f"""import React from "react";
import {{ renderToString }} from "react-dom/server";
import {{ StaticRouter }} from {json.dumps(static_router_pkg)};
import {{ ShetabRouterApp }} from "./shetab-router";

export function renderPage(
  componentName: string,
  props: Record<string, unknown>,
  location: string = "/"
): string {{
  return renderToString(
    <StaticRouter location={{location}}>
      <ShetabRouterApp
        initialComponent={{componentName}}
        initialProps={{props}}
        initialLocation={{location}}
      />
    </StaticRouter>
  );
}}
""",
                encoding="utf-8",
            )
        else:
            ssr_imports: list[str] = []
            ssr_map_entries: list[str] = []
            for idx, (comp_name, page_rel_path) in enumerate(sorted(all_pages.items())):
                page_path = Path(page_rel_path)
                import_spec = _relative_import_specifier(entries_dir, page_path)
                safe_slug = comp_name.replace("/", "__").replace(".", "_")
                hydrate_file = entries_dir / f"hydrate_{safe_slug}.tsx"
                hydrate_file.write_text(
                    f"""import React from "react";
import {{ hydrateRoot }} from "react-dom/client";
import PageComponent from {json.dumps(import_spec)};

interface ShetabErrorBoundaryProps {{
  children: React.ReactNode;
  fallback?: React.ReactNode | ((error: unknown) => React.ReactNode);
  onError?: (error: unknown, info: React.ErrorInfo) => void;
}}

class ShetabErrorBoundary extends React.Component<
  ShetabErrorBoundaryProps,
  {{ hasError: boolean; error: unknown }}
> {{
  constructor(props: ShetabErrorBoundaryProps) {{
    super(props);
    this.state = {{ hasError: false, error: null }};
  }}
  static getDerivedStateFromError(error: unknown) {{
    return {{ hasError: true, error }};
  }}
  componentDidCatch(error: unknown, info: React.ErrorInfo) {{
    this.props.onError?.(error, info);
    console.error("[ShetabPy] React render error:", error, info);
  }}
  render() {{
    if (this.state.hasError) {{
      if (typeof this.props.fallback === "function") {{
        return this.props.fallback(this.state.error);
      }}
      if (this.props.fallback !== undefined) {{
        return this.props.fallback;
      }}
      return React.createElement(
        "div",
        {{ className: "shetab-error", role: "alert" }},
        "Render Error"
      );
    }}
    return this.props.children;
  }}
}}

function safeParseJsonScript(el: HTMLElement | null): Record<string, unknown> {{
  if (!el || !el.textContent) {{
    return {{}};
  }}
  try {{
    return JSON.parse(el.textContent) as Record<string, unknown>;
  }} catch (err) {{
    console.error("[ShetabPy] Failed to parse __shetab_props__ payload:", err);
    return {{}};
  }}
}}

const rootEl = document.getElementById("root");
const propsEl = document.getElementById("__shetab_props__");
const props = safeParseJsonScript(propsEl);
if (rootEl) {{
  hydrateRoot(
    rootEl,
    React.createElement(ShetabErrorBoundary, null, React.createElement(PageComponent, props))
  );
}}
""",
                    encoding="utf-8",
                )
                client_inputs[comp_name] = hydrate_file.as_posix()

                var_name = f"Page_{idx}"
                ssr_imports.append(f"import {var_name} from {json.dumps(import_spec)};")
                ssr_map_entries.append(f"  {json.dumps(comp_name)}: {var_name},")

            ssr_entry_file = entries_dir / "ssr-entry.tsx"
            ssr_entry_file.write_text(
                "\n".join(
                    [
                        'import React from "react";',
                        'import { renderToString } from "react-dom/server";',
                        *ssr_imports,
                        "",
                        "interface ShetabErrorBoundaryProps {",
                        "  children: React.ReactNode;",
                        "  fallback?: React.ReactNode | ((error: unknown) => React.ReactNode);",
                        "  onError?: (error: unknown, info: React.ErrorInfo) => void;",
                        "}",
                        "",
                        "class ShetabErrorBoundary extends React.Component<",
                        "  ShetabErrorBoundaryProps,",
                        "  { hasError: boolean; error: unknown }",
                        "> {",
                        "  constructor(props: ShetabErrorBoundaryProps) {",
                        "    super(props);",
                        "    this.state = { hasError: false, error: null };",
                        "  }",
                        "  static getDerivedStateFromError(error: unknown) {",
                        "    return { hasError: true, error };",
                        "  }",
                        "  componentDidCatch(error: unknown, info: React.ErrorInfo) {",
                        "    this.props.onError?.(error, info);",
                        '    console.error("[ShetabPy] React render error:", error, info);',
                        "  }",
                        "  render() {",
                        "    if (this.state.hasError) {",
                        '      if (typeof this.props.fallback === "function") {',
                        "        return this.props.fallback(this.state.error);",
                        "      }",
                        "      if (this.props.fallback !== undefined) {",
                        "        return this.props.fallback;",
                        "      }",
                        '      return React.createElement("div", { className: "shetab-error", role: "alert" }, "Render Error");',  # noqa: E501
                        "    }",
                        "    return this.props.children;",
                        "  }",
                        "}",
                        "",
                        "const PAGES: Record<string, React.ComponentType<Record<string, unknown>>> = {",  # noqa: E501
                        *ssr_map_entries,
                        "};",
                        "",
                        "export function renderPage(componentName: string, props: Record<string, unknown>, _location: string = '/'): string {",  # noqa: E501
                        "  const Component = PAGES[componentName];",
                        "  if (!Component) {",
                        "    throw new Error(`Unknown React page component: ${componentName}`);",
                        "  }",
                        "  return renderToString(",
                        "    React.createElement(ShetabErrorBoundary, null, React.createElement(Component, props))",  # noqa: E501
                        "  );",
                        "}",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

        client_inputs_rel = {
            k: Path(os.path.relpath(Path(v).resolve(), entries_dir.resolve())).as_posix()
            for k, v in client_inputs.items()
        }
        assets_rel_from_entries = Path(
            os.path.relpath(assets_dir.resolve(), entries_dir.resolve())
        ).as_posix()
        ssr_rel_from_entries = Path(
            os.path.relpath(ssr_dir.resolve(), entries_dir.resolve())
        ).as_posix()
        base_url = config.assets_url_prefix.rstrip("/") + "/"
        ssr_externals = [
            "react",
            "react-dom",
            "react-dom/server",
            "react-router",
            "react-router-dom",
            "react-router-dom/server",
        ]

        vite_config_file = entries_dir / "vite.config.mjs"
        vite_config_file.write_text(
            f"""import {{ defineConfig }} from "vite";
import path from "node:path";
import {{ fileURLToPath }} from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const clientInputs = {json.dumps(client_inputs_rel, indent=2)};

export default defineConfig(({{ isSsrBuild }}) => ({{
  base: {json.dumps(base_url)},
  resolve: {{
    alias: {{
      "shetabpy/image": path.resolve(__dirname, "shetab-image.tsx"),
    }},
  }},
  esbuild: {{
    jsx: "automatic",
  }},
  build: isSsrBuild
    ? {{
        ssr: path.resolve(__dirname, "ssr-entry.tsx"),
        outDir: path.resolve(__dirname, {json.dumps(ssr_rel_from_entries)}),
        emptyOutDir: true,
        rollupOptions: {{
          output: {{
            format: "es",
            entryFileNames: "ssr-entry.mjs",
          }},
        }},
      }}
    : {{
        manifest: true,
        assetsDir: "",
        outDir: path.resolve(__dirname, {json.dumps(assets_rel_from_entries)}),
        emptyOutDir: true,
        rollupOptions: {{
          input: Object.fromEntries(
            Object.entries(clientInputs).map(([k, v]) => [k, path.resolve(__dirname, v)])
          ),
        }},
      }},
  ssr: {{
    external: {json.dumps(ssr_externals)},
  }},
}}));
""",
            encoding="utf-8",
        )

        self._run_vite(
            [config.node_executable, str(vite_js), "build", "--config", str(vite_config_file)]
        )
        self._run_vite(
            [
                config.node_executable,
                str(vite_js),
                "build",
                "--config",
                str(vite_config_file),
                "--ssr",
                str(ssr_entry_file),
            ]
        )

        ssr_dir.mkdir(parents=True, exist_ok=True)
        worker_path = ssr_dir / "worker.mjs"
        worker_path.write_text(_WORKER_MJS_SOURCE, encoding="utf-8")

        manifest_candidate = assets_dir / ".vite" / "manifest.json"
        if not manifest_candidate.is_file():
            manifest_candidate = assets_dir / "manifest.json"

        return FrontendBuildResult(
            pages=dict(sorted(all_pages.items())),
            assets_dir=assets_dir.as_posix(),
            ssr_dir=ssr_dir.as_posix(),
            manifest_path=manifest_candidate.as_posix(),
            worker_script_path=worker_path.as_posix(),
        )

    @staticmethod
    def _run_vite(cmd: list[str]) -> None:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        except OSError as exc:
            raise CompilationError(f"Failed to execute Vite build command: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise CompilationError(f"Vite build failed (exit {proc.returncode}): {detail}")


__all__ = [
    "FRONTEND_EXTENSIONS",
    "PAGE_EXTENSIONS",
    "FrontendBuildResult",
    "FrontendBundler",
    "ViteBundler",
    "discover_react_pages",
    "extract_static_react_references",
    "validate_react_references",
]
