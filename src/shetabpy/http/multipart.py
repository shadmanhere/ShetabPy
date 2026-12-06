"""Raw ASGI 3.0 streaming multipart/form-data parser and UploadedFile abstraction."""

from __future__ import annotations

import asyncio
import re
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from email.message import Message
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, cast
from urllib.parse import unquote
from uuid import uuid4

from shetabpy.core.asgi import Receive
from shetabpy.exceptions import ClientDisconnect, FieldError, HTTPException
from shetabpy.storage.interfaces import ReadableBinaryStream, StorageBackend, StoredObject

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_BOUNDARY_LENGTH = 70


def sanitize_filename(filename: str | None) -> str:
    """Sanitize a client-supplied filename into a safe single-segment basename."""
    if not filename:
        return "upload"
    normalized = filename.replace("\\", "/")
    basename = normalized.rsplit("/", 1)[-1]
    cleaned = "".join(ch for ch in basename if ord(ch) >= 32 and ord(ch) != 127)
    cleaned = _SAFE_FILENAME_RE.sub("_", cleaned).lstrip(".")
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    cleaned = cleaned.strip("_")
    if not cleaned or cleaned in {".", ".."}:
        return "upload"
    if len(cleaned) <= 200:
        return cleaned
    stem = Path(cleaned).stem[:160] or "upload"
    suffix = Path(cleaned).suffix[:32]
    return f"{stem}{suffix}"


def _parse_header_params(raw_value: str) -> tuple[str, dict[str, str]]:
    msg = Message()
    msg["content-type"] = raw_value
    main = msg.get_content_type()
    raw_params = msg.get_params(header="content-type") or []
    params: dict[str, str] = {}
    for key, val in raw_params[1:]:
        lower_key = key.lower()
        if isinstance(val, tuple):
            # RFC 2231 / RFC 5987 tuple: (charset, language, encoded_value)
            charset = val[0] or "utf-8"
            raw_str = val[2]
            params[lower_key] = unquote(raw_str, encoding=charset, errors="replace")
        else:
            params[lower_key] = val
    return (main, params)


def _extract_boundary(content_type: str) -> bytes:
    if not content_type or not content_type.strip():
        raise HTTPException(
            415,
            "Expected 'multipart/form-data' Content-Type header.",
            error_code="unsupported_media_type",
        )
    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type != "multipart/form-data":
        raise HTTPException(
            415,
            f"Expected 'multipart/form-data', got {media_type!r}.",
            error_code="unsupported_media_type",
        )

    _, params = _parse_header_params(content_type)
    boundary = params.get("boundary", "")
    if (
        not boundary
        or len(boundary) > _MAX_BOUNDARY_LENGTH
        or "\r" in boundary
        or "\n" in boundary
        or "\x00" in boundary
    ):
        raise HTTPException(
            400,
            "Invalid or missing multipart boundary.",
            error_code="invalid_multipart",
        )
    try:
        return boundary.encode("latin-1")
    except UnicodeEncodeError as exc:
        raise HTTPException(
            400,
            "Invalid characters in multipart boundary.",
            error_code="invalid_multipart",
        ) from exc


def _parse_content_disposition(raw_value: str) -> tuple[str, str | None]:
    msg = Message()
    msg["content-disposition"] = raw_value
    disp = msg.get_content_disposition()
    if disp != "form-data":
        raise HTTPException(
            400,
            "Multipart part Content-Disposition must be 'form-data'.",
            error_code="invalid_multipart",
        )
    name = msg.get_param("name", header="content-disposition")
    if not isinstance(name, str) or not name:
        raise HTTPException(
            400,
            "Multipart part Content-Disposition is missing 'name'.",
            error_code="invalid_multipart",
        )

    filename: str | None = None
    raw_filename_star = msg.get_param("filename*", header="content-disposition")
    if isinstance(raw_filename_star, tuple):
        charset = raw_filename_star[0] or "utf-8"
        filename = unquote(raw_filename_star[2], encoding=charset, errors="replace")
    elif isinstance(raw_filename_star, str):
        filename = raw_filename_star
    else:
        raw_filename = msg.get_param("filename", header="content-disposition")
        if isinstance(raw_filename, tuple):
            charset = raw_filename[0] or "utf-8"
            filename = unquote(raw_filename[2], encoding=charset, errors="replace")
        elif isinstance(raw_filename, str):
            filename = raw_filename

    return (name, filename)


