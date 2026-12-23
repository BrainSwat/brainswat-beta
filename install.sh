#!/usr/bin/env bash
# Install or update BrainSwat on Linux, WSL or macOS (macOS is not tested yet):
#
#   curl -fsSL https://raw.githubusercontent.com/BrainSwat/brainswat-beta/main/install.sh | bash
#
# It installs uv if you do not have it, downloads the BrainSwat package, checks its SHA-256 and installs it into its
# own environment with its own Python 3.12. It never uses sudo. Run the same command again to update.
#
# BSWAT_VERSION=<version>   install that release
# BSWAT_WHEEL=<file.whl>    install a package you already have (nothing is downloaded from GitHub)
set -euo pipefail

REPO="BrainSwat/brainswat-beta"
VERSION="${BSWAT_VERSION:-0.5.0b5}"

say() { printf '%s\n' "$*"; }
fail() { printf 'BrainSwat install: %s\n' "$*" >&2; exit 1; }

check_git() {
  command -v git >/dev/null 2>&1 || fail "git was not found. Install it first (Ubuntu/Debian: sudo apt install git; macOS: xcode-select --install)."
  local found major minor
  found="$(git --version | sed -E 's/^[^0-9]*([0-9]+\.[0-9]+).*/\1/')"
  major="${found%%.*}"; minor="${found#*.}"
  if [ "$major" -lt 2 ] || { [ "$major" -eq 2 ] && [ "$minor" -lt 25 ]; }; then
    fail "git $found is too old; 2.25 or later is needed."
  fi
}

find_uv() {
  UV="$(command -v uv || true)"
  if [ -z "$UV" ]; then
    local candidate
    for candidate in "${XDG_BIN_HOME:-$HOME/.local/bin}/uv" "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
      if [ -x "$candidate" ]; then UV="$candidate"; return; fi
    done
  fi
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

main() {
  case "$(uname -s)" in
    Linux|Darwin) ;;
    *) fail "this script is for Linux, WSL and macOS. On Windows use install.ps1 in PowerShell." ;;
  esac
  command -v curl >/dev/null 2>&1 || fail "curl was not found. Install it first."
  check_git

  find_uv
  if [ -z "$UV" ]; then
    say "Installing uv (https://docs.astral.sh/uv/), which brings its own Python..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    find_uv
    [ -n "$UV" ] || fail "uv was installed but not found. Open a new terminal and run this again."
  fi

  TEMP="$(mktemp -d)"
  trap 'rm -rf "$TEMP"' EXIT
  local wheel expected
  if [ -n "${BSWAT_WHEEL:-}" ]; then
    [ -f "$BSWAT_WHEEL" ] || fail "no such file: $BSWAT_WHEEL"
    wheel="$(cd "$(dirname "$BSWAT_WHEEL")" && pwd)/$(basename "$BSWAT_WHEEL")"
  else
    local name="brainswat-$VERSION-py3-none-any.whl" base="https://github.com/$REPO/releases/download/v$VERSION"
    wheel="$TEMP/$name"
    say "Downloading BrainSwat $VERSION..."
    curl -fsSL --retry 3 -o "$wheel" "$base/$name" || fail "could not download $base/$name"
    curl -fsSL --retry 3 -o "$TEMP/SHA256SUMS" "$base/SHA256SUMS" || fail "could not download the checksums"
    expected="$(awk -v name="$name" '$2 == name || $2 == "*" name {print $1}' "$TEMP/SHA256SUMS")"
    [ -n "$expected" ] || fail "the checksum file does not list $name"
    [ "$(sha256_of "$wheel")" = "$expected" ] || fail "the checksum does not match; nothing was installed."
  fi

  say "Installing..."
  # pytest (dev) runs the example project's checks; pip lets Studio update this machine's Worker later.
  "$UV" tool install --quiet --force --python 3.12 --with pip "$wheel[dev]"

  local bin
  bin="$("$UV" tool dir --bin)"
  say ""
  say "Installed: $("$bin/bswat" --version)"
  if [ "$(command -v bswat || true)" != "$bin/bswat" ]; then
    say "Your terminal does not find this bswat yet. Run '$UV tool update-shell' and open a new terminal, or use $bin/bswat."
  fi
  say ""
  say "Try it, free and without signing in:    $bin/bswat demo"
  say "Run it in the background (Linux, WSL):  $bin/bswat service install"
  say "Already running an older version?       $bin/bswat service restart   (or restart 'bswat serve' yourself)"
}

# Everything runs from here, so a download that breaks off halfway runs nothing.
main "$@"
