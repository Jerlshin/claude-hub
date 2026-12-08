#!/bin/sh
# claude-profile: Fast, decoupled, zero-dependency multi-account Claude Code launcher.
# Managed by `claude-hub` (https://github.com/Jerlshin/claude-hub).
#
# Usage:
#   claude-profile <account-name> [--keychain] [claude args...]
#
# Guarantees:
#   1. Clears inherited global CLAUDE_CODE_OAUTH_TOKEN (zero cross-account leakage).
#   2. Isolates CLAUDE_CONFIG_DIR per profile (unset for 'default' so ~/.claude.json works).
#   3. Injects the profile's 1-year oauth_token only into the exec'd claude process,
#      unless --keychain / CLAUDE_AUTH_MODE=keychain / setup-token / auth login|logout is used.
#   4. Sets CLAUDE_CODE_TMPDIR to a real (non-symlink) 0700 persistent shared scratchpad dir.
set -eu

if [ $# -lt 1 ]; then
  echo "Usage: claude-profile <account> [--keychain] [claude args...]" >&2
  exit 2
fi

ACCOUNT="$1"
shift

# Resolve real user home (respect CLAUDE_HUB_HOME for tests/custom setups; guard macOS ~/.agy2)
if [ -n "${CLAUDE_HUB_HOME:-}" ]; then
  REAL_HOME="$CLAUDE_HUB_HOME"
  export HOME="$REAL_HOME"
else
  REAL_HOME="${HOME:-}"
  case "$REAL_HOME" in
    ""|*/.agy2)
      USER_NAME="$(id -un)"
      PW_HOME="$(eval "printf '%s' ~$USER_NAME" 2>/dev/null || true)"
      if [ -n "$PW_HOME" ] && [ -d "$PW_HOME" ]; then
        REAL_HOME="$PW_HOME"
        export HOME="$REAL_HOME"
      fi
      ;;
  esac
fi

SHARED_DIR="$REAL_HOME/.claude-shared"
REGISTRY="$SHARED_DIR/accounts.json"

# Optional --keychain flag bypasses 1-year oauth_token for this invocation only
USE_KEYCHAIN="${CLAUDE_AUTH_MODE:-auto}"
if [ "${1:-}" = "--keychain" ]; then
  USE_KEYCHAIN="keychain"
  shift
fi

# Resolve Claude binary (env override -> registry -> standard paths -> PATH)
CLAUDE_BIN="${CLAUDE_HUB_CLAUDE_BIN:-}"
if [ -z "$CLAUDE_BIN" ] && [ -f "$REGISTRY" ]; then
  CLAUDE_BIN="$(sed -n 's/^[[:space:]]*"claude_bin"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$REGISTRY" | head -n 1)"
fi
if [ -z "$CLAUDE_BIN" ] || [ ! -x "$CLAUDE_BIN" ]; then
  CLAUDE_BIN=""
  for CAND in /opt/homebrew/bin/claude /usr/local/bin/claude "$REAL_HOME/.claude/local/claude" /usr/bin/claude; do
    if [ -x "$CAND" ]; then
      CLAUDE_BIN="$CAND"
      break
    fi
  done
fi
if [ -z "$CLAUDE_BIN" ]; then
  CLAUDE_BIN="$(command -v claude 2>/dev/null || true)"
fi
if [ -z "$CLAUDE_BIN" ]; then
  echo "claude-profile: could not locate the 'claude' binary. Set CLAUDE_HUB_CLAUDE_BIN or run 'claude-hub doctor'." >&2
  exit 127
fi

# Resolve persistent shared tmpdir (env override -> registry -> ~/.claude-shared/tmp)
SHARED_TMP="${CLAUDE_CODE_TMPDIR:-}"
if [ -z "$SHARED_TMP" ] && [ -f "$REGISTRY" ]; then
  SHARED_TMP="$(sed -n 's/^[[:space:]]*"tmpdir"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$REGISTRY" | head -n 1)"
fi
if [ -z "$SHARED_TMP" ]; then
  SHARED_TMP="$SHARED_DIR/tmp"
fi

# Resolve profile directory & CLAUDE_CONFIG_DIR
if [ "$ACCOUNT" = "default" ]; then
  PROFILE_DIR="$REAL_HOME/.claude"
  unset CLAUDE_CONFIG_DIR
else
  PROFILE_DIR="$REAL_HOME/.claude-$ACCOUNT"
  if [ ! -d "$PROFILE_DIR" ] && [ -f "$REGISTRY" ] && command -v python3 >/dev/null 2>&1; then
    LOOKUP="$(python3 -c '
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
for a in data.get("accounts", []):
    if a.get("name") == sys.argv[2]:
        print(a.get("config_dir", ""))
        break
' "$REGISTRY" "$ACCOUNT" 2>/dev/null || true)"
    if [ -n "$LOOKUP" ]; then
      PROFILE_DIR="$LOOKUP"
    fi
  fi
  if [ ! -d "$PROFILE_DIR" ]; then
    echo "claude-profile: unknown account '$ACCOUNT' (missing $PROFILE_DIR)" >&2
    echo "Run 'claude-hub status' to list accounts or 'claude-hub add $ACCOUNT <email>' to create one." >&2
    exit 1
  fi
  export CLAUDE_CONFIG_DIR="$PROFILE_DIR"
fi

# Enforce real (non-symlink) 0700 directory for CLAUDE_CODE_TMPDIR (Claude Code O_NOFOLLOW check)
if [ -L "$SHARED_TMP" ]; then
  echo "claude-profile: refusing symlink CLAUDE_CODE_TMPDIR: $SHARED_TMP" >&2
  exit 1
fi
if [ ! -d "$SHARED_TMP" ]; then
  mkdir -p -m 0700 "$SHARED_TMP"
fi
export CLAUDE_CODE_TMPDIR="$SHARED_TMP"
export CLAUDE_ACCOUNT_PROFILE="$ACCOUNT"

# Always clear inherited global CLAUDE_CODE_OAUTH_TOKEN so no shell env var can hijack profiles
unset CLAUDE_CODE_OAUTH_TOKEN

# Inject profile's 1-year oauth_token unless Keychain or auth-management command requested
TOKEN_FILE="$PROFILE_DIR/oauth_token"
SKIP_TOKEN=0
if [ "$USE_KEYCHAIN" = "keychain" ]; then
  SKIP_TOKEN=1
elif [ "${1:-}" = "setup-token" ]; then
  SKIP_TOKEN=1
elif [ "${1:-}" = "auth" ] && { [ "${2:-}" = "login" ] || [ "${2:-}" = "logout" ]; }; then
  SKIP_TOKEN=1
fi

if [ "$SKIP_TOKEN" -eq 0 ] && [ -s "$TOKEN_FILE" ]; then
  CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE")"
  export CLAUDE_CODE_OAUTH_TOKEN
fi

exec "$CLAUDE_BIN" "$@"