class UploadedFile:
    """Streamed multipart file backed by SpooledTemporaryFile (RAM -> temp file)."""

    __slots__ = (
        "_closed",
        "_content_type",
        "_field_name",
        "_file",
        "_filename",
        "_size",
        "_spool_threshold",
    )

    def __init__(
        self,
        *,
        filename: str,
        content_type: str = "application/octet-stream",
        field_name: str = "file",
        file: tempfile.SpooledTemporaryFile[bytes] | None = None,
        size: int = 0,
        spool_threshold: int = 1_048_576,
    ) -> None:
        self._filename: str = filename
        self._content_type: str = content_type
        self._field_name: str = field_name
        self._spool_threshold: int = spool_threshold
        self._file: tempfile.SpooledTemporaryFile[bytes] = (
            file
            if file is not None
            else tempfile.SpooledTemporaryFile(max_size=spool_threshold, mode="w+b")  # noqa: SIM115
        )
        self._size: int = size
        self._closed: bool = False

    @property
    def filename(self) -> str:
        """Return the client-reported filename."""
        return self._filename

    @property
    def content_type(self) -> str:
        """Return the part Content-Type media type."""
        return self._content_type

    @property
    def field_name(self) -> str:
        """Return the multipart form field name."""
        return self._field_name

    @property
    def size(self) -> int:
        """Return the total uploaded byte count."""
        return self._size

    @property
    def closed(self) -> bool:
        """Return True if the underlying spooled file has been closed."""
        return self._closed or self._file.closed

    @property
    def rolled_to_disk(self) -> bool:
        """Return True if the spooled file has rolled over onto a temporary disk file."""
        return bool(getattr(self._file, "_rolled", False))

    async def read(self, size: int = -1) -> bytes:
        """Read up to *size* bytes (or all remaining bytes when *size* < 0)."""
        if self.closed:
            raise ValueError("Cannot read from a closed UploadedFile.")
        if self.rolled_to_disk:
            return await asyncio.to_thread(self._file.read, size)
        return self._file.read(size)

    async def seek(self, offset: int) -> int:
        """Reposition the file cursor to *offset*."""
        if self.closed:
            raise ValueError("Cannot seek on a closed UploadedFile.")
        if self.rolled_to_disk:
            return await asyncio.to_thread(self._file.seek, offset)
        return self._file.seek(offset)

    async def chunks(self, chunk_size: int = 65_536) -> AsyncIterator[bytes]:
        """Yield file bytes in *chunk_size* chunks starting from the beginning."""
        if chunk_size < 1:
            raise ValueError("chunk_size must be >= 1.")
        await self.seek(0)
        while True:
            chunk = await self.read(chunk_size)
            if not chunk:
                break
            yield chunk

    async def save(
        self,
        storage: StorageBackend,
        *,
        key: str | None = None,
        prefix: str = "",
    ) -> StoredObject:
        """Stream this file directly into *storage* without loading it all into RAM."""
        if self.closed:
            raise ValueError("Cannot save a closed UploadedFile.")
        await self.seek(0)
        base_key = key if key is not None else f"{uuid4().hex}_{sanitize_filename(self._filename)}"
        clean_prefix = prefix.strip("/")
        target_key = f"{clean_prefix}/{base_key.lstrip('/')}" if clean_prefix else base_key
        stream_view = cast("ReadableBinaryStream", cast("BinaryIO", self._file))
        return await storage.put(target_key, stream_view, content_type=self._content_type)

    async def close(self) -> None:
        """Close the spooled file and delete any temporary disk file."""
        if self._closed:
            return
        self._closed = True
        if self.rolled_to_disk:
            await asyncio.to_thread(self._file.close)
        else:
            self._file.close()

    async def __aenter__(self) -> UploadedFile:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        await self.close()


