#!/usr/bin/env bash
# Hardcase dependency script for 3D cases. Idempotent: exits early when Blender is on PATH.
set -euo pipefail

if command -v blender >/dev/null 2>&1; then
  version="$(blender --version 2>/dev/null)"
  echo "blender already installed: ${version%%$'\n'*}"
  exit 0
fi
if [[ "$(uname -s)" == "Linux" ]]; then
  # A Linux host: unpack the official build for this user, no sudo.
  # Its shared libraries (libGL, libXi, ...) come from the host's packages.
  if [[ "$(uname -m)" != "x86_64" ]]; then
    echo "Blender publishes Linux builds for x86-64 only; this host is $(uname -m)." >&2
    exit 1
  fi
  version="${HARDCASE_BLENDER_VERSION:-5.2.1}"
  series="${version%.*}"
  archive="blender-$version-linux-x64.tar.xz"
  root="${HARDCASE_APP_DIR:-$HOME/.local/opt}"
  bin="$HOME/.local/bin"
  # download.blender.org rejects some datacenter addresses, so use two official mirrors.
  # The checksum comes from the second one, so a single mirror cannot change both.
  mirror="https://mirrors.ocf.berkeley.edu/blender/release/Blender$series"
  checksums="https://ftp.nluug.nl/pub/graphics/blender/release/Blender$series"
  download="$(mktemp -d)"
  trap 'rm -rf "$download"' EXIT
  curl -fsSL --retry 3 -o "$download/$archive" "$mirror/$archive"
  expected="$(curl -fsSL --retry 3 "$checksums/blender-$version.sha256" | awk -v file="$archive" '$2 == file { print $1 }')"
  if [[ -z "$expected" ]]; then
    echo "No published checksum for $archive." >&2
    exit 1
  fi
  echo "$expected  $download/$archive" | sha256sum --check --quiet -
  mkdir -p "$root" "$bin"
  tar -xJf "$download/$archive" -C "$root"
  ln -sfn "$root/blender-$version-linux-x64/blender" "$bin/blender"
  version="$("$bin/blender" --version 2>/dev/null)"
  echo "blender installed: ${version%%$'\n'*}"
  if ! command -v blender >/dev/null 2>&1; then
    echo "$bin is not on PATH, so blender cannot be called by name." >&2
    exit 1
  fi
  exit 0
fi
if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "Automatic Blender installation is implemented for macOS with Homebrew and for Linux x86-64." >&2
  exit 1
fi
# Managed Macs may deny sudo, so install into the user's own Applications folder.
app_dir="${HARDCASE_APP_DIR:-$HOME/Applications}"
for app in /Applications/Blender.app "$app_dir/Blender.app"; do
  if [[ -d "$app" ]]; then
    echo "$app exists but blender is not on PATH; reinstall it with: brew install --cask --force --appdir=\"$app_dir\" blender" >&2
    exit 1
  fi
done
if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew is required to install Blender: https://brew.sh" >&2
  exit 1
fi

export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 NONINTERACTIVE=1
mkdir -p "$app_dir"
brew install --cask --appdir="$app_dir" blender
version="$(blender --version 2>/dev/null)"
echo "blender installed: ${version%%$'\n'*}"
