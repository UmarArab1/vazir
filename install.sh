#!/usr/bin/env sh
set -eu

REPO="UmarArab1/vazir"
INSTALL_DIR="${VAZIR_INSTALL_DIR:-$HOME/.local/share/vazir}"
BIN_DIR="${VAZIR_BIN_DIR:-$HOME/.local/bin}"

OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
case "$OS" in
  linux)
    ASSET="vazir-linux-x64.tar.gz"
    ;;
  darwin)
    if [ "$ARCH" = "arm64" ] || [ "$ARCH" = "aarch64" ]; then
      ASSET="vazir-macos-arm64.tar.gz"
    else
      ASSET="vazir-macos-x64.tar.gz"
    fi
    ;;
  *)
    echo "Unsupported OS: $OS" >&2
    exit 1
    ;;
esac

echo "Fetching latest vazir release..."
TAG="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" | grep -oE '"tag_name"[[:space:]]*:[[:space:]]*"[^"]+"' | head -n1 | cut -d'"' -f4)"
if [ -z "$TAG" ]; then
  echo "Could not detect latest release tag." >&2
  exit 1
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

BASE_URL="https://github.com/$REPO/releases/download/$TAG"
echo "Downloading $TAG ($ASSET)..."
curl -fsSL "$BASE_URL/$ASSET" -o "$TMP/$ASSET"

if curl -fsSL "$BASE_URL/SHA256SUMS.txt" -o "$TMP/SHA256SUMS.txt" 2>/dev/null; then
  EXPECTED="$(grep "$ASSET" "$TMP/SHA256SUMS.txt" | awk '{print $1}' | head -n1)"
  if command -v sha256sum >/dev/null 2>&1; then
    ACTUAL="$(sha256sum "$TMP/$ASSET" | awk '{print $1}')"
  elif command -v shasum >/dev/null 2>&1; then
    ACTUAL="$(shasum -a 256 "$TMP/$ASSET" | awk '{print $1}')"
  else
    ACTUAL=""
  fi
  if [ -n "$EXPECTED" ] && [ -n "$ACTUAL" ] && [ "$EXPECTED" != "$ACTUAL" ]; then
    echo "SHA-256 verification failed!" >&2
    exit 1
  fi
  echo "SHA-256 verified."
fi

mkdir -p "$TMP/extract" "$BIN_DIR"
tar -xzf "$TMP/$ASSET" -C "$TMP/extract"
rm -rf "$INSTALL_DIR"
mv "$TMP/extract/vazir" "$INSTALL_DIR"
ln -sf "$INSTALL_DIR/vazir" "$BIN_DIR/vazir"

echo "vazir $TAG installed to $INSTALL_DIR (symlink: $BIN_DIR/vazir)"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "Add $BIN_DIR to your PATH: export PATH=\"$BIN_DIR:\$PATH\"" ;;
esac
