"""Native Python HTML primitives, safe escaping helpers, and HTML error pages."""

from __future__ import annotations

import html
import string
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from typing import cast

from pydantic_core import to_json

from shetabpy.core.asgi import HTTPScope, Receive, Send, send_html_bytes
from shetabpy.core.metadata import RenderMode
from shetabpy.exceptions import FieldError, RenderError
from shetabpy.http.response import HTMLResponse, Response, StreamingResponse


class SafeHTML:
    """Immutable container marking trusted HTML markup distinct from plain strings."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"SafeHTML requires a str, got {type(value).__name__}.")
        self._value: str = value

    @property
    def value(self) -> str:
        """Return the underlying trusted HTML string."""
        return self._value

    def __html__(self) -> str:
        """Return the trusted HTML string for __html__ protocol interoperability."""
        return self._value

    def __str__(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"SafeHTML({self._value!r})"

    def __len__(self) -> int:
        return len(self._value)

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SafeHTML):
            return self._value == other._value
        return NotImplemented

    def __hash__(self) -> int:
        return hash((SafeHTML, self._value))

    def __add__(self, other: SafeHTML | str) -> SafeHTML:
        if isinstance(other, SafeHTML):
            return SafeHTML(self._value + other._value)
        if isinstance(other, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            return SafeHTML(self._value + html.escape(other, quote=True))
        return NotImplemented

    def __radd__(self, other: str) -> SafeHTML:
        if isinstance(other, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            return SafeHTML(html.escape(other, quote=True) + self._value)
        return NotImplemented

    def join(self, parts: Iterable[SafeHTML | str]) -> SafeHTML:
        """Join *parts* with this SafeHTML separator, escaping plain strings."""
        escaped_parts = [
            part._value if isinstance(part, SafeHTML) else html.escape(str(part), quote=True)
            for part in parts
        ]
        return SafeHTML(self._value.join(escaped_parts))


def safe_html(value: str) -> SafeHTML:
    """Explicitly mark a developer-authored HTML string as SafeHTML."""
    return SafeHTML(value)


def escape_html(value: object) -> SafeHTML:
    """Escape *value* into SafeHTML unless it already implements trusted markup."""
    if isinstance(value, SafeHTML):
        return value
    html_hook = getattr(value, "__html__", None)
    if callable(html_hook):
        return SafeHTML(str(html_hook()))
    return SafeHTML(html.escape(str(value), quote=True))


class _SafeHTMLFormatter(string.Formatter):
    def format_field(self, value: object, format_spec: str) -> str:
        if isinstance(value, SafeHTML):
            if not format_spec:
                return value.value
            return html.escape(format(value.value, format_spec), quote=True)
        html_hook = getattr(value, "__html__", None)
        if callable(html_hook) and not format_spec:
            return str(html_hook())
        return html.escape(format(value, format_spec), quote=True)


_SAFE_HTML_FORMATTER = _SafeHTMLFormatter()


def html_format(template: str, *args: object, **kwargs: object) -> SafeHTML:
    """Format an HTML template string, auto-escaping untrusted arguments."""
    return SafeHTML(_SAFE_HTML_FORMATTER.format(template, *args, **kwargs))


def safe_json_for_script(value: object) -> SafeHTML:
    """Serialize *value* as JSON safe for embedding inside HTML <script> tags."""
    raw_json = to_json(value).decode("utf-8")
    escaped = (
        raw_json.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return SafeHTML(escaped)


class HTML(HTMLResponse):
    """Native Python HTML response accepting HTML strings or SafeHTML markup."""

    def __init__(
        self,
        content: str | SafeHTML,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        raw_html = content.value if isinstance(content, SafeHTML) else content
        super().__init__(raw_html, status_code=status_code, headers=headers)


class StreamingHTMLResponse(StreamingResponse):
    """Chunked ASGI streaming HTML response supporting bytes, str, and SafeHTML chunks."""

    def __init__(
        self,
        content: AsyncIterator[bytes | str | SafeHTML] | Iterator[bytes | str | SafeHTML],
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        media_type: str = "text/html; charset=utf-8",
    ) -> None:
        super().__init__(
            cast("AsyncIterator[bytes | str] | Iterator[bytes | str]", content),
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )

    @staticmethod
    def _encode_chunk(chunk: bytes | str | SafeHTML) -> bytes:
        if isinstance(chunk, SafeHTML):
            return chunk.value.encode("utf-8")
        if isinstance(chunk, str):
            return chunk.encode("utf-8")
        return chunk


async def dispatch_python_html_result(
    result: object,
    scope: HTTPScope,
    receive: Receive,
    send: Send,
    status_code: int,
) -> None:
    """Dispatch a route result produced in `python` render mode."""
    if isinstance(result, Response):
        await result(scope, receive, send)
        return
    if isinstance(result, SafeHTML):
        await send_html_bytes(send, status_code, result.value.encode("utf-8"))
        return
    raise RenderError(
        f"Route with render='python' returned unsupported type {type(result).__name__!r}. "
        "Return HTML(...), SafeHTML(...), HTMLResponse(...), StreamingHTMLResponse(...), "
        "or another Response subclass."
    )


class PythonHTMLRenderer:
    """Built-in RenderEngine for Native Python HTML responses."""

    mode: RenderMode = "python"

    async def render(
        self,
        value: object,
        *,
        scope: HTTPScope,
        receive: Receive,
        send: Send,
        status_code: int,
    ) -> None:
        """Render a Python HTML response or SafeHTML value over ASGI."""
        await dispatch_python_html_result(value, scope, receive, send, status_code)


def render_html_error_page(
    status: int,
    message: str,
    *,
    code: str | None = None,
    request_id: str | None = None,
    errors: Sequence[FieldError] | None = None,
    debug_detail: str | None = None,
) -> bytes:
    """Render an auto-escaped standalone HTML error page for rendered routes."""
    escaped_msg = html.escape(message, quote=True)
    code_block = (
        f'<p class="code">Code: <code>{html.escape(code, quote=True)}</code></p>'
        if code is not None
        else ""
    )
    request_id_block = (
        f'<p class="request-id">Request ID: <code>{html.escape(request_id, quote=True)}</code></p>'
        if request_id is not None
        else ""
    )
    errors_block = ""
    if errors:
        error_items = "".join(
            f"<li><code>{html.escape('.'.join(str(p) for p in item.loc), quote=True)}</code>: "
            f"{html.escape(item.message, quote=True)}</li>"
            for item in errors
        )
        errors_block = f'<ul class="errors">{error_items}</ul>'
    detail_block = (
        f"<pre>{html.escape(debug_detail, quote=True)}</pre>" if debug_detail is not None else ""
    )
    document = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"  <title>{status} - {escaped_msg}</title>\n"
        "  <style>"
        "body{font-family:system-ui,-apple-system,sans-serif;margin:3rem auto;"
        "max-width:44rem;padding:0 1.25rem;color:#111827;background:#f9fafb;line-height:1.5}"
        "main{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:1.5rem 2rem}"
        "h1{margin:0 0 .5rem;font-size:1.5rem}"
        ".code,.request-id{color:#4b5563;font-size:.9rem}"
        ".errors{margin:.75rem 0;padding-left:1.25rem;color:#991b1b;font-size:.92rem}"
        "pre{background:#111827;color:#f3f4f6;padding:1rem;border-radius:6px;overflow-x:auto}"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        "  <main>\n"
        f"    <h1>{status} &mdash; {escaped_msg}</h1>\n"
        f"    {code_block}\n"
        f"    {request_id_block}\n"
        f"    {errors_block}\n"
        f"    {detail_block}\n"
        "  </main>\n"
        "</body>\n"
        "</html>\n"
    )
    return document.encode("utf-8")


__all__ = [
    "HTML",
    "PythonHTMLRenderer",
    "SafeHTML",
    "StreamingHTMLResponse",
    "dispatch_python_html_result",
    "escape_html",
    "html_format",
    "render_html_error_page",
    "safe_html",
    "safe_json_for_script",
]
