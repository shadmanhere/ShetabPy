"""Unit tests for AST-filtered module discovery and pyproject.toml configuration."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from shetabpy.core.discovery import (
    discover_from_modules,
    load_pyproject_scan_config,
    module_file_uses_shetab_decorators,
)
from shetabpy.exceptions import CompilationError


def test_ast_prefilter_skips_unrelated_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = tmp_path / "sample_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "routes.py").write_text(
        "from shetabpy import GET\n\n@GET('/ok')\nasync def ok() -> dict[str, bool]:\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    # If imported, this unrelated module would crash immediately.
    (pkg_dir / "unrelated.py").write_text(
        "raise RuntimeError('unrelated module must not be imported during scan')\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    for name in list(sys.modules):
        if name == "sample_pkg" or name.startswith("sample_pkg."):
            del sys.modules[name]

    assert module_file_uses_shetab_decorators(pkg_dir / "routes.py") is True
    assert module_file_uses_shetab_decorators(pkg_dir / "unrelated.py") is False

    result = discover_from_modules(["sample_pkg"])
    assert "sample_pkg.routes" in result.scanned_modules
    assert "sample_pkg.unrelated" in result.skipped_modules
    assert len(result.functions) == 1


def test_load_pyproject_scan_config(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.shetabpy]\nscan = ["myapp.routes", "myapp.api"]\noutput_dir = ".shetab"\n',
        encoding="utf-8",
    )
    scan, output_dir = load_pyproject_scan_config(tmp_path)
    assert scan == ("myapp.routes", "myapp.api")
    assert output_dir == ".shetab"


def test_load_pyproject_rejects_absolute_output_dir(tmp_path: Path) -> None:
    abs_dir = str(tmp_path / "out").replace("\\", "\\\\")
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.shetabpy]\nscan = ["myapp"]\noutput_dir = "{abs_dir}"\n',
        encoding="utf-8",
    )
    with pytest.raises(CompilationError, match="project-relative path"):
        load_pyproject_scan_config(tmp_path)
