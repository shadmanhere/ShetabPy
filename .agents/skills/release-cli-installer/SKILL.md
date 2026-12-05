---
name: release-cli-installer
description: >-
  Guide for adding, updating, and releasing standalone ShetabPy CLI binaries
  and cross-platform installers (.exe, install.ps1, install.sh) on every GitHub
  release. Use when configuring PyInstaller CLI builds, PowerShell or shell
  installers, PATH setup, SHA-256 verification, or the GitHub Actions release
  workflow for `shadmanhere/ShetabPy`.
---

# Release CLI Installer Skill

Add and maintain standalone `shetabpy` CLI binaries and one-line terminal/PowerShell
installers published automatically on each tagged GitHub release (`vX.Y.Z`).

## Target Release Assets

Every release tag `vX.Y.Z` on `shadmanhere/ShetabPy` should publish:

- `shetabpy-windows-x86_64.exe` — standalone Windows CLI binary
- `shetabpy-linux-x86_64` — standalone Linux x86_64 CLI binary
- `shetabpy-macos-arm64` — standalone macOS Apple Silicon CLI binary (add `shetabpy-macos-x86_64` if Intel macOS runners are enabled)
- `shetabpy-X.Y.Z-setup.exe` *(optional)* — Inno Setup Windows wizard installer with PATH setup and uninstaller
- `install.ps1` — PowerShell installer script (`irm ... | iex`)
- `install.sh` — POSIX shell installer script (`curl -fsSL ... | sh`)
- `SHA256SUMS.txt` — SHA-256 checksums for every binary and installer asset

## Critical Framework & Release Invariants

1. **Version parity**: The release tag `vX.Y.Z` must match both `[project].version` in
   `pyproject.toml` and `__version__` in `src/shetabpy/__init__.py`. Fail the workflow early
   if they diverge.
2. **Standalone binary vs. project-scoped commands**:
   - A frozen PyInstaller `shetabpy` binary runs `new`, `g module|controller|service|repository|model`,
     and `skills status|update` globally from any terminal without Python pre-installed.
   - Commands that import consumer application modules (`check`, `routes`, `generate types`,
     `build`, `dev`, `start`) load packages from the consumer project's virtual environment.
     When running inside a project with `.venv`, prefer `uv run shetabpy ...` (or delegate
     from the global CLI wrapper to `.venv/Scripts/shetabpy.exe` / `.venv/bin/shetabpy` when
     present) so consumer dependencies like `pydantic`, `sqlalchemy`, or app packages resolve
     correctly.
3. **Checksum verification**: Both `install.ps1` and `install.sh` must download `SHA256SUMS.txt`
   and verify the downloaded binary hash before moving it onto `PATH`.
4. **No host absolute paths**: Keep all build scripts, installer paths, and workflow inputs
   relative or environment-variable driven (`$env:LOCALAPPDATA`, `$HOME`, `${{ github.workspace }}`).

## Implementation Steps

1. **Create the standalone CLI build entrypoint & PyInstaller spec/command**:
   - Add a small entrypoint or wrapper (and optional `.venv` delegation for project commands)
     and build `--onefile --name shetabpy` binaries with `--collect-all shetabpy` and
     `--copy-metadata shetabpy` (plus `pydantic` / `pydantic_settings` / `uvicorn` hidden
     imports as needed).
   - See [Installers & Build Templates](./references/installers.md).
2. **Add `scripts/install.ps1` and `scripts/install.sh`**:
   - Support pinned versions (`SHETABPY_VERSION` / `-Version`) and `latest` release downloads.
   - Verify SHA-256 against `SHA256SUMS.txt`, install to `%LOCALAPPDATA%\ShetabPy\bin\shetabpy.exe`
     on Windows or `$HOME/.local/bin/shetabpy` on Linux/macOS, and update/advise `PATH`.
   - Optionally add `scripts/installer.iss` for a GUI/silent `shetabpy-<version>-setup.exe`.
   - See [Installers & Build Templates](./references/installers.md).
3. **Add `.github/workflows/release.yml`**:
   - Trigger on `push.tags: ["v*"]` (plus `workflow_dispatch` for dry runs).
   - Run `verify` (`ruff`, `pyright`, `pytest`, version parity) -> `build-binaries` matrix
     (`windows-latest`, `ubuntu-latest`, `macos-latest`) + `build-python-dist` (`uv build`)
     -> `publish-release` (`SHA256SUMS.txt` + `softprops/action-gh-release`).
   - See [GitHub Release Workflow](./references/github-release-workflow.md).
4. **Document installation in `README.md`**:
   - Add PowerShell (`irm ... | iex`), bash/zsh (`curl -fsSL ... | sh`), and direct `.exe`
     download instructions.

## Verification Checklist

- [ ] Build the binary locally with PyInstaller and verify `shetabpy --help` and
      `shetabpy new smoke-app --no-skills` in a temporary directory.
- [ ] Verify `SHA256SUMS.txt` generation and check that `Get-FileHash` (Windows) and
      `sha256sum` / `shasum -a 256` (Linux/macOS) match the expected asset filenames.
- [ ] Run `ruff format --check`, `ruff check`, `pyright`, and `pytest -v` cleanly before tagging.
- [ ] Test the GitHub workflow with `workflow_dispatch` or a pre-release tag (`vX.Y.Z-rc.1`)
      and verify all expected assets (`*.exe`, Linux/macOS binaries, `install.ps1`, `install.sh`,
      `SHA256SUMS.txt`) appear on the GitHub Release page.
