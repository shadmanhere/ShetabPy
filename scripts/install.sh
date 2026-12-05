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
