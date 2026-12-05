"""Jinja2 template rendering engine and AOT template precompiler."""

from shetabpy.rendering.templates.compiler import (
    TEMPLATE_EXTENSIONS,
    discover_templates,
    extract_static_template_references,
    precompile_templates,
    validate_template_references,
)
from shetabpy.rendering.templates.engine import (
    JinjaTemplateEngine,
    Template,
    TemplateConfig,
)

__all__ = [
    "TEMPLATE_EXTENSIONS",
    "JinjaTemplateEngine",
    "Template",
    "TemplateConfig",
    "discover_templates",
    "extract_static_template_references",
    "precompile_templates",
    "validate_template_references",
]
