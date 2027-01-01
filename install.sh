#!/usr/bin/env sh
set -eu

REPO="UmarArab1/vazir"
INSTALL_DIR="${VAZIR_INSTALL_DIR:-$HOME/.local/share/vazir}"
BIN_DIR="${VAZIR_BIN_DIR:-$HOME/.local/bin}"
UNINSTALL=0
PURGE=0

for arg in "$@"; do
  case "$arg" in
    --uninstall|-u) UNINSTALL=1 ;;
    --purge) PURGE=1 ;;
  esac
done

if [ -t 1 ]; then
  C_CYAN='\033[1;36m'
  C_DIM='\033[2m'
  C_GREEN='\033[1;32m'
  C_YELLOW='\033[1;33m'
  C_RESET='\033[0m'
else
  C_CYAN=''
  C_DIM=''
  C_GREEN=''
  C_YELLOW=''
  C_RESET=''
fi

printf "%b\n" "${C_CYAN}  ██╗   ██╗ █████╗ ███████╗██╗██████╗ ${C_RESET}"
printf "%b\n" "${C_CYAN}  ██║   ██║██╔══██╗╚══███╔╝██║██╔══██╗${C_RESET}"
printf "%b\n" "${C_CYAN}  ██║   ██║███████║  ███╔╝ ██║██████╔╝${C_RESET}"
printf "%b\n" "${C_CYAN}  ╚██╗ ██╔╝██╔══██║ ███╔╝  ██║██╔══██╗${C_RESET}"
printf "%b\n" "${C_CYAN}   ╚████╔╝ ██║  ██║███████╗██║██║  ██║${C_RESET}"
printf "%b\n" "${C_CYAN}    ╚═══╝  ╚═╝  ╚═╝╚══════╝╚═╝╚═╝  ╚═╝${C_RESET}"
printf "%b\n" "${C_DIM}  Autonomous Local Coding Agent · CLI & Web UI${C_RESET}\n"

if [ "$UNINSTALL" -eq 1 ]; then
  printf "%b\n" "${C_YELLOW}[1/2] Removing vazir...${C_RESET}"
  rm -f "$BIN_DIR/vazir"
  rm -rf "$INSTALL_DIR"
  printf "%b\n" "  ${C_GREEN}✓${C_RESET} Removed $BIN_DIR/vazir and $INSTALL_DIR"
  if [ "$PURGE" -eq 1 ]; then
    rm -rf "${VAZIR_CONFIG_DIR:-$HOME/.config/vazir}" "$HOME/.vazir"
    printf "%b\n" "  ${C_GREEN}✓${C_RESET} Purged user configs and data"
  fi
  printf "%b\n" "${C_CYAN}[2/2] Vazir CLI uninstalled.${C_RESET}"
  exit 0
fi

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

printf "%b\n" "${C_CYAN}[1/4] Fetching latest vazir release ($OS/$ARCH)...${C_RESET}"
TAG="$(curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" | grep -oE '"tag_name"[[:space:]]*:[[:space:]]*"[^"]+"' | head -n1 | cut -d'"' -f4)"
if [ -z "$TAG" ]; then
  echo "Could not detect latest release tag." >&2
  exit 1
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

BASE_URL="https://github.com/$REPO/releases/download/$TAG"
printf "%b\n" "${C_CYAN}[2/4] Downloading $TAG ($ASSET)...${C_RESET}"
curl -fL# "$BASE_URL/$ASSET" -o "$TMP/$ASSET"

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
  printf "%b\n" "  ${C_GREEN}✓${C_RESET} SHA-256 verified."
fi

printf "%b\n" "${C_CYAN}[3/4] Extracting to $INSTALL_DIR...${C_RESET}"
mkdir -p "$TMP/extract" "$BIN_DIR"
tar -xzf "$TMP/$ASSET" -C "$TMP/extract"
rm -rf "$INSTALL_DIR"
mv "$TMP/extract/vazir" "$INSTALL_DIR"
ln -sf "$INSTALL_DIR/vazir" "$BIN_DIR/vazir"

printf "%b\n" "${C_CYAN}[4/4] Finalizing setup...${C_RESET}"
printf "%b\n" "  ${C_GREEN}✓ vazir $TAG installed to $INSTALL_DIR${C_RESET}"
printf "%b\n" "  ${C_DIM}Symlink: $BIN_DIR/vazir${C_RESET}\n"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) printf "%b\n" "  ${C_YELLOW}Add $BIN_DIR to PATH:${C_RESET} export PATH=\"$BIN_DIR:\$PATH\"\n" ;;
esac

printf "%b\n" "  Quick start:"
printf "%b\n" "    ${C_CYAN}vazir setup${C_RESET}          Configure API keys & defaults"
printf "%b\n" "    ${C_CYAN}vazir${C_RESET}                Start interactive CLI"
printf "%b\n" "    ${C_CYAN}vazir web${C_RESET}            Launch Web UI"
printf "%b\n" "    ${C_CYAN}vazir doctor --ping${C_RESET}  Verify models & environment"
printf "%b\n" "    ${C_DIM}vazir uninstall      Remove Vazir CLI${C_RESET}\n"
