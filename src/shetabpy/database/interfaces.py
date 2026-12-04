"""Database configuration and adapter interface."""

from __future__ import annotations

from typing import Protocol

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseConfig(BaseSettings):
    """Immutable SQLAlchemy async database configuration loaded from SHETAB_DB_*."""

    model_config = SettingsConfigDict(
        env_prefix="SHETAB_DB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    url: str = "sqlite+aiosqlite:///:memory:"
    echo: bool = False
    pool_size: int = Field(default=5, ge=1)
    max_overflow: int = Field(default=10, ge=0)
    pool_timeout: float = Field(default=30.0, gt=0)
    pool_recycle: int = Field(default=1800, ge=-1)
    pool_pre_ping: bool = True
    use_null_pool: bool = False
    auto_commit: bool = False


class DatabaseAdapter(Protocol):
    """Framework-agnostic lifecycle and health interface for database adapters."""

    async def startup(self) -> None: ...

    async def shutdown(self) -> None: ...

    async def ping(self) -> bool: ...
