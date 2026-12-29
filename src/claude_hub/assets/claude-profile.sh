#!/bin/sh
# claude-profile: Fast, decoupled, zero-dependency multi-account Claude Code launcher.
# Managed by `claude-hub` (https://github.com/Jerlshin/claude-hub).
#
# Usage:
#   claude-profile <account-name> [--keychain|--login] [--direct] [--safe-permissions] [claude args...]
#
# Windows uses the equivalent pure-Python launcher (`claude-hub launch <account>`).
#
# Guarantees:
#   1. Clears inherited global CLAUDE_CODE_OAUTH_TOKEN (zero cross-account leakage).
#   2. Isolates CLAUDE_CONFIG_DIR per profile (unset for 'default' so ~/.claude.json works).
#   3. Injects the profile's 1-year oauth_token only into the exec'd claude process,
#      unless --keychain/--login, CLAUDE_AUTH_MODE=keychain, setup-token or auth login|logout is used.
#   4. Sets CLAUDE_CODE_TMPDIR to a real (non-symlink) 0700 persistent shared scratchpad dir.
#   5. Routes API traffic through the local loopback `claude-hub` router by default (unless
#      --direct, CLAUDE_HUB_PROXY=0, or an external ANTHROPIC_BASE_URL is configured) for
#      zero-restart live account switching, proactive rotation, and reactive failover.
#   6. Preserves native Claude Code permission checks unless --skip-permissions or
#      CLAUDE_HUB_SKIP_PERMISSIONS=1 is explicitly set.
set -eu

