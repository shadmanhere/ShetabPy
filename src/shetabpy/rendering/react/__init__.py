"""React SSR, Vite asset bundling, and persistent Node.js runtime integration."""

from shetabpy.rendering.react.bundler import (
    FRONTEND_EXTENSIONS,
    PAGE_EXTENSIONS,
    FrontendBuildResult,
    FrontendBundler,
    ViteBundler,
    discover_react_pages,
    extract_static_react_references,
    validate_react_references,
)
from shetabpy.rendering.react.manifest import AssetEntry, AssetManifest
from shetabpy.rendering.react.renderer import ReactRenderer
from shetabpy.rendering.react.routing import (
    FILE_ROUTE_EXTENSIONS,
    FileRoute,
    FileRoutingManifest,
    build_file_route_handlers,
    discover_file_routes,
    filter_unshadowed_file_routes,
)
from shetabpy.rendering.react.runtime import NodeSSRPool, NodeSSRWorker
from shetabpy.rendering.react.ssg import (
    DynamicSSGEngine,
    SSGPageRecord,
    generate_static_pages,
    generate_static_pages_async,
)
from shetabpy.rendering.react.types import React, ReactConfig

__all__ = [
    "FILE_ROUTE_EXTENSIONS",
    "FRONTEND_EXTENSIONS",
    "PAGE_EXTENSIONS",
    "AssetEntry",
    "AssetManifest",
    "DynamicSSGEngine",
    "FileRoute",
    "FileRoutingManifest",
    "FrontendBuildResult",
    "FrontendBundler",
    "NodeSSRPool",
    "NodeSSRWorker",
    "React",
    "ReactConfig",
    "ReactRenderer",
    "SSGPageRecord",
    "ViteBundler",
    "build_file_route_handlers",
    "discover_file_routes",
    "discover_react_pages",
    "extract_static_react_references",
    "filter_unshadowed_file_routes",
    "generate_static_pages",
    "generate_static_pages_async",
    "validate_react_references",
]
