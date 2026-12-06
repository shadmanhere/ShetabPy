"""Application configuration powered by Pydantic Settings."""

from __future__ import annotations

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["development", "testing", "staging", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LogFormat = Literal["text", "json"]


class ShetabConfig(BaseSettings):
    """Immutable configuration for a ShetabPy application instance."""

    model_config = SettingsConfigDict(
        env_prefix="SHETAB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    app_name: str = "ShetabPy"
    environment: Environment = "development"
    debug: bool = False
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    workers: int = Field(default=1, ge=1)
    log_level: LogLevel = "INFO"
    log_format: LogFormat = "text"
    max_request_body_bytes: int = Field(default=1_048_576, ge=1)
    require_auth_by_default: bool = False

    @property
    def is_production(self) -> bool:
        """Return whether the application is running in production."""
        return self.environment == "production"

    @property
    def expose_error_details(self) -> bool:
        """Return whether internal error details may be exposed in HTTP responses."""
        return self.debug and not self.is_production
