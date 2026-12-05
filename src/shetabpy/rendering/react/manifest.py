"""Vite asset manifest parser and HTML script/stylesheet tag builder."""

from __future__ import annotations

import html
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from shetabpy.exceptions import ConfigurationError


@dataclass(frozen=True, slots=True)
class AssetEntry:
    """Single entry inside a Vite client build manifest."""

    file: str
    css: tuple[str, ...] = ()
    imports: tuple[str, ...] = ()
    is_entry: bool = False
    src: str | None = None
    name: str | None = None


class AssetManifest:
    """Loads Vite manifest.json and resolves JS/CSS asset tags for React pages."""

    def __init__(self, entries: Mapping[str, AssetEntry] | None = None) -> None:
        self._entries: dict[str, AssetEntry] = dict(entries) if entries is not None else {}

    @property
    def entries(self) -> Mapping[str, AssetEntry]:
        """Return parsed manifest entries keyed by Vite entry key."""
        return self._entries

    @classmethod
    def from_dict(cls, raw_data: Mapping[str, object]) -> AssetManifest:
        """Construct an AssetManifest from a parsed Vite manifest dictionary."""
        entries: dict[str, AssetEntry] = {}
        for key, raw_val in raw_data.items():
            if not isinstance(raw_val, dict):
                continue
            item = cast("dict[str, object]", raw_val)
            raw_file = item.get("file")
            if not isinstance(raw_file, str) or not raw_file:
                continue
            raw_css = item.get("css", ())
            css = (
                tuple(c for c in cast("list[object]", raw_css) if isinstance(c, str))
                if isinstance(raw_css, list)
                else ()
            )
            raw_imports = item.get("imports", ())
            imports = (
                tuple(i for i in cast("list[object]", raw_imports) if isinstance(i, str))
                if isinstance(raw_imports, list)
                else ()
            )
            is_entry = bool(item.get("isEntry", False))
            raw_src = item.get("src")
            src = raw_src if isinstance(raw_src, str) else None
            raw_name = item.get("name")
            name = raw_name if isinstance(raw_name, str) else None
            entries[key] = AssetEntry(
                file=raw_file.lstrip("/"),
                css=tuple(c.lstrip("/") for c in css),
                imports=imports,
                is_entry=is_entry,
                src=src,
                name=name,
            )
        return cls(entries)

    @classmethod
    def from_assets_dir(cls, assets_dir: str | Path) -> AssetManifest:
        """Load Vite manifest from `.vite/manifest.json` or `manifest.json` if present."""
        base = Path(assets_dir)
        for candidate in (base / ".vite" / "manifest.json", base / "manifest.json"):
            if candidate.is_file():
                try:
                    parsed = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise ConfigurationError(
                        f"Failed to parse Vite asset manifest {candidate.as_posix()!r}: {exc}"
                    ) from exc
                if not isinstance(parsed, dict):
                    raise ConfigurationError(
                        f"Vite asset manifest {candidate.as_posix()!r} must be a JSON object."
                    )
                return cls.from_dict(cast("dict[str, object]", parsed))
        return cls()

    def _find_entry_key(self, component_or_key: str) -> str | None:
        if component_or_key in self._entries:
            return component_or_key
        normalized = component_or_key.strip("/").replace("\\", "/")
        for key, entry in self._entries.items():
            if entry.is_entry and entry.name == normalized:
                return key
        for key, entry in self._entries.items():
            if not entry.is_entry:
                continue
            stem = Path(key).stem
            if stem == normalized or key.endswith(f"/{normalized}"):
                return key
        return None

    def resolve_page_assets(self, component_or_key: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return `(js_files, css_files)` for *component_or_key* including transitive CSS."""
        entry_key = self._find_entry_key(component_or_key)
        if entry_key is None:
            return ((), ())

        css_files: list[str] = []
        css_seen: set[str] = set()
        visited: set[str] = set()

        def _collect_css(key: str) -> None:
            if key in visited:
                return
            visited.add(key)
            entry = self._entries.get(key)
            if entry is None:
                return
            for imp in entry.imports:
                _collect_css(imp)
            for css_file in entry.css:
                if css_file not in css_seen:
                    css_seen.add(css_file)
                    css_files.append(css_file)

        _collect_css(entry_key)
        root_entry = self._entries[entry_key]
        return ((root_entry.file,), tuple(css_files))

    def render_tags(
        self,
        component_or_key: str,
        *,
        assets_url_prefix: str = "/_shetab/assets",
    ) -> tuple[str, str]:
        """Return `(head_css_tags, body_js_tags)` HTML snippets for *component_or_key*."""
        js_files, css_files = self.resolve_page_assets(component_or_key)
        prefix = assets_url_prefix.rstrip("/")
        css_tags = "\n".join(
            f'  <link rel="stylesheet" href="{html.escape(f"{prefix}/{c}", quote=True)}">'
            for c in css_files
        )
        js_tags = "\n".join(
            f'  <script type="module" src="{html.escape(f"{prefix}/{j}", quote=True)}"></script>'
            for j in js_files
        )
        return (css_tags, js_tags)


__all__ = ["AssetEntry", "AssetManifest"]
