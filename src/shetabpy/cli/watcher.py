"""Development source watcher triggering automatic AOT rebuilds for `shetabpy dev`."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import TracebackType

DEFAULT_IGNORE_DIRS: frozenset[str] = frozenset({".shetab", "__pycache__", ".venv", ".git"})


def resolve_watch_paths(scan_modules: Sequence[str]) -> tuple[Path, ...]:
    """Resolve existing filesystem directories or module files for *scan_modules*."""
    paths: list[Path] = []
    seen: set[Path] = set()

    for mod_name in scan_modules:
        try:
            spec = importlib.util.find_spec(mod_name)
        except (ImportError, ValueError):
            spec = None
        if spec is None:
            continue

        candidates: list[Path] = []
        if spec.submodule_search_locations is not None:
            candidates.extend(Path(loc).resolve() for loc in spec.submodule_search_locations)
        elif spec.origin is not None and spec.origin not in {"built-in", "frozen"}:
            candidates.append(Path(spec.origin).resolve())

        for candidate in candidates:
            if candidate.exists() and candidate not in seen:
                seen.add(candidate)
                paths.append(candidate)

    if not paths:
        cwd = Path.cwd().resolve()
        return (cwd,)
    return tuple(sorted(paths))


def snapshot_watched_files(
    paths: Sequence[Path],
    *,
    extensions: frozenset[str] = frozenset({".py"}),
    ignore_dirs: frozenset[str] = DEFAULT_IGNORE_DIRS,
) -> dict[Path, tuple[int, int]]:
    """Collect deterministic `(st_mtime_ns, st_size)` signatures for watched files."""
    snapshot: dict[Path, tuple[int, int]] = {}
    for root in paths:
        if root.is_file():
            if root.suffix.lower() in extensions:
                try:
                    stat = root.stat()
                    snapshot[root] = (stat.st_mtime_ns, stat.st_size)
                except OSError:
                    continue
            continue

        if not root.is_dir():
            continue

        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in ignore_dirs)
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.suffix.lower() not in extensions:
                    continue
                try:
                    stat = fpath.stat()
                except OSError:
                    continue
                snapshot[fpath] = (stat.st_mtime_ns, stat.st_size)
    return snapshot


def snapshot_python_files(
    paths: Sequence[Path],
    *,
    ignore_dirs: frozenset[str] = DEFAULT_IGNORE_DIRS,
) -> dict[Path, tuple[int, int]]:
    """Collect deterministic `(st_mtime_ns, st_size)` signatures for `*.py` files."""
    return snapshot_watched_files(paths, extensions=frozenset({".py"}), ignore_dirs=ignore_dirs)


def rebuild_in_subprocess(scan_modules: Sequence[str], output_dir: Path) -> tuple[bool, str]:
    """Run `shetabpy build` in a fresh Python subprocess so edits are cleanly re-imported."""
    cmd: list[str] = [sys.executable, "-B", "-m", "shetabpy.cli.main", "build"]
    for mod in scan_modules:
        cmd.extend(["--scan", mod])
    cmd.extend(["--output", output_dir.as_posix()])

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    output = (proc.stdout + proc.stderr).strip()
    return (proc.returncode == 0, output)


class DevBuildWatcher:
    """Background source poller that rebuilds AOT artifacts on `.py` edits."""

    def __init__(
        self,
        scan_modules: Sequence[str],
        output_dir: Path,
        *,
        watch_paths: Sequence[Path] | None = None,
        extra_watch_paths: Sequence[Path] = (),
        extra_extensions: frozenset[str] = frozenset(),
        poll_interval: float = 0.4,
        rebuild_fn: Callable[[Sequence[str], Path], tuple[bool, str]] | None = None,
        on_event: Callable[[str], None] | None = None,
    ) -> None:
        self.scan_modules: tuple[str, ...] = tuple(scan_modules)
        self.output_dir: Path = output_dir
        self.watch_paths: tuple[Path, ...] = (
            tuple(watch_paths)
            if watch_paths is not None
            else resolve_watch_paths(self.scan_modules)
        )
        self.extra_watch_paths: tuple[Path, ...] = tuple(extra_watch_paths)
        self.extra_extensions: frozenset[str] = extra_extensions
        self.poll_interval: float = poll_interval
        self._rebuild_fn = rebuild_fn or rebuild_in_subprocess
        self._on_event: Callable[[str], None] = on_event or print
        self._snapshot: dict[Path, tuple[int, int]] = self._take_snapshot()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def _take_snapshot(self) -> dict[Path, tuple[int, int]]:
        snap = snapshot_python_files(self.watch_paths)
        if self.extra_watch_paths and self.extra_extensions:
            snap.update(
                snapshot_watched_files(
                    self.extra_watch_paths,
                    extensions=self.extra_extensions,
                )
            )
        return snap

    def check_once(self) -> bool:
        """Inspect source files once and trigger an AOT rebuild if anything changed."""
        current = self._take_snapshot()
        if current == self._snapshot:
            return False

        self._snapshot = current
        t0 = time.perf_counter()
        try:
            ok, output = self._rebuild_fn(self.scan_modules, self.output_dir)
        except Exception as exc:
            self._on_event(f"[shetabpy dev] rebuild error: {exc}")
            return True

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if ok:
            summary = output.splitlines()[-1] if output else "rebuilt"
            self._on_event(f"[shetabpy dev] rebuilt in {elapsed_ms:.1f}ms: {summary}")
        else:
            self._on_event(f"[shetabpy dev] rebuild failed ({elapsed_ms:.1f}ms):\n{output}")
        return True

    def _run_loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.check_once()
            except Exception as exc:
                self._on_event(f"[shetabpy dev] watcher error: {exc}")

    def start(self) -> None:
        """Start the background watcher thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="shetabpy-dev-watcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop the background watcher thread and wait briefly for exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.poll_interval * 3.0))
            self._thread = None

    def __enter__(self) -> DevBuildWatcher:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc_type, exc, tb
        self.stop()
