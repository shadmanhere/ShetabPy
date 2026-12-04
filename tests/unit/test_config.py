"""Unit tests for ShetabConfig."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from shetabpy.config import ShetabConfig


def test_default_config_values() -> None:
    config = ShetabConfig()
    assert config.app_name == "ShetabPy"
    assert config.environment == "development"
    assert config.debug is False
    assert config.host == "127.0.0.1"
    assert config.port == 8000
    assert config.workers == 1
    assert config.log_level == "INFO"
    assert config.log_format == "text"
    assert config.max_request_body_bytes == 1_048_576
    assert config.is_production is False
    assert config.expose_error_details is False


def test_config_loads_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHETAB_APP_NAME", "OrdersAPI")
    monkeypatch.setenv("SHETAB_ENVIRONMENT", "staging")
    monkeypatch.setenv("SHETAB_DEBUG", "true")
    monkeypatch.setenv("SHETAB_PORT", "9090")
    monkeypatch.setenv("SHETAB_WORKERS", "4")
    monkeypatch.setenv("SHETAB_LOG_FORMAT", "json")

    config = ShetabConfig()
    assert config.app_name == "OrdersAPI"
    assert config.environment == "staging"
    assert config.debug is True
    assert config.port == 9090
    assert config.workers == 4
    assert config.log_format == "json"
    assert config.is_production is False
    assert config.expose_error_details is True


def test_production_never_exposes_error_details() -> None:
    config = ShetabConfig(environment="production", debug=True)
    assert config.is_production is True
    assert config.expose_error_details is False


def test_config_is_frozen() -> None:
    config = ShetabConfig()
    with pytest.raises(ValidationError):
        config.port = 8081  # type: ignore[misc]
