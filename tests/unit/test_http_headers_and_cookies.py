"""Unit tests for HTTP Headers, MutableHeaders, and secure cookie handling."""

from __future__ import annotations

import pytest

from shetabpy.http import Headers, MutableHeaders, format_set_cookie, parse_cookies


def test_headers_case_insensitive_and_multi_value() -> None:
    headers = Headers(
        [
            (b"Content-Type", b"application/json"),
            (b"X-Tag", b"one"),
            (b"x-tag", b"two"),
        ]
    )
    assert headers["content-type"] == "application/json"
    assert "CONTENT-TYPE" in headers
    assert headers["x-tag"] == "two"
    assert headers.getlist("X-Tag") == ["one", "two"]
    assert len(headers) == 2


def test_mutable_headers_preserves_multiple_set_cookie_and_rejects_newlines() -> None:
    headers = MutableHeaders({"X-App": "ShetabPy"})
    headers.append("Set-Cookie", "a=1; Path=/")
    headers.append("Set-Cookie", "b=2; Path=/")
    headers.setdefault("x-app", "Ignored")

    assert headers.get("x-app") == "ShetabPy"
    assert headers.getlist("set-cookie") == ["a=1; Path=/", "b=2; Path=/"]

    with pytest.raises(ValueError, match="control character"):
        headers.set("X-Bad", "val\r\nInjected: 1")


def test_parse_cookies_and_secure_set_cookie_formatting() -> None:
    parsed = parse_cookies('session=abc123; theme="dark"; empty=; badpair')
    assert parsed == {"session": "abc123", "theme": "dark", "empty": ""}

    default_cookie = format_set_cookie("sid", "xyz", max_age=3600)
    assert default_cookie == "sid=xyz; Path=/; Max-Age=3600; Secure; HttpOnly; SameSite=Lax"

    with pytest.raises(ValueError, match="secure=True"):
        format_set_cookie("sid", "xyz", secure=False, samesite="none")

    with pytest.raises(ValueError, match="control character"):
        format_set_cookie("sid", "xyz\nSet-Cookie: evil=1")
