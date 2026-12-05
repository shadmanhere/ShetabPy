"""Unit tests for `shetabpy.cli.scaffold` name parsing, layout resolution, and generation."""

from __future__ import annotations

from pathlib import Path

import pytest

from shetabpy.cli.scaffold import (
    generate_component,
    generate_module,
    parse_module_spec,
    resolve_target_base_dir,
)
from shetabpy.exceptions import ShetabError


def test_parse_module_spec_singularization_and_nested_paths() -> None:
    users = parse_module_spec("users")
    assert users.segments == ("users",)
    assert users.entity == "User"
    assert users.route_path == "users"
    assert users.tag == "users"

    profiles = parse_module_spec("user-profiles")
    assert profiles.segments == ("user_profiles",)
    assert profiles.slugs == ("user-profiles",)
    assert profiles.entity == "UserProfile"
    assert profiles.route_path == "user-profiles"
    assert profiles.tag == "user-profiles"

    assert parse_module_spec("categories").entity == "Category"
    assert parse_module_spec("addresses").entity == "Address"
    assert parse_module_spec("status").entity == "Status"

    nested = parse_module_spec("billing/invoices")
    assert nested.segments == ("billing", "invoices")
    assert nested.entity == "Invoice"
    assert nested.route_path == "billing/invoices"
    assert nested.tag == "invoices"


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "../escape",
        "a/../b",
        "/abs",
        "a\\b",
        "class",
        "users/import",
        "123bad",
        "-leading",
        "trailing-",
        "double--dash",
        "a//b",
    ],
)
def test_parse_module_spec_rejects_invalid_names(bad_name: str) -> None:
    with pytest.raises(ShetabError):
        parse_module_spec(bad_name)


def test_resolve_target_base_dir_layouts_and_validation(tmp_path: Path) -> None:
    # Missing pyproject/package/dir fails cleanly.
    with pytest.raises(ShetabError, match="No target package"):
        resolve_target_base_dir(tmp_path)

    # Rejects absolute --dir and traversal outside cwd.
    with pytest.raises(ShetabError, match="project-relative"):
        resolve_target_base_dir(tmp_path, dir_arg=str(tmp_path / "out"))
    with pytest.raises(ShetabError, match="inside the project root"):
        resolve_target_base_dir(tmp_path, dir_arg="../outside")

    # Explicit --dir resolves inside project root.
    assert (
        resolve_target_base_dir(tmp_path, dir_arg="custom/pkg")
        == (tmp_path / "custom" / "pkg").resolve()
    )

    # Reads [tool.shetabpy].scan[0] and prefers src/<pkg> when present.
    (tmp_path / "pyproject.toml").write_text(
        '[tool.shetabpy]\nscan = ["my_api"]\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "my_api").mkdir(parents=True)
    assert resolve_target_base_dir(tmp_path) == (tmp_path / "src" / "my_api").resolve()

    # Flat layout when src/ does not exist.
    flat_root = tmp_path / "flat"
    (flat_root / "flat_api").mkdir(parents=True)
    (flat_root / "pyproject.toml").write_text(
        '[tool.shetabpy]\nscan = ["flat_api"]\n',
        encoding="utf-8",
    )
    assert resolve_target_base_dir(flat_root) == (flat_root / "flat_api").resolve()

    # --package overrides pyproject scan.
    assert (
        resolve_target_base_dir(flat_root, package_arg="other_pkg")
        == (flat_root / "other_pkg").resolve()
    )


def test_generate_module_overwrite_protection_and_force(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.shetabpy]\nscan = ["app_pkg"]\n',
        encoding="utf-8",
    )
    pkg_dir = tmp_path / "src" / "app_pkg"
    pkg_dir.mkdir(parents=True)

    # Pre-existing controller.py prevents any partial writes on generate_module.
    orders_dir = pkg_dir / "orders"
    orders_dir.mkdir()
    existing_ctrl = orders_dir / "controller.py"
    existing_ctrl.write_text("# existing\n", encoding="utf-8")

    with pytest.raises(ShetabError, match="already exist"):
        generate_module("orders", cwd=tmp_path)

    assert not (orders_dir / "model.py").exists()
    assert not (orders_dir / "repository.py").exists()
    assert not (orders_dir / "service.py").exists()
    assert existing_ctrl.read_text(encoding="utf-8") == "# existing\n"

    # With force=True, all four files are written cleanly.
    res = generate_module("orders", cwd=tmp_path, force=True)
    assert (orders_dir / "model.py").is_file()
    assert (orders_dir / "repository.py").is_file()
    assert (orders_dir / "service.py").is_file()
    assert "OrderController" in existing_ctrl.read_text(encoding="utf-8")
    assert Path("src/app_pkg/orders/controller.py") in res.created_files


def test_generate_nested_module_preserves_existing_inits(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.shetabpy]\nscan = ["app_pkg"]\n',
        encoding="utf-8",
    )
    pkg_dir = tmp_path / "src" / "app_pkg"
    pkg_dir.mkdir(parents=True)
    root_init = pkg_dir / "__init__.py"
    root_init.write_text('"""Custom init."""\n', encoding="utf-8")

    res = generate_component("model", "billing/invoices", cwd=tmp_path)
    assert root_init.read_text(encoding="utf-8") == '"""Custom init."""\n'
    assert (pkg_dir / "billing" / "__init__.py").is_file()
    assert (pkg_dir / "billing" / "invoices" / "__init__.py").is_file()
    assert (pkg_dir / "billing" / "invoices" / "model.py").is_file()
    assert Path("src/app_pkg/billing/__init__.py") in res.created_files
    assert Path("src/app_pkg/billing/invoices/__init__.py") in res.created_files
