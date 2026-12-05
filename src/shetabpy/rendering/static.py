"""Secure raw ASGI 3.0 static file responder and prefix mount configuration."""

from __future__ import annotations

import asyncio
import mimetypes
from collections.abc import Sequence
from dataclasses import dataclass
from email.utils import formatdate
from pathlib import Path
from typing import BinaryIO
from urllib.parse import unquote

from shetabpy.core.asgi import ASGIHeader, HTTPScope, Receive, Send, extract_header
from shetabpy.exceptions import ConfigurationError, HTTPException

_WEB_MIME_TYPES: dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".ico": "image/x-icon",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".txt": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
    ".webp": "image/webp",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".xml": "application/xml; charset=utf-8",
}


def guess_content_type(file_path: Path) -> str:
    """Return an explicit Content-Type header value for *file_path*."""
    suffix = file_path.suffix.lower()
    explicit = _WEB_MIME_TYPES.get(suffix)
    if explicit is not None:
        return explicit
    guessed, _ = mimetypes.guess_type(file_path.name)
    if guessed is None:
        return "application/octet-stream"
    if guessed.startswith("text/") and "charset=" not in guessed:
        return f"{guessed}; charset=utf-8"
    return guessed


def _etag_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    for raw_tag in header_value.split(","):
        candidate = raw_tag.strip()
        if candidate in ("*", etag):
            return True
    return False


def _normalize_mount_prefix(prefix: str) -> str:
    if not prefix or not prefix.startswith("/"):
        raise ConfigurationError(f"Static mount url_prefix must start with '/': {prefix!r}")
    if "?" in prefix or "#" in prefix or ".." in prefix.split("/"):
        raise ConfigurationError(f"Invalid static mount url_prefix {prefix!r}.")
    segments = [seg for seg in prefix.split("/") if seg]
    return "/" if not segments else "/" + "/".join(segments)


@dataclass(frozen=True, slots=True)
class StaticMount:
    """Configuration mounting a local directory under a URL prefix."""

    url_prefix: str
    directory: str
    html: bool = False
    cache_control: str = "public, max-age=3600"
    immutable: bool = False

    def __post_init__(self) -> None:
        normalized = _normalize_mount_prefix(self.url_prefix)
        if normalized != self.url_prefix:
            object.__setattr__(self, "url_prefix", normalized)
        if not self.directory.strip():
            raise ConfigurationError("StaticMount directory must not be empty.")


async def serve_static_file(
    file_path: Path,
    scope: HTTPScope,
    send: Send,
    *,
    cache_control: str = "public, max-age=3600",
    immutable: bool = False,
    chunk_size: int = 65536,
) -> None:
    """Serve *file_path* over raw ASGI 3.0 with ETag, 304, Cache-Control, and HEAD support."""
    method = scope["method"].upper()
    if method not in ("GET", "HEAD"):
        raise HTTPException(
            405,
            f"Method {scope['method']} not allowed for {scope['path']!r}.",
            headers={"Allow": "GET, HEAD"},
            error_code="method_not_allowed",
        )

    stat_res = await asyncio.to_thread(file_path.stat)
    etag = f'W/"{stat_res.st_size:x}-{stat_res.st_mtime_ns:x}"'
    effective_cc = "public, max-age=31536000, immutable" if immutable else cache_control
    last_modified = formatdate(stat_res.st_mtime, usegmt=True)

    if _etag_matches(extract_header(scope, b"if-none-match"), etag):
        headers_304: list[ASGIHeader] = [
            (b"etag", etag.encode("ascii")),
            (b"cache-control", effective_cc.encode("latin-1")),
            (b"last-modified", last_modified.encode("ascii")),
        ]
        await send({"type": "http.response.start", "status": 304, "headers": headers_304})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return

    content_type = guess_content_type(file_path)
    headers: list[ASGIHeader] = [
        (b"content-type", content_type.encode("latin-1")),
        (b"content-length", str(stat_res.st_size).encode("ascii")),
        (b"etag", etag.encode("ascii")),
        (b"cache-control", effective_cc.encode("latin-1")),
        (b"last-modified", last_modified.encode("ascii")),
    ]
    await send({"type": "http.response.start", "status": 200, "headers": headers})

    if method == "HEAD":
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        return

    if stat_res.st_size <= chunk_size:
        data = await asyncio.to_thread(file_path.read_bytes)
        await send({"type": "http.response.body", "body": data, "more_body": False})
        return

    handle: BinaryIO = await asyncio.to_thread(file_path.open, "rb")
    try:
        while True:
            chunk = await asyncio.to_thread(handle.read, chunk_size)
            if not chunk:
                break
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
    finally:
        await asyncio.to_thread(handle.close)
    await send({"type": "http.response.body", "body": b"", "more_body": False})


class StaticFileResponder:
    """Serves files from configured StaticMounts with canonical traversal guards."""

    def __init__(
        self,
        mounts: Sequence[StaticMount] = (),
        *,
        chunk_size: int = 65536,
    ) -> None:
        ordered = sorted(mounts, key=lambda m: len(m.url_prefix), reverse=True)
        self._mounts: tuple[tuple[StaticMount, Path], ...] = tuple(
            (mount, Path(mount.directory).resolve()) for mount in ordered
        )
        self._chunk_size: int = chunk_size

    @property
    def mounts(self) -> tuple[StaticMount, ...]:
        """Return configured mounts ordered by longest prefix match first."""
        return tuple(mount for mount, _ in self._mounts)

    def _resolve_target(self, mount: StaticMount, root: Path, raw_rel: str) -> Path | None:
        unquoted = unquote(raw_rel)
        if "\x00" in unquoted or "\\" in unquoted:
            return None
        parts = [part for part in unquoted.split("/") if part]
        if any(part in (".", "..") for part in parts):
            return None

        candidate = root.joinpath(*parts) if parts else root
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if not resolved.is_relative_to(root):
            return None

        if resolved.is_dir():
            if not mount.html:
                return None
            index_path = resolved / "index.html"
            try:
                resolved_index = index_path.resolve()
            except OSError:
                return None
            if not resolved_index.is_relative_to(root) or not resolved_index.is_file():
                return None
            return resolved_index

        if not resolved.is_file():
            return None
        return resolved

    async def try_serve(self, scope: HTTPScope, receive: Receive, send: Send) -> bool:
        """Attempt to serve *scope['path']* from configured mounts; return True if handled."""
        del receive
        req_path = scope["path"]
        for mount, root in self._mounts:
            if mount.url_prefix == "/":
                raw_rel = req_path.lstrip("/")
            elif req_path == mount.url_prefix:
                raw_rel = ""
            elif req_path.startswith(mount.url_prefix + "/"):
                raw_rel = req_path[len(mount.url_prefix) + 1 :]
            else:
                continue

            target = self._resolve_target(mount, root, raw_rel)
            if target is None:
                continue

            await serve_static_file(
                target,
                scope,
                send,
                cache_control=mount.cache_control,
                immutable=mount.immutable,
                chunk_size=self._chunk_size,
            )
            return True
        return False


__all__ = ["StaticFileResponder", "StaticMount", "guess_content_type", "serve_static_file"]
