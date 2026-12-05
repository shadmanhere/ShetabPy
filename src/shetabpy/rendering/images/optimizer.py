"""Pillow image optimization engine, disk cache, SSRF/traversal guards, and ASGI responder."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import ipaddress
import os
import socket
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from shetabpy.core.asgi import ASGIHeader, HTTPScope, Receive, Send, extract_header
from shetabpy.exceptions import ConfigurationError, HTTPException
from shetabpy.rendering.images.types import (
    ImageConfig,
    ImageManifest,
    ImageMetadata,
    RemoteImagePattern,
)

IMAGE_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif", ".bmp", ".tiff"}
)

_FORMAT_TO_MIME: dict[str, str] = {
    "AVIF": "image/avif",
    "WEBP": "image/webp",
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
}


def import_pillow() -> tuple[object, object, object]:
    """Import PIL Image, ImageOps, and features, or raise ConfigurationError."""
    try:
        image_mod = importlib.import_module("PIL.Image")
        ops_mod = importlib.import_module("PIL.ImageOps")
        features_mod = importlib.import_module("PIL.features")
    except ImportError as exc:
        raise ConfigurationError(
            "Image optimization requires the optional 'images' extra. "
            "Install it with: uv add 'shetabpy[images]' (or pip install pillow)."
        ) from exc
    return (image_mod, ops_mod, features_mod)


def supports_avif() -> bool:
    """Return True if Pillow's runtime supports encoding AVIF images."""
    try:
        image_mod, _, features_mod = import_pillow()
    except ConfigurationError:
        return False
    check_fn = getattr(features_mod, "check", None)
    if callable(check_fn) and bool(check_fn("avif")):
        return True
    save_map = getattr(image_mod, "SAVE", None)
    return isinstance(save_map, dict) and "AVIF" in save_map


def supports_webp() -> bool:
    """Return True if Pillow's runtime supports encoding WebP images."""
    try:
        image_mod, _, features_mod = import_pillow()
    except ConfigurationError:
        return False
    check_fn = getattr(features_mod, "check", None)
    if callable(check_fn) and bool(check_fn("webp")):
        return True
    save_map = getattr(image_mod, "SAVE", None)
    return isinstance(save_map, dict) and "WEBP" in save_map


def negotiate_output_format(
    accept_header: str | None,
    source_pil_format: str,
    config: ImageConfig,
    *,
    explicit_format: str | None = None,
) -> tuple[str, str]:
    """Select `(pil_format, mime_type)` based on client `Accept` and config."""
    if explicit_format is not None:
        normalized_fmt = explicit_format.lower()
        mapping = {
            "avif": ("AVIF", "image/avif"),
            "webp": ("WEBP", "image/webp"),
            "jpeg": ("JPEG", "image/jpeg"),
            "jpg": ("JPEG", "image/jpeg"),
            "png": ("PNG", "image/png"),
        }
        chosen = mapping.get(normalized_fmt)
        if chosen is None:
            raise HTTPException(
                400,
                f"Unsupported target image format {explicit_format!r}.",
                error_code="invalid_image_format",
            )
        return chosen

    accept_lower = (accept_header or "").lower()
    if "image/avif" in config.formats and "image/avif" in accept_lower and supports_avif():
        return ("AVIF", "image/avif")
    if "image/webp" in config.formats and "image/webp" in accept_lower and supports_webp():
        return ("WEBP", "image/webp")

    upper_src = source_pil_format.upper()
    if upper_src in _FORMAT_TO_MIME:
        return (upper_src, _FORMAT_TO_MIME[upper_src])
    return ("PNG", "image/png")