class MultipartFormData:
    """Parsed multipart/form-data fields and uploaded files with deterministic cleanup."""

    __slots__ = ("fields", "files")

    def __init__(
        self,
        *,
        fields: dict[str, list[str]] | None = None,
        files: dict[str, list[UploadedFile]] | None = None,
    ) -> None:
        self.fields: dict[str, list[str]] = fields if fields is not None else {}
        self.files: dict[str, list[UploadedFile]] = files if files is not None else {}

    def field_map(self) -> dict[str, str]:
        """Return single-value form field dictionary (last value wins)."""
        return {key: vals[-1] for key, vals in self.fields.items() if vals}

    async def close(self) -> None:
        """Close all uploaded files and clean up any spooled temporary files."""
        for file_list in self.files.values():
            for uploaded in file_list:
                with suppress(OSError):
                    await uploaded.close()

    async def __aenter__(self) -> MultipartFormData:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        await self.close()


def _parse_part_headers(raw_header_bytes: bytes) -> tuple[str, str | None, str]:
    try:
        header_text = raw_header_bytes.decode("latin-1")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            400,
            "Invalid encoding in multipart part headers.",
            error_code="invalid_multipart",
        ) from exc

    headers_lower: dict[str, str] = {}
    last_name: str | None = None
    for line in header_text.split("\r\n"):
        if not line:
            continue
        if line[0] in (" ", "\t") and last_name is not None:
            headers_lower[last_name] = f"{headers_lower[last_name]} {line.strip()}"
            continue
        if ":" not in line:
            raise HTTPException(
                400,
                "Malformed header line in multipart part.",
                error_code="invalid_multipart",
            )
        name, _, value = line.partition(":")
        key = name.strip().lower()
        if not key:
            raise HTTPException(
                400,
                "Empty header name in multipart part.",
                error_code="invalid_multipart",
            )
        headers_lower[key] = value.strip()
        last_name = key

    raw_disp = headers_lower.get("content-disposition")
    if raw_disp is None:
        raise HTTPException(
            400,
            "Multipart part is missing Content-Disposition header.",
            error_code="invalid_multipart",
        )
    field_name, filename = _parse_content_disposition(raw_disp)
    raw_ct = headers_lower.get("content-type")
    if raw_ct is not None:
        part_ct = raw_ct.split(";", 1)[0].strip().lower() or "application/octet-stream"
    else:
        part_ct = "application/octet-stream" if filename is not None else "text/plain"
    return (field_name, filename, part_ct)


async def _write_spooled_chunk(
    spooled: tempfile.SpooledTemporaryFile[bytes],
    chunk: bytes,
    *,
    current_size: int,
    spool_threshold: int,
) -> int:
    new_size = current_size + len(chunk)
    if new_size > spool_threshold or getattr(spooled, "_rolled", False):
        await asyncio.to_thread(spooled.write, chunk)
    else:
        spooled.write(chunk)
    return new_size


