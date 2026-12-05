# CLI Binary Build & Cross-Platform Installers

## 1. Standalone CLI Entrypoint & PyInstaller Build

Create a small PyInstaller entrypoint (e.g. `scripts/cli_entrypoint.py`) that optionally
delegates project-scoped commands (`check`, `routes`, `generate types`, `build`, `dev`, `start`)
to the current project's `.venv` when present, and falls back to the bundled CLI:

```python
"""Standalone frozen entrypoint for distributed `shetabpy` binaries."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_PROJECT_SCOPED_COMMANDS = {"build", "check", "routes", "dev", "start"}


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
```

Build the standalone binary in CI or locally (with `pyinstaller` installed in a build group):

```bash
uv run --with pyinstaller pyinstaller \
  --onefile \
  --clean \
  --noconfirm \
  --name shetabpy \
  --collect-all shetabpy \
  --copy-metadata shetabpy \
  --copy-metadata pydantic \
  --copy-metadata pydantic-settings \
  --copy-metadata uvicorn \
  --hidden-import uvicorn.logging \
  --hidden-import uvicorn.loops.auto \
  --hidden-import uvicorn.protocols.http.auto \
  scripts/cli_entrypoint.py
```

Rename the produced `dist/shetabpy.exe` (Windows) or `dist/shetabpy` (Linux/macOS) to the
target release asset name (`shetabpy-windows-x86_64.exe`, `shetabpy-linux-x86_64`,
`shetabpy-macos-arm64`).

---

## 2. Windows PowerShell Installer (`scripts/install.ps1`)

```powershell
[CmdletBinding()]
param(
    [string]$Version = $(if ($env:SHETABPY_VERSION) { $env:SHETABPY_VERSION } else { "latest" }),
    [string]$InstallDir = $(
        if ($env:SHETABPY_INSTALL_DIR) { $env:SHETABPY_INSTALL_DIR }
        else { Join-Path $env:LOCALAPPDATA "ShetabPy\bin" }
    )
)

$ErrorActionPreference = "Stop"
$Repo = "shadmanhere/ShetabPy"
$AssetName = "shetabpy-windows-x86_64.exe"

if ([Environment]::Is64BitOperatingSystem -eq $false) {
    throw "ShetabPy prebuilt binaries currently require 64-bit Windows."
}

if ($Version -eq "latest") {
    $BaseUrl = "https://github.com/$Repo/releases/latest/download"
} else {
    $Tag = if ($Version.StartsWith("v")) { $Version } else { "v$Version" }
    $BaseUrl = "https://github.com/$Repo/releases/download/$Tag"
}

$TempDir = Join-Path ([System.IO.Path]::GetTempPath()) ("shetabpy-install-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TempDir -Force | Out-Null

try {
    $TempExe = Join-Path $TempDir $AssetName
    $TempSums = Join-Path $TempDir "SHA256SUMS.txt"

    Write-Host "Downloading $AssetName ($Version)..."
    Invoke-WebRequest -Uri "$BaseUrl/$AssetName" -OutFile $TempExe -UseBasicParsing
    Invoke-WebRequest -Uri "$BaseUrl/SHA256SUMS.txt" -OutFile $TempSums -UseBasicParsing

    $ExpectedLine = Get-Content -Path $TempSums | Where-Object { $_ -match "\s+\*?$([regex]::Escape($AssetName))$" } | Select-Object -First 1
    if (-not $ExpectedLine) {
        throw "Checksum entry for $AssetName not found in SHA256SUMS.txt."
    }
    $ExpectedHash = ($ExpectedLine -split "\s+")[0].Trim().ToLowerInvariant()
    $ActualHash = (Get-FileHash -Path $TempExe -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualHash -ne $ExpectedHash) {
        throw "SHA-256 verification failed for $AssetName (expected $ExpectedHash, got $ActualHash)."
    }

    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    $TargetExe = Join-Path $InstallDir "shetabpy.exe"
    Move-Item -Path $TempExe -Destination $TargetExe -Force

    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $PathEntries = @()
    if ($UserPath) {
        $PathEntries = $UserPath -split ";" | Where-Object { $_ -and $_.Trim() -ne "" }
    }
    $NormalizedInstallDir = $InstallDir.TrimEnd("\").ToLowerInvariant()
    $AlreadyOnPath = $PathEntries | Where-Object { $_.TrimEnd("\").ToLowerInvariant() -eq $NormalizedInstallDir }
    if (-not $AlreadyOnPath) {
        $NewUserPath = if ($PathEntries.Count -gt 0) { ($PathEntries + $InstallDir) -join ";" } else { $InstallDir }
        [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
        $env:Path = "$InstallDir;$env:Path"
        Write-Host "Added $InstallDir to your User PATH."
    }

    Write-Host "Installed ShetabPy CLI to $TargetExe"
    & $TargetExe --help | Select-Object -First 3
    Write-Host "Restart your terminal if 'shetabpy' is not immediately recognized."
}
finally {
    if (Test-Path $TempDir) {
        Remove-Item -Path $TempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
```

---

## 3. POSIX Shell Installer (`scripts/install.sh`)

