"""Application configuration powered by Pydantic Settings."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Iterable
from typing import Annotated, Literal, cast

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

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
    trusted_proxies: Annotated[tuple[str, ...], NoDecode] = ()

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _parse_and_validate_trusted_proxies(cls, value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        items: list[str]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ()
            if stripped.startswith("["):
                loaded = json.loads(stripped)
                if not isinstance(loaded, list):
                    raise ValueError("SHETAB_TRUSTED_PROXIES JSON value must be a list of strings.")
                raw_list = cast("list[object]", loaded)
                items = [str(item).strip() for item in raw_list if str(item).strip()]
            else:
                items = [part.strip() for part in stripped.split(",") if part.strip()]
        elif isinstance(value, Iterable) and not isinstance(value, (bytes, bytearray)):
            items = [
                str(item).strip() for item in cast("Iterable[object]", value) if str(item).strip()
            ]
        else:
            raise ValueError(
                "trusted_proxies must be a sequence of IP/CIDR strings or a comma-separated string."
            )

        validated: list[str] = []
        for entry in items:
            if entry == "*":
                validated.append(entry)
                continue
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid trusted proxy entry {entry!r}; expected IP, CIDR, or '*'."
                ) from exc
            validated.append(entry)
        return tuple(dict.fromkeys(validated))

    @property
    def is_production(self) -> bool:
        """Return whether the application is running in production."""
        return self.environment == "production"

    @property
    def expose_error_details(self) -> bool:
        """Return whether internal error details may be exposed in HTTP responses."""
        return self.debug and not self.is_production
