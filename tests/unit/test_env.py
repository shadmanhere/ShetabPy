"""Unit tests for canonical `.env.example` rendering, drift checks, and updates."""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest
from pydantic_settings import BaseSettings

from shetabpy.cache import CacheConfig
from shetabpy.cli.env import (
    expected_env_keys,
    inspect_env_status,
    render_env_example,
    update_env_example,
)
from shetabpy.config import ShetabConfig
from shetabpy.database import DatabaseConfig
from shetabpy.exceptions import ShetabError
from shetabpy.http.rate_limit import RateLimitConfig
from shetabpy.storage import StorageConfig


def _discover_package_settings_keys() -> set[str]:
    src_root = Path(__file__).resolve().parents[2] / "src" / "shetabpy"
    discovered: set[str] = {"SHETAB_COMPILED_APP"}
    seen_classes: set[type[BaseSettings]] = set()

    for py_file in sorted(src_root.rglob("*.py")):
        rel = py_file.relative_to(src_root.parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        module = importlib.import_module(".".join(parts))
        for obj in vars(module).values():
            if (
                isinstance(obj, type)
                and issubclass(obj, BaseSettings)
                and obj is not BaseSettings
                and obj.__module__.startswith("shetabpy.")
                and obj not in seen_classes
            ):
                seen_classes.add(obj)
                prefix = str(obj.model_config.get("env_prefix", ""))
                for field_name in obj.model_fields:
                    discovered.add(f"{prefix}{field_name.upper()}")
    return discovered


def test_env_example_covers_all_base_settings_across_package() -> None:
    expected = set(expected_env_keys())
    discovered = _discover_package_settings_keys()
    assert expected == discovered
    assert len(expected_env_keys()) == len(expected)


def test_repo_root_env_example_matches_rendered_template() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    root_env_example = (repo_root / ".env.example").read_text(encoding="utf-8")
    normalized = root_env_example.replace("\r\n", "\n")
    assert normalized == render_env_example("ShetabPy")


def test_render_env_example_comments_and_loads_all_settings_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rendered = render_env_example("SampleApp")
    lines = rendered.splitlines()
    parsed: dict[str, str] = {}

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        assert "=" in stripped
        key, value = stripped.split("=", 1)
        assert idx > 0 and lines[idx - 1].strip().startswith("#")
        assert lines[idx - 1].lstrip("#").strip()
        parsed[key] = value

    assert tuple(parsed) == expected_env_keys()
    assert parsed["SHETAB_APP_NAME"] == "SampleApp"

    for env_key in list(os.environ):
        if env_key.startswith("SHETAB_"):
            monkeypatch.delenv(env_key, raising=False)

    (tmp_path / ".env").write_text(rendered, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert ShetabConfig().app_name == "SampleApp"
    assert ShetabConfig().trusted_proxies == ()
    assert DatabaseConfig().url == "sqlite+aiosqlite:///:memory:"
    assert CacheConfig().backend == "filesystem"
    assert RateLimitConfig().backend == "cache"
    storage_cfg = StorageConfig()
    assert storage_cfg.backend == "filesystem"
    assert storage_cfg.dir == ".shetab/uploads"
    assert storage_cfg.bucket is None
    assert storage_cfg.endpoint_url is None
    assert storage_cfg.region == "auto"
    assert storage_cfg.access_key_id is None
    assert storage_cfg.secret_access_key is None
    assert storage_cfg.key_prefix == ""
    assert storage_cfg.public_base_url is None
    assert storage_cfg.force_path_style is False


def test_inspect_and_update_missing_file_is_idempotent(tmp_path: Path) -> None:
    initial = inspect_env_status(tmp_path)
    assert initial.state == "missing"
    assert initial.missing_keys == expected_env_keys()
    assert initial.present_keys == ()

    created = update_env_example(tmp_path, app_name="demo-app")
    assert created.action == "created"
    assert created.file_path == Path(".env.example")
    assert created.added_keys == expected_env_keys()
    assert (tmp_path / ".env.example").read_text(encoding="utf-8") == render_env_example("demo-app")

    status = inspect_env_status(tmp_path)
    assert status.state == "up_to_date"
    assert status.missing_keys == ()
    assert status.present_keys == expected_env_keys()

    noop = update_env_example(tmp_path)
    assert noop.action == "up_to_date"
    assert noop.added_keys == ()


def test_update_appends_missing_section_and_preserves_custom_vars_and_values(
    tmp_path: Path,
) -> None:
    # Simulate an older consumer `.env.example` from before SHETAB_STORAGE_* existed,
    # with customized values and app-specific variables.
    old_lines: list[str] = []
    for line in render_env_example("acme-api").splitlines():
        if line.startswith("# Storage Configuration"):
            old_lines.pop()  # drop preceding '# ===...===' line
            break
        old_lines.append(line)

    base_text = "\n".join(old_lines).rstrip() + "\n"
    base_text = base_text.replace("SHETAB_PORT=8000", "SHETAB_PORT=9000")
    custom_text = (
        "# App-specific secrets\nSTRIPE_API_KEY=sk_test_123\nFEATURE_FLAG=true\n\n" + base_text
    )
    env_file = tmp_path / ".env.example"
    env_file.write_text(custom_text, encoding="utf-8")

    before = inspect_env_status(tmp_path)
    assert before.state == "outdated"
    assert before.missing_keys == tuple(
        k for k in expected_env_keys() if k.startswith("SHETAB_STORAGE_")
    )

    updated = update_env_example(tmp_path)
    assert updated.action == "updated"
    assert updated.added_keys == before.missing_keys

    result_text = env_file.read_text(encoding="utf-8")
    assert "# App-specific secrets" in result_text
    assert "STRIPE_API_KEY=sk_test_123" in result_text
    assert "FEATURE_FLAG=true" in result_text
    assert "SHETAB_APP_NAME=acme-api" in result_text
    assert "SHETAB_PORT=9000" in result_text
    assert "# Storage Configuration (StorageConfig, prefix: SHETAB_STORAGE_)" in result_text
    assert "SHETAB_STORAGE_BACKEND=filesystem" in result_text
    assert "SHETAB_STORAGE_FORCE_PATH_STYLE=false" in result_text

    after = inspect_env_status(tmp_path)
    assert after.state == "up_to_date"
    assert after.missing_keys == ()


def test_update_inserts_missing_keys_into_existing_sections(tmp_path: Path) -> None:
    original = render_env_example("crlf-app")
    # Remove one key from ShetabConfig and one from CacheConfig, use `export ` prefix,
    # and store with CRLF line endings.
    filtered_lines = [
        line
        for line in original.splitlines()
        if not line.startswith(("SHETAB_TRUSTED_PROXIES=", "SHETAB_CACHE_FAIL_OPEN="))
    ]
    modified = "\r\n".join(filtered_lines) + "\r\n"
    modified = modified.replace("SHETAB_APP_NAME=crlf-app", "export SHETAB_APP_NAME=exported-app")
    env_file = tmp_path / ".env.example"
    env_file.write_bytes(modified.encode("utf-8"))

    status = inspect_env_status(tmp_path)
    assert status.state == "outdated"
    assert status.missing_keys == ("SHETAB_TRUSTED_PROXIES", "SHETAB_CACHE_FAIL_OPEN")

    res = update_env_example(tmp_path)
    assert res.action == "updated"
    assert res.added_keys == ("SHETAB_TRUSTED_PROXIES", "SHETAB_CACHE_FAIL_OPEN")

    raw_bytes = env_file.read_bytes()
    assert b"\r\n" in raw_bytes
    text = raw_bytes.decode("utf-8").replace("\r\n", "\n")
    assert text.count("SHETAB_APP_NAME") == 1
    assert "export SHETAB_APP_NAME=exported-app" in text

    # Missing keys were inserted inside their respective sections before the next section.
    assert text.index("SHETAB_TRUSTED_PROXIES=") < text.index("SHETAB_COMPILED_APP=")
    assert text.index("SHETAB_CACHE_FAIL_OPEN=") < text.index("SHETAB_RATE_LIMIT_BACKEND=")
    assert inspect_env_status(tmp_path).state == "up_to_date"


def test_update_force_overwrites_and_infers_app_name_from_pyproject(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "billing-service"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (tmp_path / ".env.example").write_text("CUSTOM_ONLY=1\nSHETAB_PORT=9999\n", encoding="utf-8")

    res = update_env_example(tmp_path, force=True)
    assert res.action == "overwritten"
    assert len(res.added_keys) == len(expected_env_keys()) - 1

    content = (tmp_path / ".env.example").read_text(encoding="utf-8")
    assert "CUSTOM_ONLY=1" not in content
    assert "SHETAB_APP_NAME=billing-service" in content
    assert "SHETAB_PORT=8000" in content
    assert inspect_env_status(tmp_path).state == "up_to_date"


def test_custom_file_path_and_path_validation(tmp_path: Path) -> None:
    res = update_env_example(tmp_path, file_arg="config/.env.example", app_name="nested-app")
    assert res.action == "created"
    assert res.file_path == Path("config/.env.example")
    assert (tmp_path / "config" / ".env.example").is_file()
    assert inspect_env_status(tmp_path, file_arg="config/.env.example").state == "up_to_date"

    with pytest.raises(ShetabError, match="empty"):
        inspect_env_status(tmp_path, file_arg="   ")
    with pytest.raises(ShetabError, match="project-relative"):
        inspect_env_status(tmp_path, file_arg=str(tmp_path / ".env.example"))
    with pytest.raises(ShetabError, match="inside the project root"):
        inspect_env_status(tmp_path, file_arg="../escape.env")

    subdir = tmp_path / "dir_target"
    subdir.mkdir()
    with pytest.raises(ShetabError, match="directory"):
        inspect_env_status(tmp_path, file_arg="dir_target")
