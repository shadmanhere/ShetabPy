"""Declarative routing, matching, and build-time route registry primitives."""

from shetabpy.core.metadata import (
    ControllerMetadata,
    HTTPMethod,
    ParamSpec,
    RouteDefinition,
    RouteMetadata,
)
from shetabpy.routing.decorators import (
    DELETE,
    GET,
    HEAD,
    PATCH,
    POST,
    PUT,
    Controller,
    ControllerDecorator,
    RouteDecorator,
    get_controller_metadata,
    get_route_metadata,
    route,
)
from shetabpy.routing.matching import (
    MatchResult,
    RouteMatcher,
    extract_path_param_names,
    join_paths,
    normalize_path,
    structural_path_key,
)
from shetabpy.routing.registry import RouteRegistry, build_route_definition
from shetabpy.routing.router import Router, RouterEntry

__all__ = [
    "DELETE",
    "GET",
    "HEAD",
    "PATCH",
    "POST",
    "PUT",
    "Controller",
    "ControllerDecorator",
    "ControllerMetadata",
    "HTTPMethod",
    "MatchResult",
    "ParamSpec",
    "RouteDecorator",
    "RouteDefinition",
    "RouteMatcher",
    "RouteMetadata",
    "RouteRegistry",
    "Router",
    "RouterEntry",
    "build_route_definition",
    "extract_path_param_names",
    "get_controller_metadata",
    "get_route_metadata",
    "join_paths",
    "normalize_path",
    "route",
    "structural_path_key",
]
