"""Standalone frozen entrypoint for distributed `shetabpy` binaries."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_PROJECT_SCOPED_COMMANDS = {"build", "check", "routes", "dev", "start", "env", "skills"}


def _find_local_venv_cli() -> Path | None:
    cwd = Path.cwd()
    candidates = (
        cwd / ".venv" / "Scripts" / "shetabpy.exe",
        cwd / ".venv" / "bin" / "shetabpy",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def main() -> int:
    """Dispatch project-scoped commands to local `.venv` when present, else bundled CLI."""
    args = sys.argv[1:]
    is_project_cmd = bool(args) and (
        args[0] in _PROJECT_SCOPED_COMMANDS
        or (len(args) >= 2 and args[0] in {"generate", "g"} and args[1] == "types")
    )
    if is_project_cmd and not os.environ.get("SHETAB_NO_VENV_DELEGATE"):
        local_cli = _find_local_venv_cli()
        if local_cli is not None and local_cli.resolve() != Path(sys.executable).resolve():
            return subprocess.call([str(local_cli), *args])

    from shetabpy.cli.main import main as cli_main

    return cli_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
