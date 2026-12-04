"""Unit tests for raw ASGI Request and Response abstractions."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest

from shetabpy import (
    HTMLResponse,
    HTTPException,
    HTTPScope,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Request,
    Response,
    StreamingResponse,
)
from shetabpy.core.asgi import ASGIEvent


def _make_scope(
    *,
    method: str = "POST",
    path: str = "/items",
    query: bytes = b"q=hello&tag=a&tag=b",
    headers: tuple[tuple[bytes, bytes], ...] = (
        (b"content-type", b"application/json"),
        (b"cookie", b"sid=42"),
    ),
) -> HTTPScope:
    return {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "query_string": query,
        "headers": headers,
    }


async def test_request_body_json_query_cookies_and_size_limit() -> None:
    events: list[ASGIEvent] = [
        {"type": "http.request", "body": b'{"ok":', "more_body": True},
        {"type": "http.request", "body": b"true}", "more_body": False},
    ]

    async def receive() -> ASGIEvent:
        return events.pop(0)

    req = Request(_make_scope(), receive, path_params={"id": "7"}, max_body_bytes=64)
    assert req.method == "POST"
    assert req.path == "/items"
    assert req.path_params == {"id": "7"}
    assert req.cookies == {"sid": "42"}
    assert req.query_params == {"q": "hello", "tag": "b"}
    assert req.query_param_list("tag") == ["a", "b"]
    assert await req.json() == {"ok": True}
    # Cached on second read.
    assert await req.text() == '{"ok":true}'

    async def big_receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"x" * 20, "more_body": False}

    small_req = Request(_make_scope(), big_receive, max_body_bytes=10)
    with pytest.raises(HTTPException) as exc_info:
        await small_req.body()
    assert exc_info.value.status_code == 413


async def test_request_form_parsing_and_media_type_check() -> None:
    async def form_receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"name=Ada+Lovelace&role=admin", "more_body": False}

    req = Request(
        _make_scope(headers=((b"content-type", b"application/x-www-form-urlencoded"),)),
        form_receive,
    )
    assert await req.form() == {"name": "Ada Lovelace", "role": "admin"}

    bad_req = Request(_make_scope(headers=((b"content-type", b"application/json"),)), form_receive)
    with pytest.raises(HTTPException) as exc_info:
        await bad_req.form()
    assert exc_info.value.status_code == 415


async def test_responses_redirect_cookies_and_streaming() -> None:
    async def receive() -> ASGIEvent:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def capture(resp: Response) -> list[dict[str, object]]:
        sent: list[dict[str, object]] = []

        async def send(msg: dict[str, object]) -> None:
            sent.append(msg)

        await resp(_make_scope(method="GET"), receive, send)
        return sent

    json_msgs = await capture(JSONResponse({"a": 1}, status_code=201))
    assert json_msgs[0]["status"] == 201
    assert json_msgs[1]["body"] == b'{"a":1}'

    text_resp = PlainTextResponse("hi")
    text_resp.set_cookie("c", "v")
    text_resp.delete_cookie("old")
    text_msgs = await capture(text_resp)
    assert text_msgs[1]["body"] == b"hi"
    assert len(text_resp.headers.getlist("set-cookie")) == 2

    html_msgs = await capture(HTMLResponse("<p>ok</p>"))
    assert html_msgs[1]["body"] == b"<p>ok</p>"

    redir_msgs = await capture(RedirectResponse("/next", status_code=302))
    assert redir_msgs[0]["status"] == 302
    with pytest.raises(ValueError, match="control character"):
        RedirectResponse("/bad\r\nX-Evil: 1")

    async def async_gen() -> AsyncIterator[bytes]:
        yield b"one-"
        yield b"two"

    stream_msgs = await capture(StreamingResponse(async_gen(), media_type="text/plain"))
    assert [m["body"] for m in stream_msgs[1:]] == [b"one-", b"two", b""]
    assert stream_msgs[1]["more_body"] is True
    assert stream_msgs[-1]["more_body"] is False

    def sync_gen() -> Iterator[str]:
        yield "alpha"
        yield "beta"

    sync_msgs = await capture(StreamingResponse(sync_gen(), media_type="text/plain"))
    assert [m["body"] for m in sync_msgs[1:]] == [b"alpha", b"beta", b""]
