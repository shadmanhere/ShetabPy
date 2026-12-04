"""Dependency injection scopes and PEP 695 Inject[T] typing marker."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, get_args, get_origin


class Scope(StrEnum):
    """Lifetime scopes supported by ShetabPy dependency injection."""

    TRANSIENT = "transient"
    REQUEST = "request"
    APPLICATION = "application"


class _InjectMarker:
    """Internal sentinel marker distinguishing DI parameters from HTTP inputs."""

    def __repr__(self) -> str:
        return "Inject"


_INJECT_MARKER = _InjectMarker()

type Inject[T] = Annotated[T, _INJECT_MARKER]


def extract_inject_type(annotation: object) -> tuple[bool, object]:
    """Return (True, target_type) if *annotation* is Inject[T], else (False, annotation)."""
    origin = get_origin(annotation)
    if origin is Inject:
        args = get_args(annotation)
        if args:
            return (True, args[0])
        return (False, annotation)

    if origin is Annotated:
        args = get_args(annotation)
        if not args:
            return (False, annotation)
        if any(meta is _INJECT_MARKER for meta in args[1:]):
            return (True, args[0])
        nested_is_inject, nested_target = extract_inject_type(args[0])
        if nested_is_inject:
            return (True, nested_target)

    return (False, annotation)
