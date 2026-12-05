"""Configuration, remote URL patterns, and build-time manifest types for Image Optimization."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

from shetabpy.exceptions import ConfigurationError

ImageFormat = Literal["image/avif", "image/webp"]

DEFAULT_DEVICE_SIZES: tuple[int, ...] = (640, 750, 828, 1080, 1200, 1920, 2048, 3840)
DEFAULT_IMAGE_SIZES: tuple[int, ...] = (16, 32, 48, 64, 96, 128, 256, 384)
DEFAULT_FORMATS: tuple[ImageFormat, ...] = ("image/avif", "image/webp")


def _glob_to_regex(pattern: str, *, allow_double_star: bool) -> re.Pattern[str]:
    parts: list[str] = ["^"]
    idx = 0
    while idx < len(pattern):
        if allow_double_star and pattern.startswith("**", idx):
            parts.append(".*")
            idx += 2
            continue
        ch = pattern[idx]
        if ch == "*":
            parts.append("[^/]*")
        elif ch == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(ch))
        idx += 1
    parts.append("$")
    return re.compile("".join(parts))


@dataclass(frozen=True, slots=True)
class RemoteImagePattern:
    """Allowlist pattern authorizing remote image optimization URLs."""

    hostname: str
    protocol: Literal["http", "https"] = "https"
    port: str = ""
    pathname: str = "/**"

    def __post_init__(self) -> None:
        if self.protocol not in ("http", "https"):
            raise ConfigurationError(
                f"RemoteImagePattern.protocol must be 'http' or 'https', got {self.protocol!r}."
            )
        if not self.hostname.strip():
            raise ConfigurationError("RemoteImagePattern.hostname must not be empty.")
        if self.port:
            if not self.port.isdigit():
                raise ConfigurationError(
                    f"RemoteImagePattern.port must be numeric, got {self.port!r}."
                )
            port_num = int(self.port)
            if not (1 <= port_num <= 65535):
                raise ConfigurationError(
                    f"RemoteImagePattern.port must be between 1 and 65535, got {self.port!r}."
                )
        if not self.pathname.startswith("/"):
            raise ConfigurationError("RemoteImagePattern.pathname must start with '/'.")

    def matches(self, url: str) -> bool:
        """Return True if *url* matches protocol, hostname, port, and pathname glob."""
        parsed = urlsplit(url)
        if parsed.scheme.lower() != self.protocol:
            return False
        if not parsed.hostname:
            return False

        host_regex = _glob_to_regex(self.hostname.lower(), allow_double_star=True)
        if host_regex.match(parsed.hostname.lower()) is None:
            return False

        if self.port:
            actual_port = str(parsed.port) if parsed.port is not None else ""
            if actual_port != self.port:
                return False
        elif parsed.port is not None:
            return False

        req_path = parsed.path or "/"
        path_regex = _glob_to_regex(self.pathname, allow_double_star=True)
        return path_regex.match(req_path) is not None


@dataclass(frozen=True, slots=True)
class ImageConfig:
    """Instance-scoped configuration for Next.js-style image optimization."""

    endpoint: str = "/_shetab/image"
    source_dirs: tuple[str, ...] = ("public",)
    cache_dir: str = ".shetab/cache/images"
    device_sizes: tuple[int, ...] = DEFAULT_DEVICE_SIZES
    image_sizes: tuple[int, ...] = DEFAULT_IMAGE_SIZES
    formats: tuple[ImageFormat, ...] = DEFAULT_FORMATS
    default_quality: int = 75
    minimum_cache_ttl: int = 60
    dangerously_allow_svg: bool = False
    content_security_policy: str = "script-src 'none'; frame-src 'none'; sandbox;"
    remote_patterns: tuple[RemoteImagePattern, ...] = ()
    max_source_bytes: int = 10 * 1024 * 1024
    max_pixels: int = 40_000_000
    unoptimized: bool = False

    def __post_init__(self) -> None:
        if not self.endpoint.startswith("/") or "?" in self.endpoint or len(self.endpoint) < 2:
            raise ConfigurationError(
                f"ImageConfig.endpoint must start with '/' without query string: {self.endpoint!r}"
            )
        if not self.source_dirs:
            raise ConfigurationError("ImageConfig.source_dirs must contain at least one directory.")
        for entry in self.source_dirs:
            if not entry.strip():
                raise ConfigurationError("ImageConfig.source_dirs entries must not be empty.")
        if not self.cache_dir.strip():
            raise ConfigurationError("ImageConfig.cache_dir must not be empty.")
        if not (1 <= self.default_quality <= 100):
            raise ConfigurationError("ImageConfig.default_quality must be between 1 and 100.")
        if self.minimum_cache_ttl < 0:
            raise ConfigurationError("ImageConfig.minimum_cache_ttl must be non-negative.")
        if self.max_source_bytes < 1:
            raise ConfigurationError("ImageConfig.max_source_bytes must be positive.")
        if self.max_pixels < 1:
            raise ConfigurationError("ImageConfig.max_pixels must be positive.")
        all_sizes = (*self.device_sizes, *self.image_sizes)
        if not all_sizes:
            raise ConfigurationError("ImageConfig must allow at least one width.")
        for width in all_sizes:
            if width < 1:
                raise ConfigurationError(f"Image width must be positive, got {width}.")
        for fmt in self.formats:
            if fmt not in ("image/avif", "image/webp"):
                raise ConfigurationError(
                    f"Unsupported ImageConfig.formats entry {fmt!r}. "
                    "Expected 'image/avif' or 'image/webp'."
                )

    @property
    def allowed_widths(self) -> tuple[int, ...]:
        """Return sorted unique target widths permitted on the optimization endpoint."""
        return tuple(sorted({*self.image_sizes, *self.device_sizes}))


@dataclass(frozen=True, slots=True)
class ImageMetadata:
    """Build-time inspected dimensions and optional LQIP blur preview for a static image."""

    src: str
    width: int
    height: int
    format: str
    blur_data_url: str | None = None


class ImageManifest:
    """Lookup table of pre-inspected local image metadata generated at AOT build time."""

    def __init__(self, entries: Mapping[str, ImageMetadata] | None = None) -> None:
        self._entries: dict[str, ImageMetadata] = dict(entries) if entries is not None else {}

    @property
    def entries(self) -> Mapping[str, ImageMetadata]:
        """Return all indexed image metadata records keyed by normalized `/...` path."""
        return self._entries

    def get(self, src: str) -> ImageMetadata | None:
        """Return ImageMetadata for *src*, normalizing leading `/` if needed."""
        normalized = src if src.startswith("/") else f"/{src.lstrip('/')}"
        return self._entries.get(normalized) or self._entries.get(src)

    def to_dict(self) -> dict[str, dict[str, object]]:
        """Serialize manifest entries to a relative JSON-compatible dictionary."""
        return {
            key: {
                "src": item.src,
                "width": item.width,
                "height": item.height,
                "format": item.format,
                **({"blur_data_url": item.blur_data_url} if item.blur_data_url else {}),
            }
            for key, item in sorted(self._entries.items())
        }

    def write_file(self, path: str | Path) -> Path:
        """Write deterministic JSON manifest to *path*."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        return target

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> ImageManifest:
        """Load ImageManifest from a parsed JSON dictionary."""
        entries: dict[str, ImageMetadata] = {}
        for key, raw_val in raw.items():
            if not isinstance(raw_val, dict):
                continue
            item = cast("dict[str, object]", raw_val)
            w = item.get("width")
            h = item.get("height")
            fmt = item.get("format")
            src = item.get("src", key)
            blur = item.get("blur_data_url")
            if (
                isinstance(w, int)
                and isinstance(h, int)
                and isinstance(fmt, str)
                and isinstance(src, str)
            ):
                entries[key] = ImageMetadata(
                    src=src,
                    width=w,
                    height=h,
                    format=fmt,
                    blur_data_url=blur if isinstance(blur, str) else None,
                )
        return cls(entries)

    @classmethod
    def from_file(cls, path: str | Path) -> ImageManifest:
        """Load ImageManifest from *path*, returning an empty manifest if missing."""
        target = Path(path)
        if not target.is_file():
            return cls()
        try:
            parsed = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigurationError(
                f"Failed to parse image manifest {target.as_posix()!r}: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise ConfigurationError(f"Image manifest {target.as_posix()!r} must be a JSON object.")
        return cls.from_dict(cast("dict[str, object]", parsed))


__all__ = [
    "DEFAULT_DEVICE_SIZES",
    "DEFAULT_FORMATS",
    "DEFAULT_IMAGE_SIZES",
    "ImageConfig",
    "ImageFormat",
    "ImageManifest",
    "ImageMetadata",
    "RemoteImagePattern",
]
