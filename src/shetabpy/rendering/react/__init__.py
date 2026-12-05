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
from shetabpy.rendering.react.runtime import NodeSSRPool, NodeSSRWorker
from shetabpy.rendering.react.ssg import (
    DynamicSSGEngine,
    SSGPageRecord,
    generate_static_pages,
    generate_static_pages_async,
)
from shetabpy.rendering.react.types import React, ReactConfig

__all__ = [
    "FRONTEND_EXTENSIONS",
    "PAGE_EXTENSIONS",
    "AssetEntry",
    "AssetManifest",
    "DynamicSSGEngine",
    "FrontendBuildResult",
    "FrontendBundler",
    "NodeSSRPool",
    "NodeSSRWorker",
    "React",
    "ReactConfig",
    "ReactRenderer",
    "SSGPageRecord",
    "ViteBundler",
    "discover_react_pages",
    "extract_static_react_references",
    "generate_static_pages",
    "generate_static_pages_async",
    "validate_react_references",
]
