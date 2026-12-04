"""Case-insensitive HTTP header views and secure cookie parsing/formatting."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from typing import Literal, cast

from shetabpy.core.asgi import ASGIHeader

SameSite = Literal["lax", "strict", "none"]


def _reject_header_newlines(value: str, label: str) -> str:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(f"Invalid control character in {label}.")
    return value


class Headers(Mapping[str, str]):
    """Immutable, case-insensitive view over ASGI request headers."""

    __slots__ = ("_items", "_raw")

    def __init__(self, raw_headers: Iterable[ASGIHeader] = ()) -> None:
        raw_tuple = tuple(raw_headers)
        self._raw: tuple[ASGIHeader, ...] = raw_tuple
        self._items: tuple[tuple[str, str], ...] = tuple(
            (name.decode("latin-1").lower(), value.decode("latin-1")) for name, value in raw_tuple
        )

    @property
    def raw(self) -> tuple[ASGIHeader, ...]:
        """Return underlying raw ASGI header tuples."""
        return self._raw

    def __getitem__(self, key: str) -> str:
        lowered = key.lower()
        for name, value in reversed(self._items):
            if name == lowered:
                return value
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        seen: set[str] = set()
        for name, _ in self._items:
            if name not in seen:
                seen.add(name)
                yield name

    def __len__(self) -> int:
        return len({name for name, _ in self._items})

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        lowered = key.lower()
        return any(name == lowered for name, _ in self._items)

    def getlist(self, key: str) -> list[str]:
        """Return all values matching *key* case-insensitively in order."""
        lowered = key.lower()
        return [value for name, value in self._items if name == lowered]

    def items_list(self) -> tuple[tuple[str, str], ...]:
        """Return all header pairs preserving duplicates."""
        return self._items


class MutableHeaders:
    """Mutable case-insensitive HTTP response headers supporting multi-value entries."""

    __slots__ = ("_headers",)

    def __init__(self, initial: Mapping[str, str] | Iterable[ASGIHeader] | None = None) -> None:
        self._headers: list[ASGIHeader] = []
        if initial is None:
            return
        if isinstance(initial, Mapping):
            mapping_initial = cast("Mapping[str, str]", initial)
            for name, value in mapping_initial.items():
                self.set(name, value)
        else:
            for raw_name, raw_val in initial:
                self._headers.append((raw_name.lower(), raw_val))

    def get(self, key: str, default: str | None = None) -> str | None:
        """Return the last header value matching *key*, or *default*."""
        target = key.lower().encode("latin-1")
        for name, value in reversed(self._headers):
            if name == target:
                return value.decode("latin-1")
        return default

    def getlist(self, key: str) -> list[str]:
        """Return all header values matching *key*."""
        target = key.lower().encode("latin-1")
        return [value.decode("latin-1") for name, value in self._headers if name == target]

    def contains(self, key: str) -> bool:
        """Return True if *key* is present."""
        target = key.lower().encode("latin-1")
        return any(name == target for name, _ in self._headers)

    def set(self, key: str, value: str) -> None:
        """Set *key* to *value*, replacing any existing entries for *key*."""
        clean_key = _reject_header_newlines(key.strip().lower(), "header name")
        clean_val = _reject_header_newlines(value, "header value")
        target = clean_key.encode("latin-1")
        encoded_val = clean_val.encode("latin-1")
        self._headers = [(n, v) for n, v in self._headers if n != target]
        self._headers.append((target, encoded_val))

    def setdefault(self, key: str, value: str) -> None:
        """Set *key* to *value* only if *key* is not already present."""
        if not self.contains(key):
            self.set(key, value)

    def append(self, key: str, value: str) -> None:
        """Append a header entry without replacing existing entries (e.g. Set-Cookie)."""
        clean_key = _reject_header_newlines(key.strip().lower(), "header name")
        clean_val = _reject_header_newlines(value, "header value")
        self._headers.append((clean_key.encode("latin-1"), clean_val.encode("latin-1")))

    def remove(self, key: str) -> None:
        """Remove all entries matching *key*."""
        target = key.lower().encode("latin-1")
        self._headers = [(n, v) for n, v in self._headers if n != target]

    def to_asgi(self) -> list[ASGIHeader]:
        """Return a copy of the ASGI header list."""
        return list(self._headers)


def parse_cookies(cookie_header: str | None) -> dict[str, str]:
    """Parse an HTTP Cookie header string into a key-value dictionary."""
    if not cookie_header:
        return {}
    cookies: dict[str, str] = {}
    for chunk in cookie_header.split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        clean_name = name.strip()
        if not clean_name:
            continue
        clean_val = value.strip()
        if len(clean_val) >= 2 and clean_val[0] == '"' and clean_val[-1] == '"':
            clean_val = clean_val[1:-1]
        cookies[clean_name] = clean_val
    return cookies


def format_set_cookie(
    key: str,
    value: str,
    *,
    max_age: int | None = None,
    path: str = "/",
    domain: str | None = None,
    secure: bool = True,
    httponly: bool = True,
    samesite: SameSite = "lax",
) -> str:
    """Format a Set-Cookie header value with secure defaults and injection checks."""
    clean_key = _reject_header_newlines(key.strip(), "cookie name")
    if not clean_key or ";" in clean_key or "=" in clean_key:
        raise ValueError(f"Invalid cookie name {key!r}.")
    clean_val = _reject_header_newlines(value, "cookie value")
    if ";" in clean_val:
        raise ValueError("Cookie value must not contain ';'.")
    if samesite == "none" and not secure:
        raise ValueError("Cookies with SameSite='none' must have secure=True.")

    parts: list[str] = [f"{clean_key}={clean_val}"]
    if path:
        parts.append(f"Path={_reject_header_newlines(path, 'cookie path')}")
    if domain is not None:
        parts.append(f"Domain={_reject_header_newlines(domain, 'cookie domain')}")
    if max_age is not None:
        parts.append(f"Max-Age={max_age}")
    if secure:
        parts.append("Secure")
    if httponly:
        parts.append("HttpOnly")
    samesite_title = {"lax": "Lax", "strict": "Strict", "none": "None"}[samesite]
    parts.append(f"SameSite={samesite_title}")
    return "; ".join(parts)
