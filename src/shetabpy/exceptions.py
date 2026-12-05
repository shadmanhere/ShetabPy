"""Framework exceptions and direct UTF-8 JSON error serialization."""

from __future__ import annotations

from pydantic import BaseModel, TypeAdapter


class ShetabError(Exception):
    """Base exception for all ShetabPy framework errors."""


class ConfigurationError(ShetabError):
    """Raised when application configuration is invalid."""


class LifecycleError(ShetabError):
    """Raised when application startup or shutdown lifecycle hooks fail."""


class RenderError(ShetabError):
    """Raised when route rendering receives an invalid result or fails."""


class CompilationError(ShetabError):
    """Base exception for build-time / AOT compilation errors."""


class RouteValidationError(CompilationError):
    """Raised when a route declaration, path, or signature is invalid."""


class DuplicateRouteError(CompilationError):
    """Raised when two routes conflict on the same HTTP method and path structure."""


class DIError(CompilationError):
    """Base exception for dependency injection configuration and resolution errors."""


class MissingProviderError(DIError):
    """Raised when a required dependency token has no registered provider."""


class DuplicateProviderError(DIError):
    """Raised when multiple providers are registered for the same dependency token."""


class CircularDependencyError(DIError):
    """Raised when a circular dependency chain is detected in the DI graph."""


class CaptiveDependencyError(DIError):
    """Raised when a longer-lived scope depends on a shorter-lived scope."""


class HTTPException(ShetabError):
    """Structured HTTP error raised by handlers or framework components."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        headers: dict[str, str] | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = dict(headers) if headers is not None else None
        self.error_code = error_code


class ErrorDetail(BaseModel):
    """Structured error payload inside an ErrorResponse."""

    status: int
    message: str
    code: str | None = None
    debug_detail: str | None = None


class ErrorResponse(BaseModel):
    """Top-level JSON error envelope returned for HTTP failures."""

    error: ErrorDetail


_ERROR_RESPONSE_ADAPTER: TypeAdapter[ErrorResponse] = TypeAdapter(ErrorResponse)


def serialize_error(
    status: int,
    message: str,
    *,
    code: str | None = None,
    debug_detail: str | None = None,
) -> bytes:
    """Serialize an error payload directly to UTF-8 JSON bytes."""
    payload = ErrorResponse(
        error=ErrorDetail(
            status=status,
            message=message,
            code=code,
            debug_detail=debug_detail,
        )
    )
    return _ERROR_RESPONSE_ADAPTER.dump_json(payload, exclude_none=True)
