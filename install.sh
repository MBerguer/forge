#!/usr/bin/env bash
# forge installer: clone (or update) forge and wire it into your coding agents.
#   curl -fsSL https://raw.githubusercontent.com/MBerguer/forge/main/install.sh | bash
# Options (env): FORGE_DIR=<folder> (default ~/.local/share/forge), FORGE_REF=<branch or tag> (default main)
set -euo pipefail

FORGE_DIR="${FORGE_DIR:-$HOME/.local/share/forge}"
FORGE_REF="${FORGE_REF:-main}"
REPO="https://github.com/MBerguer/forge.git"

say() { printf '\033[1m[forge]\033[0m %s\n' "$*"; }
die() { printf '\033[31m[forge]\033[0m %s\n' "$*" >&2; exit 1; }

command -v git >/dev/null || die "git is required"
command -v python3 >/dev/null || die "python3 (3.10 or newer) is required"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' || die "python3 is older than 3.10"

if [ -d "$FORGE_DIR/.git" ]; then
  say "updating $FORGE_DIR"
  git -C "$FORGE_DIR" fetch --quiet origin "$FORGE_REF"
  git -C "$FORGE_DIR" checkout --quiet "$FORGE_REF"
  git -C "$FORGE_DIR" pull --quiet --ff-only origin "$FORGE_REF"
else
  say "cloning into $FORGE_DIR"
  mkdir -p "$(dirname "$FORGE_DIR")"
  git clone --quiet --branch "$FORGE_REF" "$REPO" "$FORGE_DIR"
fi

python3 "$FORGE_DIR/local_forge.py" setup
say "done. Try: local-forge doctor"