async def parse_multipart_stream(
    content_type: str,
    receive: Receive,
    *,
    max_body_bytes: int = 1_048_576,
    max_parts: int = 1000,
    max_part_header_bytes: int = 16_384,
    max_field_bytes: int = 1_048_576,
    spool_threshold: int = 1_048_576,
) -> MultipartFormData:
    """Stream and parse an ASGI multipart/form-data body without buffering large files in RAM."""
    boundary = _extract_boundary(content_type)
    dash_boundary = b"--" + boundary
    crlf_boundary = b"\r\n--" + boundary
    keep_tail = len(crlf_boundary)

    fields: dict[str, list[str]] = {}
    files: dict[str, list[UploadedFile]] = {}

    state: str = "PREAMBLE"
    buf = bytearray()
    total_bytes = 0
    stream_ended = False
    part_count = 0

    active_field_name = ""
    active_filename: str | None = None
    active_content_type = "application/octet-stream"
    active_spooled: tempfile.SpooledTemporaryFile[bytes] | None = None
    active_file_size = 0
    active_field_buf: bytearray | None = None

    async def _close_in_progress() -> None:
        nonlocal active_spooled
        if active_spooled is not None:
            with suppress(OSError):
                if getattr(active_spooled, "_rolled", False):
                    await asyncio.to_thread(active_spooled.close)
                else:
                    active_spooled.close()
            active_spooled = None

    async def _finalize_active_part() -> None:
        nonlocal active_spooled, active_field_buf, active_file_size
        if active_filename is not None:
            assert active_spooled is not None
            if getattr(active_spooled, "_rolled", False):
                await asyncio.to_thread(active_spooled.seek, 0)
            else:
                active_spooled.seek(0)
            uploaded = UploadedFile(
                filename=active_filename,
                content_type=active_content_type,
                field_name=active_field_name,
                file=active_spooled,
                size=active_file_size,
                spool_threshold=spool_threshold,
            )
            active_spooled = None
            active_file_size = 0
            files.setdefault(active_field_name, []).append(uploaded)
        else:
            assert active_field_buf is not None
            try:
                decoded = bytes(active_field_buf).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(
                    400,
                    f"Multipart field {active_field_name!r} is not valid UTF-8.",
                    error_code="invalid_multipart",
                ) from exc
            active_field_buf = None
            fields.setdefault(active_field_name, []).append(decoded)

    async def _append_part_bytes(chunk: bytes) -> None:
        nonlocal active_file_size
        if not chunk:
            return
        if active_filename is not None:
            assert active_spooled is not None
            active_file_size = await _write_spooled_chunk(
                active_spooled,
                chunk,
                current_size=active_file_size,
                spool_threshold=spool_threshold,
            )
        else:
            assert active_field_buf is not None
            if len(active_field_buf) + len(chunk) > max_field_bytes:
                raise HTTPException(
                    413,
                    f"Multipart form field {active_field_name!r} exceeds maximum allowed size.",
                    error_code="payload_too_large",
                )
            active_field_buf.extend(chunk)

    async def _read_next_chunk() -> bool:
        nonlocal total_bytes, stream_ended
        if stream_ended:
            return False
        while True:
            event = await receive()
            event_type = event.get("type")
            if event_type == "http.disconnect":
                raise ClientDisconnect("Client disconnected while reading multipart body.")
            if event_type != "http.request":
                continue
            raw_chunk = event.get("body", b"")
            chunk = raw_chunk if isinstance(raw_chunk, bytes) else b""
            total_bytes += len(chunk)
            if total_bytes > max_body_bytes:
                raise HTTPException(
                    413,
                    "Request body exceeds maximum allowed size.",
                    error_code="payload_too_large",
                )
            if chunk:
                buf.extend(chunk)
            if not event.get("more_body", False):
                stream_ended = True
            return True

    try:
        while True:
            if state == "PREAMBLE":
                if buf.startswith(dash_boundary):
                    pos = len(dash_boundary)
                    if len(buf) >= pos + 2:
                        tail = bytes(buf[pos : pos + 2])
                        if tail == b"--":
                            state = "DONE"
                            break
                        if tail == b"\r\n":
                            del buf[: pos + 2]
                            state = "HEADERS"
                            continue
                        raise HTTPException(
                            400,
                            "Malformed initial multipart boundary.",
                            error_code="invalid_multipart",
                        )
                else:
                    idx = buf.find(crlf_boundary)
                    if idx != -1:
                        del buf[: idx + len(crlf_boundary)]
                        state = "BOUNDARY_TAIL"
                        continue
                    if len(buf) > keep_tail:
                        del buf[: len(buf) - keep_tail]

                if not await _read_next_chunk():
                    raise HTTPException(
                        400,
                        "Missing closing multipart boundary.",
                        error_code="invalid_multipart",
                    )

            elif state == "BOUNDARY_TAIL":
                if len(buf) >= 2:
                    tail = bytes(buf[:2])
                    if tail == b"--":
                        state = "DONE"
                        break
                    if tail == b"\r\n":
                        del buf[:2]
                        state = "HEADERS"
                        continue
                    raise HTTPException(
                        400,
                        "Malformed multipart boundary delimiter.",
                        error_code="invalid_multipart",
                    )
                if not await _read_next_chunk():
                    raise HTTPException(
                        400,
                        "Truncated multipart boundary delimiter.",
                        error_code="invalid_multipart",
                    )

            elif state == "HEADERS":
                if buf.startswith(b"\r\n"):
                    raise HTTPException(
                        400,
                        "Multipart part is missing headers.",
                        error_code="invalid_multipart",
                    )
                header_end = buf.find(b"\r\n\r\n")
                if header_end != -1:
                    if header_end > max_part_header_bytes:
                        raise HTTPException(
                            400,
                            "Multipart part headers exceed maximum allowed size.",
                            error_code="invalid_multipart",
                        )
                    part_count += 1
                    if part_count > max_parts:
                        raise HTTPException(
                            400,
                            "Multipart request exceeds maximum number of parts.",
                            error_code="invalid_multipart",
                        )
                    raw_headers = bytes(buf[:header_end])
                    del buf[: header_end + 4]
                    active_field_name, active_filename, active_content_type = _parse_part_headers(
                        raw_headers
                    )
                    if active_filename is not None:
                        active_spooled = tempfile.SpooledTemporaryFile(  # noqa: SIM115
                            max_size=spool_threshold,
                            mode="w+b",
                        )
                        active_file_size = 0
                        active_field_buf = None
                    else:
                        active_spooled = None
                        active_file_size = 0
                        active_field_buf = bytearray()
                    state = "BODY"
                    continue

                if len(buf) > max_part_header_bytes:
                    raise HTTPException(
                        400,
                        "Multipart part headers exceed maximum allowed size.",
                        error_code="invalid_multipart",
                    )
                if not await _read_next_chunk():
                    raise HTTPException(
                        400,
                        "Unexpected end of multipart stream while reading headers.",
                        error_code="invalid_multipart",
                    )

            elif state == "BODY":
                idx = buf.find(crlf_boundary)
                if idx != -1:
                    if idx > 0:
                        await _append_part_bytes(bytes(buf[:idx]))
                    await _finalize_active_part()
                    del buf[: idx + len(crlf_boundary)]
                    state = "BOUNDARY_TAIL"
                    continue

                if len(buf) > keep_tail:
                    flush_len = len(buf) - keep_tail
                    await _append_part_bytes(bytes(buf[:flush_len]))
                    del buf[:flush_len]

                if not await _read_next_chunk():
                    raise HTTPException(
                        400,
                        "Unexpected end of multipart stream before closing boundary.",
                        error_code="invalid_multipart",
                    )
    except BaseException:
        await _close_in_progress()
        for file_list in files.values():
            for uploaded in file_list:
                with suppress(OSError):
                    await uploaded.close()
        raise

    return MultipartFormData(fields=fields, files=files)


