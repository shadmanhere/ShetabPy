# GitHub Actions Release Workflow (`.github/workflows/release.yml`)

Use this workflow to build standalone CLI binaries (`.exe`, Linux, macOS), package Python
distributions, generate `SHA256SUMS.txt`, and upload `install.ps1` / `install.sh` on every
`v*` release tag.

```yaml
name: Release

on:
  push:
    tags:
      - "v*"
  workflow_dispatch:
    inputs:
      tag:
        description: "Optional version tag to simulate (e.g. v0.1.0)"
        required: false
        default: ""

permissions:
  contents: write

jobs:
  verify:
    runs-on: ubuntu-latest
    outputs:
      version: ${{ steps.version.outputs.version }}
      tag: ${{ steps.version.outputs.tag }}
    steps:
      - uses: actions/checkout@v4

      - uses: astral-sh/setup-uv@v5
        with:
          enable-cache: true

      - name: Check version parity
        id: version
        shell: python {0}
        run: |
          import os, re, tomllib
          from pathlib import Path

          pyproject_ver = tomllib.loads(Path("pyproject.toml").read_text("utf-8"))["project"]["version"]
          init_text = Path("src/shetabpy/__init__.py").read_text("utf-8")
          match = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
          assert match, "__version__ not found in src/shetabpy/__init__.py"
          init_ver = match.group(1)
          assert pyproject_ver == init_ver, f"Mismatch: pyproject={pyproject_ver} vs __init__={init_ver}"

          ref_name = os.environ.get("GITHUB_REF_NAME", "")
          tag_input = os.environ.get("INPUT_TAG", "")
          tag = tag_input or (ref_name if os.environ.get("GITHUB_REF_TYPE") == "tag" else f"v{pyproject_ver}")
          if tag.startswith("v"):
              tag_ver = tag[1:]
              if "-" not in tag_ver:
                  assert tag_ver == pyproject_ver, f"Tag {tag} does not match version {pyproject_ver}"

          with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
              fh.write(f"version={pyproject_ver}\n")
              fh.write(f"tag={tag}\n")
        env:
          INPUT_TAG: ${{ inputs.tag }}

      - name: Install dependencies and run checks
        run: |
          uv sync --frozen
          uv run ruff format --check src tests examples benchmarks
          uv run ruff check src tests examples benchmarks
          uv run pyright
          uv run pytest -v

  build-binaries:
    needs: verify
    strategy:
      fail-fast: false
      matrix:
        include:
          - os: windows-latest
            asset: shetabpy-windows-x86_64.exe
            ext: .exe
          - os: ubuntu-latest
            asset: shetabpy-linux-x86_64
            ext: ""
          - os: macos-latest
            asset: shetabpy-macos-arm64
            ext: ""
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@v4

      - uses: astral-sh/setup-uv@v5
        with:
          enable-cache: true

      - name: Sync environment
        run: uv sync --frozen

      - name: Build standalone CLI binary
        shell: bash
        run: |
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
          mkdir -p release-assets
          cp "dist/shetabpy${{ matrix.ext }}" "release-assets/${{ matrix.asset }}"

      - name: Smoke-test standalone binary
        shell: bash
        run: |
          BIN_PATH="$(pwd)/release-assets/${{ matrix.asset }}"
          chmod +x "$BIN_PATH"
          "$BIN_PATH" --help
          TMP_DIR="$(mktemp -d)"
          (cd "$TMP_DIR" && "$BIN_PATH" new smoke-app)
          test -f "$TMP_DIR/smoke-app/pyproject.toml"
          test -f "$TMP_DIR/smoke-app/.env.example"
          test -f "$TMP_DIR/smoke-app/.agents/skills/shetabpy/SKILL.md"
          rm -rf "$TMP_DIR"

      - name: Build Windows Inno Setup installer (optional)
        if: matrix.os == 'windows-latest' && hashFiles('scripts/installer.iss') != ''
        shell: pwsh
        run: |
          Copy-Item "release-assets/${{ matrix.asset }}" "dist/${{ matrix.asset }}" -Force
          iscc "/DAppVersion=${{ needs.verify.outputs.version }}" scripts/installer.iss
          Copy-Item "dist/shetabpy-${{ needs.verify.outputs.version }}-setup.exe" "release-assets/" -Force

      - uses: actions/upload-artifact@v4
        with:
          name: cli-${{ matrix.asset }}
          path: release-assets/*

  build-python-dist:
    needs: verify
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uv build
      - uses: actions/upload-artifact@v4
        with:
          name: python-dist
          path: dist/*

  publish-release:
    if: startsWith(github.ref, 'refs/tags/v')
    needs: [verify, build-binaries, build-python-dist]
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - uses: actions/download-artifact@v4
        with:
          path: artifacts
          merge-multiple: true

      - name: Stage installers and generate SHA256SUMS.txt
        shell: bash
        run: |
          cp scripts/install.sh artifacts/install.sh
          cp scripts/install.ps1 artifacts/install.ps1
          chmod +x artifacts/install.sh
          (cd artifacts && sha256sum * > SHA256SUMS.txt)
          cat artifacts/SHA256SUMS.txt

      - name: Publish GitHub Release
        uses: softprops/action-gh-release@v2
        with:
          generate_release_notes: true
          prerelease: ${{ contains(github.ref_name, '-') }}
          files: artifacts/*
```

## Notes for Maintainers

- Run the workflow only on version tags matching `pyproject.toml` (e.g. `git tag v0.1.1 && git push origin v0.1.1`).
- Pre-release tags such as `v0.2.0-rc.1` automatically mark the GitHub Release as a pre-release while preserving `latest` for stable releases.
- Whenever `install.ps1` or `install.sh` updates, ensure asset names in `build-binaries` and the installer scripts stay identical (`shetabpy-windows-x86_64.exe`, `shetabpy-linux-x86_64`, `shetabpy-macos-arm64`).