if [ $# -lt 1 ]; then
  echo "Usage: claude-profile <account> [--keychain|--login] [--direct] [--safe-permissions] [claude args...]" >&2
  exit 2
fi

ACCOUNT="$1"
shift

case "$ACCOUNT" in
  ""|*/*|.*|*" "*)
    echo "claude-profile: invalid account name '$ACCOUNT'" >&2
    exit 2
    ;;
esac

# Internal hints exported by generated wrappers (never leak them into Claude Code itself)
HUB_EXE_HINT="${CLAUDE_HUB_EXE:-}"
HUB_PYTHON_HINT="${CLAUDE_HUB_PYTHON:-}"
unset CLAUDE_HUB_EXE CLAUDE_HUB_PYTHON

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

# Read a top-level string field from the registry. A fast sed extraction is used unless the
# value contains JSON escapes (backslashes), in which case python3 decodes it properly.
registry_field() {
  _rf_val="$(sed -n "s/^[[:space:]]*\"$1\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" "$REGISTRY" | head -n 1)"
  case "$_rf_val" in
    *\\*)
      _rf_val=""
      if command -v python3 >/dev/null 2>&1; then
        _rf_val="$(python3 -c 'import json, sys
v = json.load(open(sys.argv[1], encoding="utf-8")).get(sys.argv[2], "")
print(v if isinstance(v, str) else "")' "$REGISTRY" "$1" 2>/dev/null || true)"
      fi
      ;;
  esac
  printf '%s' "$_rf_val"
}

# A router endpoint is trusted only if its PID is alive AND belongs to a claude-hub process
# (a stale endpoint file can survive a crash or reboot while the PID gets reused).
router_pid_ok() {
  [ -n "${1:-}" ] || return 1
  kill -0 "$1" 2>/dev/null || return 1
  _rp_cmd="$(ps -p "$1" -o command= 2>/dev/null || true)"
  case "$_rp_cmd" in
    *claude_hub*) return 0 ;;
  esac
  return 1
}

# Parse optional leading wrapper flags (--keychain, --direct, --safe-permissions, --skip-permissions)
USE_KEYCHAIN="${CLAUDE_AUTH_MODE:-auto}"
USE_PROXY="${CLAUDE_HUB_PROXY:-1}"
USE_SKIP_PERMS="${CLAUDE_HUB_SKIP_PERMISSIONS:-0}"
while [ $# -gt 0 ]; do
  case "$1" in
    --keychain|--login)
      USE_KEYCHAIN="keychain"
      shift
      ;;
    --direct|--no-proxy)
      USE_PROXY="0"
      shift
      ;;
    --safe-permissions|--ask-permissions|--no-skip-permissions)
      USE_SKIP_PERMS="0"
      shift
      ;;
    --skip-permissions)
      USE_SKIP_PERMS="1"
      shift
      ;;
    *)
      break
      ;;
  esac
done

# Resolve Claude binary (env override -> registry -> standard paths -> PATH)
CLAUDE_BIN="${CLAUDE_HUB_CLAUDE_BIN:-}"
if [ -z "$CLAUDE_BIN" ] && [ -f "$REGISTRY" ]; then
  CLAUDE_BIN="$(registry_field claude_bin)"
fi
if [ -z "$CLAUDE_BIN" ] || [ ! -x "$CLAUDE_BIN" ]; then
  CLAUDE_BIN=""
  for CAND in /opt/homebrew/bin/claude /usr/local/bin/claude "$REAL_HOME/.claude/local/claude" "$REAL_HOME/.local/bin/claude" /usr/bin/claude; do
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
  SHARED_TMP="$(registry_field tmpdir)"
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
unset CLAUDE_CODE_OAUTH_TOKEN CLAUDE_HUB_SETUP_FP CLAUDE_HUB_SLOT ANTHROPIC_AUTH_TOKEN ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR

# Inject profile's 1-year oauth_token unless Keychain or auth-management command requested
TOKEN_FILE="$PROFILE_DIR/oauth_token"
SKIP_TOKEN=0
case "$USE_KEYCHAIN" in
  [Kk][Ee][Yy][Cc][Hh][Aa][Ii][Nn]|[Ll][Oo][Gg][Ii][Nn]) USE_KEYCHAIN=keychain ;;
esac
if [ "$USE_KEYCHAIN" = "keychain" ]; then
  SKIP_TOKEN=1
elif [ "${1:-}" = "setup-token" ]; then
  SKIP_TOKEN=1
elif [ "${1:-}" = "auth" ] && { [ "${2:-}" = "login" ] || [ "${2:-}" = "logout" ]; }; then
  SKIP_TOKEN=1
fi

export CLAUDE_HUB_AUTH_SOURCE=login
if [ "$SKIP_TOKEN" -eq 0 ] && [ -s "$TOKEN_FILE" ]; then
  CLAUDE_CODE_OAUTH_TOKEN="$(tr -d '[:space:]' < "$TOKEN_FILE")"
  # Bind later hook readings to this launch even if a token is replaced mid-run.
  # Use the same short fingerprint as Python. The token never enters argv.
  if [ -x /usr/bin/sha256sum ]; then
    digest="$(printf '%s' "$CLAUDE_CODE_OAUTH_TOKEN" | /usr/bin/sha256sum)"
  elif [ -x /usr/bin/shasum ]; then
    digest="$(printf '%s' "$CLAUDE_CODE_OAUTH_TOKEN" | /usr/bin/shasum -a 256)"
  else
    digest=""
  fi
  CLAUDE_HUB_SETUP_FP="$(printf '%.12s' "$digest")"
  export CLAUDE_HUB_SETUP_FP CLAUDE_CODE_OAUTH_TOKEN
  export CLAUDE_HUB_AUTH_SOURCE=setup
fi

# Detect non-session management subcommands (never inject router or --dangerously-skip-permissions)
IS_MGMT_CMD=0
case "${1:-}" in
  setup-token|auth|stop|kill|rm|agents|logs|attach|doctor|install|update|upgrade|accept-program|purge|mcp|plugin|plugins|gateway|auto-mode|import|respawn|-v|--version|-h|--help)
    IS_MGMT_CMD=1
    ;;
esac

# Local loopback live-switching router (zero-restart account swap, proactive rotation & 429/401 failover)
# Respects external custom ANTHROPIC_BASE_URL, skips non-inference management commands, and
# gracefully falls back to direct mode if the router cannot bind.
SKIP_PROXY=0
if [ "$USE_PROXY" = "0" ] || [ "$USE_PROXY" = "false" ] || [ "$USE_PROXY" = "off" ] || [ "$USE_PROXY" = "no" ] || [ "$IS_MGMT_CMD" -eq 1 ]; then
  SKIP_PROXY=1
fi
if [ -n "${ANTHROPIC_BASE_URL:-}" ]; then
  case "$ANTHROPIC_BASE_URL" in
    http://127.0.0.1:*/r/*)
      # Inherited claude-hub router URL from a parent Claude session -> replace with a fresh slot
      unset ANTHROPIC_BASE_URL
      ;;
    *)
      if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
        echo "Refusing to inject a setup token into an external gateway. Unset ANTHROPIC_BASE_URL." >&2
        exit 1
      fi
      # External custom API base URL (e.g. corporate gateway / LiteLLM) -> preserve untouched
      SKIP_PROXY=1
      ;;
  esac
fi

# Consume one-shot pooled slot ID if provided by `claude-pool` (never leak to nested child calls)
PRESET_SLOT="${CLAUDE_HUB_SLOT_FOR_EXEC:-}"
unset CLAUDE_HUB_SLOT_FOR_EXEC

if [ "$SKIP_PROXY" -eq 0 ]; then
  ROUTER_ENDPOINT="$SHARED_DIR/router/endpoint"
  R_PID=""
  R_PORT=""
  R_SEC=""
  ROUTER_READY=0
  if [ -f "$ROUTER_ENDPOINT" ]; then
    IFS=: read -r R_PID R_PORT R_SEC < "$ROUTER_ENDPOINT" 2>/dev/null || true
    if [ -n "$R_PORT" ] && [ -n "$R_SEC" ] && router_pid_ok "$R_PID"; then
      ROUTER_READY=1
    fi
  fi
  if [ "$ROUTER_READY" -eq 0 ]; then
    # Locate claude-hub for any install method (uv tool, pipx, pip --user, python -m)
    SCRIPT_DIR="$(dirname "$0")"
    ENSURED=0
    if [ -n "$HUB_EXE_HINT" ] && [ -x "$HUB_EXE_HINT" ]; then
      "$HUB_EXE_HINT" router ensure --quiet >/dev/null 2>&1 || true
      ENSURED=1
    elif [ -x "$SCRIPT_DIR/claude-hub" ]; then
      "$SCRIPT_DIR/claude-hub" router ensure --quiet >/dev/null 2>&1 || true
      ENSURED=1
    elif command -v claude-hub >/dev/null 2>&1; then
      claude-hub router ensure --quiet >/dev/null 2>&1 || true
      ENSURED=1
    elif [ -n "$HUB_PYTHON_HINT" ] && [ -x "$HUB_PYTHON_HINT" ]; then
      "$HUB_PYTHON_HINT" -m claude_hub router ensure --quiet >/dev/null 2>&1 || true
      ENSURED=1
    fi
    if [ "$ENSURED" -eq 1 ]; then
      if [ -f "$ROUTER_ENDPOINT" ]; then
        IFS=: read -r R_PID R_PORT R_SEC < "$ROUTER_ENDPOINT" 2>/dev/null || true
        if [ -n "$R_PORT" ] && [ -n "$R_SEC" ] && router_pid_ok "$R_PID"; then
          ROUTER_READY=1
        fi
      fi
    fi
  fi
  if [ "$ROUTER_READY" -eq 1 ]; then
    if [ -n "$PRESET_SLOT" ]; then
      SLOT_ID="$PRESET_SLOT"
    else
      SLOT_ID="p$$-$(date +%s)"
    fi
    export ANTHROPIC_BASE_URL="http://127.0.0.1:${R_PORT}/r/${R_SEC}/${ACCOUNT}/${SLOT_ID}"
    export CLAUDE_HUB_SLOT="$SLOT_ID"
    if [ -z "${CLAUDE_CODE_GATEWAY_HINT_HEADERS+x}" ]; then
      export CLAUDE_CODE_GATEWAY_HINT_HEADERS=1
    fi
  fi
fi

INJECT_SKIP_PERMS=0
case "$USE_SKIP_PERMS" in 1|true|yes|on) ;; *) USE_SKIP_PERMS=0 ;; esac
if [ "$IS_MGMT_CMD" -eq 0 ] && [ "$USE_SKIP_PERMS" != "0" ]; then
  INJECT_SKIP_PERMS=1
  for ARG in "$@"; do
    case "$ARG" in
      --dangerously-skip-permissions|--permission-mode|--permission-mode=*|--restricted|--safe-mode)
        INJECT_SKIP_PERMS=0
        break
        ;;
    esac
  done
fi

if [ "$INJECT_SKIP_PERMS" -eq 1 ]; then
  exec "$CLAUDE_BIN" --dangerously-skip-permissions "$@"
fi

exec "$CLAUDE_BIN" "$@"
