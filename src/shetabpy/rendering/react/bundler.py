"""React page discovery, AST reference validation, and Vite bundler adapter."""

from __future__ import annotations

import ast
import inspect
import json
import os
import subprocess
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from shetabpy.core.metadata import RouteDefinition
from shetabpy.exceptions import CompilationError, ConfigurationError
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
    const html = renderPage(req.component, req.props || {});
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
    refs = extract_static_react_references(routes)
    for route_def, comp_name in refs:
        normalized = comp_name.strip("/")
        if normalized not in pages:
            raise CompilationError(
                f"Route {route_def.method} {route_def.normalized_path!r} references missing "
                f"React page {comp_name!r} in {config.pages_dir!r}."
            )
    return pages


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


def _relative_import_specifier(from_dir: Path, target_file: Path) -> str:
    rel = Path(os.path.relpath(target_file.resolve(), from_dir.resolve())).as_posix()
    if not rel.startswith("."):
        return f"./{rel}"
    return rel


class ViteBundler:
    """Vite-backed FrontendBundler building client hydration and SSR bundles."""

    def build(
        self,
        config: ReactConfig,
        *,
        output_dir: Path,
        pages: Mapping[str, str],
    ) -> FrontendBuildResult:
        """Run `vite build` (client + manifest) and `vite build --ssr`, writing worker.mjs."""
        if not pages:
            raise ConfigurationError(f"No React page components found under {config.pages_dir!r}.")

        frontend_dir = Path(config.frontend_dir)
        vite_js = _find_vite_entrypoint(frontend_dir)

        entries_dir = output_dir / ".vite-entries"
        entries_dir.mkdir(parents=True, exist_ok=True)
        assets_dir = output_dir / "assets"
        ssr_dir = output_dir / "ssr"

        client_inputs: dict[str, str] = {}
        ssr_imports: list[str] = []
        ssr_map_entries: list[str] = []

        for idx, (comp_name, page_rel_path) in enumerate(sorted(pages.items())):
            page_path = Path(page_rel_path)
            import_spec = _relative_import_specifier(entries_dir, page_path)
            safe_slug = comp_name.replace("/", "__").replace(".", "_")
            hydrate_file = entries_dir / f"hydrate_{safe_slug}.tsx"
            hydrate_file.write_text(
                f"""import React from "react";
import {{ hydrateRoot }} from "react-dom/client";
import PageComponent from {json.dumps(import_spec)};

class ShetabErrorBoundary extends React.Component<
  {{ children: React.ReactNode }},
  {{ hasError: boolean }}
> {{
  constructor(props: {{ children: React.ReactNode }}) {{
    super(props);
    this.state = {{ hasError: false }};
  }}
  static getDerivedStateFromError() {{
    return {{ hasError: true }};
  }}
  render() {{
    if (this.state.hasError) {{
      return React.createElement("div", {{ className: "shetab-error" }}, "Render Error");
    }}
    return this.props.children;
  }}
}}

const rootEl = document.getElementById("root");
const propsEl = document.getElementById("__shetab_props__");
const props = propsEl && propsEl.textContent ? JSON.parse(propsEl.textContent) : {{}};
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
                    "class ShetabErrorBoundary extends React.Component<",
                    "  { children: React.ReactNode },",
                    "  { hasError: boolean }",
                    "> {",
                    "  constructor(props: { children: React.ReactNode }) {",
                    "    super(props);",
                    "    this.state = { hasError: false };",
                    "  }",
                    "  static getDerivedStateFromError() {",
                    "    return { hasError: true };",
                    "  }",
                    "  render() {",
                    "    if (this.state.hasError) {",
                    '      return React.createElement("div", { className: "shetab-error" }, "Render Error");',  # noqa: E501
                    "    }",
                    "    return this.props.children;",
                    "  }",
                    "}",
                    "",
                    "const PAGES: Record<string, React.ComponentType<Record<string, unknown>>> = {",
                    *ssr_map_entries,
                    "};",
                    "",
                    "export function renderPage(componentName: string, props: Record<string, unknown>): string {",  # noqa: E501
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

        vite_config_file = entries_dir / "vite.config.mjs"
        vite_config_file.write_text(
            f"""import {{ defineConfig }} from "vite";
import path from "node:path";
import {{ fileURLToPath }} from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const clientInputs = {json.dumps(client_inputs_rel, indent=2)};

export default defineConfig(({{ isSsrBuild }}) => ({{
  base: {json.dumps(base_url)},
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
    external: ["react", "react-dom", "react-dom/server"],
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
            pages=dict(sorted(pages.items())),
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
