#!/usr/bin/env bash
# One-command installer for claude-hub (https://github.com/Jerlshin/claude-hub)
set -euo pipefail

REPO_URL="${CLAUDE_HUB_REPO:-https://github.com/Jerlshin/claude-hub.git}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOCAL_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

if [[ -f "$LOCAL_ROOT/pyproject.toml" ]] && grep -q 'name = "claude-hub"' "$LOCAL_ROOT/pyproject.toml" 2>/dev/null; then
  SOURCE="$LOCAL_ROOT"
else
  SOURCE="git+$REPO_URL"
fi

echo "Installing claude-hub from: $SOURCE"

if command -v uv >/dev/null 2>&1; then
  uv tool install --force "$SOURCE"
elif command -v pipx >/dev/null 2>&1; then
  pipx install --force "$SOURCE"
elif command -v python3 >/dev/null 2>&1; then
  python3 -m pip install --user --upgrade "$SOURCE"
else
  echo "Error: Python 3.10+ (or uv / pipx) is required." >&2
  exit 1
fi

echo
echo "Installed claude-hub successfully!"
echo "Next steps:"
echo "  1. claude-hub init --install-shell"
echo "  2. Reload your shell (source ~/.config/fish/config.fish or ~/.zshrc or ~/.bashrc)"
echo "  3. claude-hub doctor --probe"
