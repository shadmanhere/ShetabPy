"""Typed parameter binding markers for Header, Cookie, and URL-encoded Form inputs."""

from __future__ import annotations

from dataclasses import dataclass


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
    """Annotated marker declaring a typed URL-encoded form body model."""