```sh
#!/usr/bin/env sh
set -eu

REPO="shadmanhere/ShetabPy"
VERSION="${SHETABPY_VERSION:-latest}"
INSTALL_DIR="${SHETABPY_INSTALL_DIR:-$HOME/.local/bin}"

OS="$(uname -s)"
ARCH="$(uname -m)"

case "$OS" in
  Linux)
    case "$ARCH" in
      x86_64|amd64) ASSET="shetabpy-linux-x86_64" ;;
      *)
        echo "error: unsupported Linux architecture '$ARCH' (expected x86_64)" >&2
        exit 1
        ;;
    esac
    ;;
  Darwin)
    case "$ARCH" in
      arm64|aarch64) ASSET="shetabpy-macos-arm64" ;;
      x86_64) ASSET="shetabpy-macos-x86_64" ;;
      *)
        echo "error: unsupported macOS architecture '$ARCH'" >&2
        exit 1
        ;;
    esac
    ;;
  *)
    echo "error: unsupported OS '$OS'. On Windows, use scripts/install.ps1." >&2
    exit 1
    ;;
esac

if [ "$VERSION" = "latest" ]; then
  BASE_URL="https://github.com/$REPO/releases/latest/download"
else
  case "$VERSION" in
    v*) TAG="$VERSION" ;;
    *) TAG="v$VERSION" ;;
  esac
  BASE_URL="https://github.com/$REPO/releases/download/$TAG"
fi

download_file() {
  url="$1"
  dest="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$url" -o "$dest"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$dest" "$url"
  else
    echo "error: curl or wget is required to download ShetabPy." >&2
    exit 1
  fi
}

compute_sha256() {
  file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print tolower($1)}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print tolower($1)}'
  else
    echo "error: sha256sum or shasum is required for checksum verification." >&2
    exit 1
  fi
}

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT INT TERM

echo "Downloading $ASSET ($VERSION)..."
download_file "$BASE_URL/$ASSET" "$TMP_DIR/$ASSET"
download_file "$BASE_URL/SHA256SUMS.txt" "$TMP_DIR/SHA256SUMS.txt"

EXPECTED_HASH="$(awk -v asset="$ASSET" '$2 == asset || $2 == "*" asset {print tolower($1); exit}' "$TMP_DIR/SHA256SUMS.txt")"
if [ -z "$EXPECTED_HASH" ]; then
  echo "error: checksum entry for $ASSET not found in SHA256SUMS.txt" >&2
  exit 1
fi

ACTUAL_HASH="$(compute_sha256 "$TMP_DIR/$ASSET")"
if [ "$ACTUAL_HASH" != "$EXPECTED_HASH" ]; then
  echo "error: SHA-256 mismatch for $ASSET (expected $EXPECTED_HASH, got $ACTUAL_HASH)" >&2
  exit 1
fi

mkdir -p "$INSTALL_DIR"
chmod +x "$TMP_DIR/$ASSET"
mv "$TMP_DIR/$ASSET" "$INSTALL_DIR/shetabpy"

echo "Installed ShetabPy CLI to $INSTALL_DIR/shetabpy"
case ":${PATH:-}:" in
  *":$INSTALL_DIR:"*) ;;
  *)
    echo "Add $INSTALL_DIR to your PATH, for example:"
    echo "  export PATH=\"$INSTALL_DIR:\$PATH\""
    ;;
esac
```

---

## 4. Optional Windows GUI / Setup `.exe` (Inno Setup `scripts/installer.iss`)

When distributing a double-clickable Windows wizard (`shetabpy-<version>-setup.exe`), compile
with Inno Setup (`iscc /DAppVersion=0.1.0 scripts/installer.iss`) after building
`dist/shetabpy-windows-x86_64.exe`:

```iss
#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif

[Setup]
AppId={{8D6B4F41-6C74-4D3E-9A1D-2B4C6D8E0F12}
AppName=ShetabPy CLI
AppVersion={#AppVersion}
AppPublisher=Desi Script
AppPublisherURL=https://github.com/shadmanhere/ShetabPy
DefaultDirName={localappdata}\ShetabPy
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ChangesEnvironment=yes
OutputDir=dist
OutputBaseFilename=shetabpy-{#AppVersion}-setup
Compression=lzma2
SolidCompression=yes

[Files]
Source: "..\dist\shetabpy-windows-x86_64.exe"; DestDir: "{app}\bin"; DestName: "shetabpy.exe"; Flags: ignoreversion

[Registry]
Root: HKCU; Subkey: "Environment"; ValueType: expandsz; ValueName: "Path"; ValueData: "{olddata};{app}\bin"; Check: NeedsAddPath(ExpandConstant('{app}\bin'))

[Code]
function NeedsAddPath(Param: string): boolean;
var
  OrigPath: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OrigPath) then
  begin
    Result := True;
    exit;
  end;
  Result := Pos(';' + Lowercase(Param) + ';', ';' + Lowercase(OrigPath) + ';') = 0;
end;
```

---

## 5. End-User `README.md` Snippets

```markdown
### Install Standalone `shetabpy` CLI

**Windows (PowerShell):**
```powershell
irm https://github.com/shadmanhere/ShetabPy/releases/latest/download/install.ps1 | iex
```

**macOS / Linux:**
```bash
curl -fsSL https://github.com/shadmanhere/ShetabPy/releases/latest/download/install.sh | sh
```

Or download `shetabpy-windows-x86_64.exe` / `shetabpy-<version>-setup.exe` directly from the
[GitHub Releases](https://github.com/shadmanhere/ShetabPy/releases) page.
```
