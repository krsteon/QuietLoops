#!/usr/bin/env bash
# Copy this project's Claude Code chat history (transcripts, subagents, memory)
# between ~/.claude and the repo, so it follows the code between machines.
#   claude-sync/sync.sh export   # ~/.claude -> repo (run before committing)
#   claude-sync/sync.sh import   # repo -> ~/.claude (run after cloning/pulling)
# Works on macOS and in Git Bash on Windows.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
# Claude Code keys project folders by the absolute path with every
# non-alphanumeric character replaced by '-'.
if command -v cygpath >/dev/null 2>&1; then root="$(cygpath -m "$repo")"; else root="$repo"; fi
key="$(printf '%s' "$root" | sed 's/[^A-Za-z0-9]/-/g')"
live="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects/$key"
store="$repo/claude-sync/project"

case "${1:-}" in
  export) [ -d "$live" ] || { echo "no history at $live" >&2; exit 1; }
          mkdir -p "$store"; cp -Rp "$live/." "$store/" ;;
  import) mkdir -p "$live"; cp -Rp "$store/." "$live/" ;;
  *)      echo "usage: $0 export|import" >&2; exit 2 ;;
esac
echo "$1 done: $live <-> $store"
