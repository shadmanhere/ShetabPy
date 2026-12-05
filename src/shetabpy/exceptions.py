"""Framework exceptions and direct UTF-8 JSON error serialization."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, TypeAdapter, ValidationError


class ShetabError(Exception):
    """Base exception for all ShetabPy framework errors."""


class ConfigurationError(ShetabError):
    """Raised when application configuration is invalid."""


class CLIError(ShetabError):
    """Raised when CLI arguments, project paths, or CLI commands fail."""


class LifecycleError(ShetabError):
    """Raised when application startup or shutdown lifecycle hooks fail."""

    def __init__(
        self,
        message: str,
        *,
        errors: Sequence[BaseException] = (),
    ) -> None:
        super().__init__(message)
        self.errors: tuple[BaseException, ...] = tuple(errors)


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


class ClientDisconnect(ShetabError):
    """Raised when an HTTP client disconnects before completing the request."""


class HTTPException(ShetabError):
    """Structured HTTP error raised by handlers or framework components."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        headers: dict[str, str] | None = None,
        error_code: str | None = None,
        errors: Sequence[FieldError] | None = None,
    ) -> None:
        super().__init__(detail)
        validated_headers: dict[str, str] | None = None
        if headers is not None:
            validated_headers = {}
            for raw_name, raw_value in headers.items():
                if "\r" in raw_name or "\n" in raw_name or "\x00" in raw_name:
                    raise ValueError("Invalid control character in header name.")
                if not raw_name.strip():
                    raise ValueError("Header name must not be empty.")
                if "\r" in raw_value or "\n" in raw_value or "\x00" in raw_value:
                    raise ValueError("Invalid control character in header value.")
                validated_headers[raw_name] = raw_value
        self.status_code = status_code
        self.detail = detail
        self.headers = validated_headers
        self.error_code = error_code
        self.errors: tuple[FieldError, ...] | None = (
            tuple(errors) if errors is not None else None
        )


class FieldError(BaseModel):
    """Structured description of a single input validation failure."""

    loc: tuple[str | int, ...]
    message: str
    type: str


def validation_http_exception(
    exc: ValidationError,
    *,
    source: str = "body",
) -> HTTPException:
    """Convert a Pydantic ValidationError into a structured 400/422 HTTPException."""
    raw_errors = exc.errors()
    if raw_errors and all(err["type"] == "json_invalid" for err in raw_errors):
        return HTTPException(
            400,
            "Invalid JSON request body.",
            error_code="invalid_json",
        )
    field_errors = tuple(
        FieldError(
            loc=(source, *err["loc"]),
            message=err["msg"],
            type=err["type"],
        )
        for err in raw_errors
    )
    summary = "Form validation failed." if source == "form" else "Request validation failed."
    return HTTPException(
        422,
        summary,
        error_code="validation_error",
        errors=field_errors,
    )


class ErrorDetail(BaseModel):
    """Structured error payload inside an ErrorResponse."""

    status: int
    message: str
    code: str | None = None
    request_id: str | None = None
    errors: tuple[FieldError, ...] | None = None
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
    request_id: str | None = None,
    errors: Sequence[FieldError] | None = None,
    debug_detail: str | None = None,
) -> bytes:
    """Serialize an error payload directly to UTF-8 JSON bytes."""
    payload = ErrorResponse(
        error=ErrorDetail(
            status=status,
            message=message,
            code=code,
            request_id=request_id,
            errors=tuple(errors) if errors is not None else None,
            debug_detail=debug_detail,
        )
    )
    return _ERROR_RESPONSE_ADAPTER.dump_json(payload, exclude_none=True)
