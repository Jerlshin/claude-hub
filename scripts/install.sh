#!/usr/bin/env bash
# One-command installer for claude-hub on macOS & Linux (https://github.com/Jerlshin/claude-hub)
#
#   curl -fsSL https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.sh | bash
#   ./scripts/install.sh            # from a local checkout
#
# Windows users: run scripts/install.ps1 from PowerShell instead.
set -euo pipefail

REPO_URL="${CLAUDE_HUB_REPO:-https://github.com/Jerlshin/claude-hub.git}"

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  BOLD=$'\033[1m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RED=$'\033[31m'; CYAN=$'\033[36m'; RESET=$'\033[0m'
else
  BOLD=""; GREEN=""; YELLOW=""; RED=""; CYAN=""; RESET=""
fi

info() { printf '%s==>%s %s\n' "$CYAN" "$RESET" "$*"; }
warn() { printf '%s!%s %s\n' "$YELLOW" "$RESET" "$*" >&2; }
die() { printf '%serror:%s %s\n' "$RED" "$RESET" "$*" >&2; exit 1; }

# Use the local checkout when the script is run from inside the repository (not when piped).
SOURCE="git+$REPO_URL"
SCRIPT_PATH="${BASH_SOURCE[0]:-}"
if [[ -n "$SCRIPT_PATH" && -f "$SCRIPT_PATH" ]]; then
  LOCAL_ROOT="$(cd "$(dirname "$SCRIPT_PATH")/.." && pwd)"
  if [[ -f "$LOCAL_ROOT/pyproject.toml" ]] && grep -q 'name = "claude-hub"' "$LOCAL_ROOT/pyproject.toml" 2>/dev/null; then
    SOURCE="$LOCAL_ROOT"
  fi
fi

python_ok() {
  "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

info "Installing ${BOLD}claude-hub${RESET} from: $SOURCE"
if [[ "$SOURCE" == git+* ]] && ! command -v git >/dev/null 2>&1; then
  die "git is required to install from GitHub (or clone the repo and run ./scripts/install.sh)."
fi

if command -v uv >/dev/null 2>&1; then
  uv tool install --force "$SOURCE"
elif command -v pipx >/dev/null 2>&1; then
  pipx install --force "$SOURCE"
elif command -v python3 >/dev/null 2>&1 && python_ok python3; then
  if ! python3 -m pip install --user --upgrade "$SOURCE"; then
    die "pip refused to install (PEP 668 'externally managed' Python?). Install uv (https://docs.astral.sh/uv/) or pipx and re-run."
  fi
else
  die "Python 3.10+ (or uv / pipx) is required. Recommended: curl -LsSf https://astral.sh/uv/install.sh | sh"
fi

printf '\n%s✓ Installed claude-hub successfully!%s\n' "$GREEN" "$RESET"

if ! command -v claude-hub >/dev/null 2>&1; then
  warn "claude-hub is not on PATH yet. Add ~/.local/bin to PATH (uv/pipx: run 'uv tool update-shell' or 'pipx ensurepath')."
fi
if ! command -v claude >/dev/null 2>&1; then
  warn "Claude Code ('claude') was not found on PATH. Install it first: https://docs.anthropic.com/en/docs/claude-code"
fi

cat <<EOF

${BOLD}Next steps${RESET}
  1. claude-hub init --install-shell     # discover ~/.claude* profiles & hook your shell
  2. Reload your shell                   # exec \$SHELL  (or open a new terminal)
  3. claude-hub doctor --probe           # verify links, permissions & every account's auth
EOF
