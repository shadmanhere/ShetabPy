"""Unit and subprocess integration tests for the `shetabpy dev` source watcher."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from shetabpy.cli.watcher import (
    DevBuildWatcher,
    rebuild_in_subprocess,
    resolve_watch_paths,
    snapshot_python_files,
)


def test_resolve_watch_paths_and_snapshot_ignore_generated_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_dir = tmp_path / "watch_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "routes.py").write_text("# route\n", encoding="utf-8")
    (pkg_dir / "__pycache__").mkdir()
    (pkg_dir / "__pycache__" / "ignored.py").write_text("# ignored\n", encoding="utf-8")
    (pkg_dir / ".shetab").mkdir()
    (pkg_dir / ".shetab" / "compiled_app.py").write_text("# ignored\n", encoding="utf-8")

    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop("watch_pkg", None)

    paths = resolve_watch_paths(["watch_pkg"])
    assert paths == (pkg_dir.resolve(),)

    snap = snapshot_python_files(paths)
    rel_names = sorted(p.relative_to(pkg_dir.resolve()).as_posix() for p in snap)
    assert rel_names == ["__init__.py", "routes.py"]


def test_dev_watcher_detects_edits_and_rebuilds_compiled_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_name = "live_watch_pkg"
    pkg_dir = tmp_path / pkg_name
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    route_file = pkg_dir / "routes.py"
    route_file.write_text(
        """from __future__ import annotations

from shetabpy import GET


@GET("/v1")
async def v1() -> dict[str, int]:
    return {"version": 1}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    sys.modules.pop(pkg_name, None)
    sys.modules.pop(f"{pkg_name}.routes", None)

    output_dir = Path(".shetab")
    ok, _ = rebuild_in_subprocess([pkg_name], output_dir)
    assert ok is True
    assert "/v1" in (tmp_path / ".shetab" / "compiled_app.py").read_text(encoding="utf-8")

    events: list[str] = []
    watcher = DevBuildWatcher(
        [pkg_name],
        output_dir,
        poll_interval=0.05,
        on_event=events.append,
    )

    # Unchanged tree must not trigger a rebuild.
    assert watcher.check_once() is False
    assert events == []

    # Edit source file (ensure mtime/size change cleanly across filesystem resolution).
    time.sleep(0.02)
    route_file.write_text(
        """from __future__ import annotations

from shetabpy import GET


@GET("/v2")
async def v2() -> dict[str, int]:
    return {"version": 2}
""",
        encoding="utf-8",
    )

    assert watcher.check_once() is True
    assert len(events) == 1
    assert "rebuilt in" in events[0]
    compiled_after = (tmp_path / ".shetab" / "compiled_app.py").read_text(encoding="utf-8")
    assert "/v2" in compiled_after
    assert "/v1" not in compiled_after

    # Syntax errors during editing must report failure cleanly without crashing the watcher.
    time.sleep(0.02)
    route_file.write_text("def broken(:\n", encoding="utf-8")
    assert watcher.check_once() is True
    assert "rebuild failed" in events[-1]


def test_dev_watcher_run_loop_survives_unexpected_snapshot_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    watcher = DevBuildWatcher(
        ["dummy_pkg"],
        tmp_path / ".shetab",
        watch_paths=[tmp_path],
        poll_interval=0.01,
        on_event=events.append,
    )

    def boom_snapshot() -> dict[Path, tuple[int, int]]:
        raise RuntimeError("transient walk failure")

    monkeypatch.setattr(watcher, "_take_snapshot", boom_snapshot)
    with watcher:
        time.sleep(0.05)

    assert any("watcher error: transient walk failure" in msg for msg in events)
