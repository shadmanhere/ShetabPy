"""Typed parameter binding markers for Query, Header, Cookie, Form, and File inputs."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Query:
    """Annotated marker declaring a typed HTTP query parameter with optional wire alias."""

    alias: str | None = None


@dataclass(frozen=True, slots=True)
class Header:
    """Annotated marker declaring a typed HTTP request header parameter."""

    alias: str | None = None


@dataclass(frozen=True, slots=True)
class Cookie:
    """Annotated marker declaring a typed HTTP request cookie parameter."""

    alias: str | None = None


@dataclass(frozen=True, slots=True)
class Form:
    """Annotated marker declaring a typed form body model or scalar form field."""

    alias: str | None = None


@dataclass(frozen=True, slots=True)
class File:
    """Annotated marker declaring multipart file upload constraints and optional field alias."""

    alias: str | None = None
    max_bytes: int | None = None
    allowed_types: Sequence[str] = ()

    def __post_init__(self) -> None:
        if self.alias is not None and not self.alias.strip():
            raise ValueError("File.alias must not be empty.")
        if self.max_bytes is not None and self.max_bytes < 1:
            raise ValueError(f"File.max_bytes must be >= 1, got {self.max_bytes}.")
        normalized_types = tuple(
            item.strip().lower() for item in self.allowed_types if item.strip()
        )
        object.__setattr__(self, "allowed_types", normalized_types)
