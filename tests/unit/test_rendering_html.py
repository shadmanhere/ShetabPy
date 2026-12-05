"""Unit tests for Native Python HTML primitives, escaping, streaming, and error pages."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import cast

import pytest

from shetabpy import (
    HTML,
    SafeHTML,
    StreamingHTMLResponse,
    escape_html,
    html_format,
    safe_html,
    safe_json_for_script,
)
from shetabpy.core.asgi import ASGIEvent, HTTPScope
from shetabpy.exceptions import RenderError
from shetabpy.rendering.html import dispatch_python_html_result, render_html_error_page


def _make_scope(path: str = "/") -> HTTPScope:
    return {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": path,
        "query_string": b"",
        "headers": (),
    }


async def _empty_receive() -> ASGIEvent:
    return {"type": "http.disconnect"}


def test_safe_html_distinction_and_composition() -> None:
    trusted = safe_html("<strong>Hello</strong>")
    assert isinstance(trusted, SafeHTML)
    assert trusted.value == "<strong>Hello</strong>"
    assert str(trusted) == "<strong>Hello</strong>"
    assert trusted.__html__() == "<strong>Hello</strong>"
    assert bool(trusted) is True
    assert len(trusted) == len("<strong>Hello</strong>")
    assert trusted != "<strong>Hello</strong>"
    assert trusted == SafeHTML("<strong>Hello</strong>")
    assert hash(trusted) == hash(SafeHTML("<strong>Hello</strong>"))

    # Plain strings concatenated with SafeHTML are auto-escaped.
    combined = trusted + " <script>alert(1)</script>"
    assert isinstance(combined, SafeHTML)
    assert combined.value == "<strong>Hello</strong> &lt;script&gt;alert(1)&lt;/script&gt;"

    prefixed = "<em>raw</em> " + trusted
    assert isinstance(prefixed, SafeHTML)
    assert prefixed.value == "&lt;em&gt;raw&lt;/em&gt; <strong>Hello</strong>"

    joined = safe_html(", ").join([trusted, "<bad>", safe_html("<i>ok</i>")])
    assert joined.value == "<strong>Hello</strong>, &lt;bad&gt;, <i>ok</i>"

    with pytest.raises(TypeError):
        SafeHTML(cast("str", 123))


def test_escape_html_and_html_format() -> None:
    assert escape_html("<img src=x onerror=alert(1)>").value == (
        "&lt;img src=x onerror=alert(1)&gt;"
    )
    trusted = safe_html("<span>Safe</span>")
    assert escape_html(trusted) is trusted

    class _CustomMarkup:
        def __html__(self) -> str:
            return "<b>Hook</b>"

    assert escape_html(_CustomMarkup()).value == "<b>Hook</b>"

    formatted = html_format(
        '<div data-name="{name}">{badge} — {user}</div>',
        name='a"b',
        badge=safe_html('<span class="ok">OK</span>'),
        user="<script>evil()</script>",
    )
    assert isinstance(formatted, SafeHTML)
    assert formatted.value == (
        '<div data-name="a&quot;b"><span class="ok">OK</span> — '
        "&lt;script&gt;evil()&lt;/script&gt;</div>"
    )


def test_safe_json_for_script_escapes_breakout_sequences() -> None:
    payload = {"html": "</script><script>alert('&')</script>\u2028\u2029"}
    rendered = safe_json_for_script(payload)
    assert isinstance(rendered, SafeHTML)
    assert "</script>" not in rendered.value
    assert "<" not in rendered.value
    assert ">" not in rendered.value
    assert "&" not in rendered.value
    assert "\\u003c/script\\u003e" in rendered.value
    assert "\\u0026" in rendered.value
    assert "\\u2028" in rendered.value
    assert "\\u2029" in rendered.value


async def test_html_response_headers_status_and_cookies() -> None:
    resp = HTML(
        safe_html("<h1>Created</h1>"),
        status_code=201,
        headers={"X-Custom": "yes"},
    )
    resp.set_cookie("session", "abc", httponly=True, secure=True, samesite="lax")

    events: list[dict[str, object]] = []

    async def send(message: dict[str, object]) -> None:
        events.append(message)

    await resp(_make_scope("/"), _empty_receive, send)
    assert len(events) == 2
    assert events[0]["type"] == "http.response.start"
    assert events[0]["status"] == 201
    raw_headers = cast("list[tuple[bytes, bytes]]", events[0]["headers"])
    header_pairs = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in raw_headers]
    assert ("content-type", "text/html; charset=utf-8") in header_pairs
    assert ("x-custom", "yes") in header_pairs
    assert any(k == "set-cookie" and "session=abc" in v for k, v in header_pairs)
    assert events[1]["body"] == b"<h1>Created</h1>"


async def test_streaming_html_response_sync_and_async() -> None:
    async def async_chunks() -> AsyncIterator[bytes | str | SafeHTML]:
        yield "<!DOCTYPE html>"
        yield safe_html("<body>")
        yield b"hello"
        yield safe_html("</body>")

    stream_resp = StreamingHTMLResponse(async_chunks(), status_code=200)
    events: list[dict[str, object]] = []

    async def send_async(message: dict[str, object]) -> None:
        events.append(message)

    await stream_resp(_make_scope("/stream"), _empty_receive, send_async)
    assert events[0]["status"] == 200
    raw_headers = cast("list[tuple[bytes, bytes]]", events[0]["headers"])
    assert (b"content-type", b"text/html; charset=utf-8") in raw_headers
    body = b"".join(cast("bytes", evt["body"]) for evt in events[1:])
    assert body == b"<!DOCTYPE html><body>hello</body>"

    def sync_chunks() -> Iterator[bytes | str | SafeHTML]:
        yield safe_html("<p>")
        yield "sync"
        yield b"</p>"

    sync_resp = StreamingHTMLResponse(sync_chunks())
    sync_events: list[dict[str, object]] = []

    async def send_sync(message: dict[str, object]) -> None:
        sync_events.append(message)

    await sync_resp(_make_scope("/sync-stream"), _empty_receive, send_sync)
    sync_body = b"".join(cast("bytes", evt["body"]) for evt in sync_events[1:])
    assert sync_body == b"<p>sync</p>"


async def test_dispatch_python_html_rejects_raw_strings() -> None:
    async def noop_send(message: dict[str, object]) -> None:
        del message

    with pytest.raises(RenderError, match="unsupported type 'str'"):
        await dispatch_python_html_result(
            "<h1>raw</h1>",
            _make_scope("/"),
            _empty_receive,
            noop_send,
            200,
        )


def test_render_html_error_page_escapes_content_and_gates_debug() -> None:
    prod_html = render_html_error_page(
        404,
        "Missing <script>alert(1)</script>",
        code="not_found",
        debug_detail=None,
    ).decode("utf-8")
    assert "<title>404 - Missing &lt;script&gt;alert(1)&lt;/script&gt;</title>" in prod_html
    assert "<script>alert(1)</script>" not in prod_html
    assert "<code>not_found</code>" in prod_html
    assert "<pre>" not in prod_html

    dev_html = render_html_error_page(
        500,
        "Internal Server Error",
        code="internal_server_error",
        debug_detail="ValueError: <bad>",
    ).decode("utf-8")
    assert "<pre>ValueError: &lt;bad&gt;</pre>" in dev_html