def resolve_local_image(raw_url: str, source_dirs: Sequence[str | Path]) -> Path | None:
    """Resolve a project-local image path safely within *source_dirs*, preventing traversal."""
    if not raw_url or raw_url.startswith(("http://", "https://", "//")):
        return None
    unquoted = unquote(raw_url)
    if "\x00" in unquoted or "\\" in unquoted:
        return None
    clean_rel = unquoted.lstrip("/")
    if not clean_rel:
        return None
    parts = [part for part in clean_rel.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        return None

    for raw_dir in source_dirs:
        root = Path(raw_dir).resolve()
        candidate = root.joinpath(*parts)
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(root) and resolved.is_file():
            return resolved
    return None


def _is_public_ip(raw_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    return bool(ip.is_global) and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_remote_url(raw_url: str, patterns: Sequence[RemoteImagePattern]) -> str:
    """Verify *raw_url* matches an allowlisted RemoteImagePattern and is not an internal IP."""
    parsed = urlsplit(raw_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "Invalid remote image URL.", error_code="invalid_image_url")

    if not any(pattern.matches(raw_url) for pattern in patterns):
        raise HTTPException(
            400,
            f"Remote image host {parsed.hostname!r} is not allowed in ImageConfig.remote_patterns.",
            error_code="remote_image_forbidden",
        )

    port_num = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(parsed.hostname, port_num, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise HTTPException(
            502,
            f"Failed to resolve remote image host {parsed.hostname!r}.",
            error_code="remote_image_dns_error",
        ) from exc

    if not addr_info:
        raise HTTPException(
            400,
            f"Remote image host {parsed.hostname!r} did not resolve to any address.",
            error_code="remote_image_dns_error",
        )

    for _family, _socktype, _proto, _canonname, sockaddr in addr_info:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if not _is_public_ip(raw_ip):
            raise HTTPException(
                400,
                "Remote image URL resolves to a restricted or non-public network address.",
                error_code="ssrf_blocked",
            )
    return raw_url


def _fetch_remote_image_bytes(
    url: str,
    *,
    max_bytes: int,
    timeout_seconds: float = 10.0,
) -> bytes:
    req = UrlRequest(url, headers={"User-Agent": "ShetabPy-ImageOptimizer/1.0"})
    try:
        with urlopen(req, timeout=timeout_seconds) as resp:
            data = resp.read(max_bytes + 1)
    except OSError as exc:
        raise HTTPException(
            502,
            f"Failed to fetch remote image: {exc}",
            error_code="remote_image_fetch_failed",
        ) from exc
    if len(data) > max_bytes:
        raise HTTPException(
            413,
            "Remote image exceeds ImageConfig.max_source_bytes.",
            error_code="image_too_large",
        )
    return data


def optimize_image_bytes(
    source_bytes: bytes,
    *,
    width: int,
    quality: int,
    target_pil_format: str,
    max_pixels: int = 40_000_000,
) -> tuple[bytes, str]:
    """Decode *source_bytes*, apply EXIF rotation + downscale resize, and encode target bytes."""
    from PIL import Image, ImageOps

    with Image.open(BytesIO(source_bytes)) as opened:
        w, h = opened.size
        if w * h > max_pixels:
            raise HTTPException(
                400,
                f"Image pixel count ({w * h}) exceeds maximum allowed ({max_pixels}).",
                error_code="image_too_large",
            )
        src_format = (opened.format or "PNG").upper()
        work_img = ImageOps.exif_transpose(opened)

        if work_img.width > width:
            target_height = max(1, round(work_img.height * (width / work_img.width)))
            resized = work_img.resize(  # pyright: ignore[reportUnknownMemberType]
                (width, target_height),
                Image.Resampling.LANCZOS,
            )
        else:
            resized = work_img

        out_fmt = target_pil_format.upper()
        if out_fmt == "JPEG" and resized.mode not in ("RGB", "L"):
            resized = resized.convert("RGB")
        elif out_fmt in ("WEBP", "AVIF") and resized.mode not in ("RGB", "RGBA"):
            if "A" in resized.getbands() or resized.mode == "P":
                resized = resized.convert("RGBA")
            else:
                resized = resized.convert("RGB")

        out_buf = BytesIO()
        if out_fmt == "PNG":
            resized.save(out_buf, format="PNG", optimize=True)
        elif out_fmt == "GIF":
            resized.save(out_buf, format="GIF")
        elif out_fmt == "JPEG":
            resized.save(out_buf, format="JPEG", quality=quality, optimize=True)
        else:
            resized.save(out_buf, format=out_fmt, quality=quality)

        if resized is not work_img:
            resized.close()
        if work_img is not opened:
            work_img.close()

        return (out_buf.getvalue(), src_format)


def _inspect_source_format(source_bytes: bytes) -> str:
    from PIL import Image

    with Image.open(BytesIO(source_bytes)) as opened:
        return (opened.format or "PNG").upper()


def generate_blur_data_url(file_path: Path, *, size: int = 8) -> str:
    """Generate a compact base64 WebP/PNG LQIP data URI for *file_path*."""
    from PIL import Image, ImageOps

    with Image.open(file_path) as opened:
        work = ImageOps.exif_transpose(opened)
        thumb = work.copy()
        thumb.thumbnail((size, size), Image.Resampling.LANCZOS)
        if thumb.mode not in ("RGB", "RGBA"):
            thumb = thumb.convert("RGBA" if "A" in thumb.getbands() else "RGB")
        fmt = "WEBP" if supports_webp() else "PNG"
        mime = "image/webp" if fmt == "WEBP" else "image/png"
        buf = BytesIO()
        thumb.save(buf, format=fmt, quality=40)
        thumb.close()
        if work is not opened:
            work.close()
        encoded = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:{mime};base64,{encoded}"


def build_image_manifest(
    config: ImageConfig,
    output_dir: Path,
    *,
    generate_blur: bool = True,
) -> ImageManifest:
    """Scan *config.source_dirs* for static images and emit `image-manifest.json`."""
    import_pillow()
    from PIL import Image, ImageOps

    entries: dict[str, ImageMetadata] = {}
    for raw_dir in config.source_dirs:
        root = Path(raw_dir)
        if not root.is_dir():
            continue
        resolved_root = root.resolve()
        for dirpath, dirnames, filenames in os.walk(resolved_root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                fpath = Path(dirpath) / fname
                if fpath.suffix.lower() not in IMAGE_FILE_EXTENSIONS:
                    continue
                rel_posix = "/" + fpath.relative_to(resolved_root).as_posix()
                if rel_posix in entries:
                    continue
                with Image.open(fpath) as opened:
                    work = ImageOps.exif_transpose(opened)
                    width, height = work.size
                    fmt = (opened.format or fpath.suffix.lstrip(".")).upper()
                    if work is not opened:
                        work.close()
                blur_uri = generate_blur_data_url(fpath) if generate_blur else None
                entries[rel_posix] = ImageMetadata(
                    src=rel_posix,
                    width=width,
                    height=height,
                    format=fmt,
                    blur_data_url=blur_uri,
                )

    manifest = ImageManifest(entries)
    manifest.write_file(output_dir / "image-manifest.json")
    return manifest


def _is_svg_bytes(data: bytes, path_or_url: str) -> bool:
    if urlsplit(path_or_url).path.lower().endswith(".svg"):
        return True
    head = data[:256].lstrip().lower()
    return head.startswith(b"<svg") or head.startswith(b"<?xml")


def _etag_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    return any(part.strip() in ("*", etag) for part in header_value.split(","))


@dataclass(frozen=True, slots=True)
class _CacheReadResult:
    data: bytes
    etag: str
    mime: str
    cache_status: str


def _prepare_source_and_format(
    raw_url: str,
    config: ImageConfig,
    accept_header: str | None,
    explicit_format: str | None,
) -> tuple[bytes, str, str, str, str]:
    local_path = resolve_local_image(raw_url, config.source_dirs)
    if local_path is not None:
        stat = local_path.stat()
        if stat.st_size > config.max_source_bytes:
            raise HTTPException(
                413,
                "Image file exceeds ImageConfig.max_source_bytes.",
                error_code="image_too_large",
            )
        source_bytes = local_path.read_bytes()
        source_id = f"local:{raw_url}:{stat.st_mtime_ns}:{stat.st_size}"
    elif raw_url.startswith(("http://", "https://")):
        validated = validate_remote_url(raw_url, config.remote_patterns)
        source_bytes = _fetch_remote_image_bytes(validated, max_bytes=config.max_source_bytes)
        src_hash = hashlib.sha256(source_bytes).hexdigest()
        source_id = f"remote:{validated}:{src_hash}"
    else:
        raise HTTPException(404, f"Image {raw_url!r} not found.", error_code="image_not_found")

    if _is_svg_bytes(source_bytes, raw_url):
        if not config.dangerously_allow_svg:
            raise HTTPException(
                400,
                "SVG optimization is disabled by default; set "
                "ImageConfig(dangerously_allow_svg=True) to allow SVGs.",
                error_code="svg_not_allowed",
            )
        return (source_bytes, source_id, "SVG", "image/svg+xml", "SVG")

    src_fmt = _inspect_source_format(source_bytes)
    target_pil_fmt, target_mime = negotiate_output_format(
        accept_header,
        src_fmt,
        config,
        explicit_format=explicit_format,
    )
    return (source_bytes, source_id, target_pil_fmt, target_mime, src_fmt)


def _read_cached_bytes(cache_file: Path, mime: str) -> _CacheReadResult | None:
    if not cache_file.is_file():
        return None
    data = cache_file.read_bytes()
    etag = f'"{hashlib.sha256(data).hexdigest()[:24]}"'
    return _CacheReadResult(data=data, etag=etag, mime=mime, cache_status="HIT")


def _encode_and_store_cache(
    source_bytes: bytes,
    *,
    width: int,
    quality: int,
    target_pil_fmt: str,
    target_mime: str,
    max_pixels: int,
    cache_file: Path,
) -> _CacheReadResult:
    existing = _read_cached_bytes(cache_file, target_mime)
    if existing is not None:
        return existing

    encoded, _ = optimize_image_bytes(
        source_bytes,
        width=width,
        quality=quality,
        target_pil_format=target_pil_fmt,
        max_pixels=max_pixels,
    )
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(cache_file.parent), prefix=".img_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
        os.replace(tmp_name, cache_file)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    etag = f'"{hashlib.sha256(encoded).hexdigest()[:24]}"'
    return _CacheReadResult(data=encoded, etag=etag, mime=target_mime, cache_status="MISS")


class ImageOptimizerResponder:
    """ASGI responder handling on-demand resizing, format negotiation, and disk caching."""

    def __init__(self, config: ImageConfig | None = None) -> None:
        self._config: ImageConfig = config if config is not None else ImageConfig()
        self._allowed_widths: frozenset[int] = frozenset(self._config.allowed_widths)
        self._cache_dir: Path = Path(self._config.cache_dir)
        self._inflight_locks: dict[str, asyncio.Lock] = {}

    @property
    def config(self) -> ImageConfig:
        """Return ImageConfig associated with this responder."""
        return self._config

    def _lock_for_key(self, key: str) -> asyncio.Lock:
        lock = self._inflight_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._inflight_locks[key] = lock
        return lock

    async def try_serve(self, scope: HTTPScope, receive: Receive, send: Send) -> bool:
        """Handle *scope* if its path matches `config.endpoint`; return False otherwise."""
        del receive
        if scope["path"] != self._config.endpoint:
            return False

        method = scope["method"].upper()
        if method not in ("GET", "HEAD"):
            raise HTTPException(
                405,
                f"Method {method} not allowed for {self._config.endpoint!r}.",
                headers={"Allow": "GET, HEAD"},
                error_code="method_not_allowed",
            )

        qs = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=False)
        raw_url_list = qs.get("url")
        raw_w_list = qs.get("w")
        if not raw_url_list or not raw_w_list:
            raise HTTPException(
                400,
                "Image optimization requires 'url' and 'w' query parameters.",
                error_code="missing_image_params",
            )

        raw_url = raw_url_list[-1]
        try:
            width = int(raw_w_list[-1])
        except ValueError as exc:
            raise HTTPException(
                400,
                f"Invalid integer width {raw_w_list[-1]!r}.",
                error_code="invalid_image_width",
            ) from exc
        if width not in self._allowed_widths:
            raise HTTPException(
                400,
                f"Width {width} is not in configured allowed image sizes.",
                error_code="disallowed_image_width",
            )

        raw_q_list = qs.get("q")
        if raw_q_list:
            try:
                quality = int(raw_q_list[-1])
            except ValueError as exc:
                raise HTTPException(
                    400,
                    f"Invalid integer quality {raw_q_list[-1]!r}.",
                    error_code="invalid_image_quality",
                ) from exc
            if not (1 <= quality <= 100):
                raise HTTPException(
                    400,
                    "Image quality 'q' must be between 1 and 100.",
                    error_code="invalid_image_quality",
                )
        else:
            quality = self._config.default_quality

        raw_fmt_list = qs.get("f")
        explicit_format = raw_fmt_list[-1] if raw_fmt_list else None
        accept_header = extract_header(scope, b"accept")

        await asyncio.to_thread(import_pillow)
        source_bytes, source_id, target_pil_fmt, target_mime, _ = await asyncio.to_thread(
            _prepare_source_and_format,
            raw_url,
            self._config,
            accept_header,
            explicit_format,
        )

        if target_pil_fmt == "SVG":
            etag = f'"{hashlib.sha256(source_bytes).hexdigest()[:24]}"'
            headers: list[ASGIHeader] = [
                (b"content-type", b"image/svg+xml"),
                (b"content-length", str(len(source_bytes)).encode("ascii")),
                (
                    b"content-security-policy",
                    self._config.content_security_policy.encode("latin-1"),
                ),
                (b"content-disposition", b'attachment; filename="image.svg"'),
                (b"x-content-type-options", b"nosniff"),
                (b"etag", etag.encode("latin-1")),
                (
                    b"cache-control",
                    f"public, max-age={self._config.minimum_cache_ttl}".encode("ascii"),
                ),
            ]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send(
                {
                    "type": "http.response.body",
                    "body": b"" if method == "HEAD" else source_bytes,
                    "more_body": False,
                }
            )
            return True

        key_material = f"{source_id}|w={width}|q={quality}|fmt={target_pil_fmt}"
        cache_key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
        ext = target_pil_fmt.lower()
        cache_file = self._cache_dir / f"{cache_key}.{ext}"

        cached = await asyncio.to_thread(_read_cached_bytes, cache_file, target_mime)
        if cached is None:
            lock = self._lock_for_key(cache_key)
            async with lock:
                cached = await asyncio.to_thread(
                    _encode_and_store_cache,
                    source_bytes,
                    width=width,
                    quality=quality,
                    target_pil_fmt=target_pil_fmt,
                    target_mime=target_mime,
                    max_pixels=self._config.max_pixels,
                    cache_file=cache_file,
                )

        if_none_match = extract_header(scope, b"if-none-match")
        ttl = self._config.minimum_cache_ttl
        common_headers: list[ASGIHeader] = [
            (b"etag", cached.etag.encode("latin-1")),
            (b"vary", b"Accept"),
            (b"cache-control", f"public, max-age={ttl}".encode("ascii")),
            (b"x-shetab-image-cache", cached.cache_status.encode("ascii")),
        ]
        if _etag_matches(if_none_match, cached.etag):
            await send({"type": "http.response.start", "status": 304, "headers": common_headers})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return True

        resp_headers: list[ASGIHeader] = [
            (b"content-type", cached.mime.encode("latin-1")),
            (b"content-length", str(len(cached.data)).encode("ascii")),
            *common_headers,
        ]
        await send({"type": "http.response.start", "status": 200, "headers": resp_headers})
        await send(
            {
                "type": "http.response.body",
                "body": b"" if method == "HEAD" else cached.data,
                "more_body": False,
            }
        )
        return True


def serialize_image_manifest_dict(manifest: ImageManifest) -> Mapping[str, object]:
    """Return a JSON-ready view of *manifest* for AOT manifests."""
    return manifest.to_dict()


__all__ = [
    "IMAGE_FILE_EXTENSIONS",
    "ImageOptimizerResponder",
    "build_image_manifest",
    "generate_blur_data_url",
    "import_pillow",
    "negotiate_output_format",
    "optimize_image_bytes",
    "resolve_local_image",
    "supports_avif",
    "supports_webp",
    "validate_remote_url",
]