def _matches_allowed_type(content_type: str, allowed_types: Sequence[str]) -> bool:
    if not allowed_types:
        return True
    normalized = content_type.split(";", 1)[0].strip().lower()
    for pattern in allowed_types:
        pat = pattern.strip().lower()
        if not pat:
            continue
        if pat == "*/*" or pat == normalized:
            return True
        if pat.endswith("/*") and "/" in normalized:
            pat_major = pat[:-1]
            if normalized.startswith(pat_major):
                return True
    return False


def bind_file_param(
    multipart: MultipartFormData,
    *,
    name: str,
    wire_name: str,
    is_multi: bool,
    required: bool,
    has_default: bool,
    default: object,
    max_bytes: int | None = None,
    allowed_types: tuple[str, ...] = (),
) -> object:
    """Bind and validate one UploadedFile or list[UploadedFile] route parameter."""
    del name
    candidates = multipart.files.get(wire_name, [])
    if not candidates:
        if required:
            msg = f"Missing required uploaded file {wire_name!r}."
            raise HTTPException(
                422,
                msg,
                error_code="validation_error",
                errors=(FieldError(loc=("file", wire_name), message=msg, type="missing"),),
            )
        return default if has_default else None

    for item in candidates:
        if max_bytes is not None and item.size > max_bytes:
            msg = f"Uploaded file {wire_name!r} exceeds maximum allowed size of {max_bytes} bytes."
            raise HTTPException(
                422,
                msg,
                error_code="validation_error",
                errors=(FieldError(loc=("file", wire_name), message=msg, type="file_too_large"),),
            )
        if allowed_types and not _matches_allowed_type(item.content_type, allowed_types):
            msg = f"Uploaded file {wire_name!r} has disallowed Content-Type {item.content_type!r}."
            raise HTTPException(
                422,
                msg,
                error_code="validation_error",
                errors=(
                    FieldError(
                        loc=("file", wire_name),
                        message=msg,
                        type="invalid_content_type",
                    ),
                ),
            )

    if is_multi:
        return list(candidates)
    return candidates[-1]
