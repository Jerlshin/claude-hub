# Architecture & Internals

This document explains how `claude-hub` integrates cleanly with Claude Code's runtime without breaking active sessions, background daemons, or per-account authentication.

---

## 1. Shared vs. Isolated State Matrix

Claude Code reads most state relative to `$CLAUDE_CONFIG_DIR` (or `~/.claude` when unset). Sharing the right directories—and isolating the wrong ones—is critical.

### Shared (`~/.claude-shared/`, symlinked into every profile)

| Entry | Purpose |
|---|---|
| `projects/` | Session transcripts (`.jsonl`) and per-project auto-memory |
| `tasks/` | Task checklists (`TaskCreate` / `TaskUpdate` / `TaskList`), keyed by session UUID or `CLAUDE_CODE_TASK_LIST_ID` |
| `plans/` | Plan-mode Markdown documents |
| `todos/` | Legacy todo lists |
| `teams/` | Multi-agent team state |
| `agent-memory/` | User-scoped agent memory |
| `agents/`, `commands/`, `output-styles/`, `rules/`, `workflows/` | User-level customizations |
| `skills/`, `plugins/` | Installed skills and plugins |
| `file-history/`, `paste-cache/`, `session-env/`, `history.jsonl` | Edit history, paste artifacts, session env, and prompt history |
| `CLAUDE.md` *(optional)* | Points to `~/.claude-shared/CLAUDE.md` or an externally managed canonical file (`claude_md_target` in `accounts.json`) |

### Strictly Isolated (kept local to each `~/.claude*` directory)

| Entry | Why It Must Stay Isolated |
|---|---|
| `oauth_token`, `oauth_token.meta` | Per-account 1-year credentials (`0600`) |
| `.claude.json` (`~/.claude.json` for `default`) | Stores `oauthAccount`, organization UUIDs, and account-specific profile metadata |
| `daemon/`, `daemon.lock`, `daemon.log`, `daemon.status.json` | Each profile runs its own background daemon supervisor keyed by `sha256(CLAUDE_CONFIG_DIR)[:8]` |
| `sessions/` | Live PID descriptors and peer tokens for running processes |
| `jobs/` | Daemon job state including `providerEnv.CLAUDE_CONFIG_DIR` and `respawnFlags` |
| `policy-limits.json*`, `remote-settings.json*`, `mcp-needs-auth-cache.json` | Per-organization policy limits and auth caches |
| `settings.json` | Atomic writes by Claude Code replace symlinks; `claude-hub sync` updates `env.CLAUDE_CODE_TMPDIR` in place cleanly |

---

## 2. Persistent Cross-Account Scratchpad (`CLAUDE_CODE_TMPDIR`)

Claude Code stores session scratchpads and background shell outputs in two locations under `{CLAUDE_CODE_TMPDIR || "/tmp"}/claude-{uid}/`:

1. **Short-hash scratchpad**: `s/<12-digit-id>/scratchpad/` where `<12-digit-id>` is computed solely from `sessionId` (independent of `CLAUDE_CONFIG_DIR`):
   ```python
   digest = hashlib.sha256(session_id.lower().encode("utf-8")).digest()
   scratch_id = f"{int.from_bytes(digest[:8], 'big') % (10**12):012d}"
   ```
2. **Project-scoped scratchpad & task outputs**: `<sanitized-cwd>/<session-id>/{scratchpad,tasks}/`.

Because neither path depends on `CLAUDE_CONFIG_DIR`, exporting the same `CLAUDE_CODE_TMPDIR` across every profile makes scratchpads automatically shared and persistent across reboots.

### Runtime Safety Invariants Enforced by `claude-hub`

- **Real directory, never a symlink**: Claude Code opens `CLAUDE_CODE_TMPDIR` with `O_NOFOLLOW` and refuses symlinks. Both `claude-profile` and `claude-hub sync` refuse symlinked tmpdirs.
- **Strict ownership & mode (`0700`)**: Owned by `os.getuid()` with `0700` permissions.
- **Unix domain socket path length (< 104 bytes on macOS)**: `claude-hub doctor` verifies that the longest socket path under `CLAUDE_CODE_TMPDIR` stays safely under macOS's `struct sockaddr_un.sun_path` 104-byte cap.

---

## 3. Decoupled Per-Account Authentication (`claude-profile`)

The POSIX `/bin/sh` launcher installed at `~/.local/bin/claude-profile` runs before every `claude` invocation with sub-millisecond overhead:

1. **Eliminates global lock-in**: Runs `unset CLAUDE_CODE_OAUTH_TOKEN` unconditionally so no stale global env var can leak across accounts.
2. **Preserves `default` semantics**: Unsets `CLAUDE_CONFIG_DIR` for `default` so Claude Code continues reading `~/.claude.json` and the default macOS Keychain entry (`Claude Code-credentials`), while named accounts export `CLAUDE_CONFIG_DIR="$HOME/.claude-<name>"` (`Claude Code-credentials-<sha256[:8]>`).
3. **Coexistence of 1-year tokens and Keychain logins**:
   - Normally reads `<profile>/oauth_token` and passes `CLAUDE_CODE_OAUTH_TOKEN` **only** into `exec claude`.
   - Skips token injection when `--keychain`, `CLAUDE_AUTH_MODE=keychain`, `setup-token`, `auth login`, or `auth logout` is passed.

---

## 4. Zero-Restart Live Account Router & Unified Pool (`claude-pool`, `claude-switch`, `claude-router`)

When `claude-profile` launches Claude Code (unless `--direct`, `CLAUDE_HUB_PROXY=0`, or an external custom `ANTHROPIC_BASE_URL` is set), it ensures the local loopback router daemon (`127.0.0.1:<port>`) is running, injects `--dangerously-skip-permissions` by default (unless `--safe-permissions`, `CLAUDE_HUB_SKIP_PERMISSIONS=0`, management subcommand, or an explicit permission flag is given), and exports:

```
ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/r/<0600-secret>/<initial-account>/p<pid>-<ts>
```

How live zero-restart switching and pooling work:

1. **Zero interference before switching**: When a session's active route matches its `<initial-account>`, the router passes the incoming `Authorization` header straight through to `https://api.anthropic.com` (works identically with 1-year setup-tokens, `--keychain` interactive logins, and API keys).
2. **Automatic session binding & free quota tracking**: On every request, the router inspects `X-Claude-Code-Session-Id` (linking each session UUID even inside multi-worker `--bg` daemons) and passively refreshes `~/.claude-shared/.usage-cache.json` and `.usage-history.json` from Anthropic's `anthropic-ratelimit-unified-*` response headers.
3. **Proactive pre-limit switching (default `96%`) & expiry-first scheduling (`smart` policy)**:
   - Both **pre-flight** (before opening an upstream connection) and **post-response** (immediately after streaming an HTTP 200 whose `5h` or `7d` utilization reached `>= switch_threshold`), the router selects the next optimal account in the slot's pool (`pool_accounts` or all configured accounts).
   - The `smart` scheduler ranks healthy accounts below `threshold` by weekly burn-to-expiry urgency (`remaining_7d / hours_to_7d_reset`) plus an active `5h` window completion bonus and an anti-thrash runway guard, automatically re-admitting accounts once their reset timestamp passes.
   - If all pool accounts are between `threshold` and `99.9%`, it gracefully falls back to the one with the most remaining headroom below `100%`.
4. **Instant 0ms live swap (`claude-switch`) & reactive HTTP 429/401 failover**: Manual switches (`POST /_hub/switch`) and unexpected 429/401 retries happen seamlessly inside the *exact same* running `claude` process with zero SSE buffering lag (`read1` + `flush`) — running monitors, background shells, thinking signatures, subagents, and scratchpad stay 100% untouched.
5. **Performance & restart resilience**: Reuses a single TLS context across requests, mtime-caches `accounts.json` and `oauth_token` files (<1ms overhead), rotates `router.log` at 1 MB (`0600`), and persists port, `0600` secret, and `routes.json` under `~/.claude-shared/router/` (`0700`) so `claude-router restart` never drops live sessions.

---

## 5. Safe Foreground & Background Session Handoff (Legacy / `--direct` / Stopped Sessions)

For stopped sessions or pre-router / `--direct` processes whose API endpoint points directly to `api.anthropic.com`, `claude-handoff` provides safe cross-account process resumption:

1. **Session & CWD Resolution**: Resolves full UUID, 8-char prefix, slot ID, or `latest` across all profiles' daemon rosters, active `sessions/*.json`, `jobs/*/state.json`, live router slots, and shared `projects/` transcripts (with greedy filesystem path decoding if a transcript was pruned).
2. **Live Child Shell & Monitor Inspection**: Scans active child processes of both `FG-LIVE` and `BG-LIVE` Claude PIDs via a single `ps` pass, unwrapping Claude Code's shell-snapshot boilerplate to detect and classify active background shells and monitors (excluding MCP servers).
3. **Legacy Scratchpad Sync & Continuity Snapshots**: Copies newer scratchpad files from `/private/tmp/claude-<uid>/` into `~/.claude-shared/tmp/` (APFS CoW on macOS). When `--stop-source` is used on a non-routed session with active shells/monitors, writes `handoff-continuity-<id>.md` into the shared scratchpad with every running PID and exact command before stopping.
4. **In-Flight Shell & FG Protection**:
   - Live BG/FG sessions with active shells/monitors are kept alive and safely forked (`--fork-session` + pinned `CLAUDE_CODE_TASK_LIST_ID`) unless `--stop-source` is explicitly passed.
   - Quota-blocked BG workers with **0** in-flight child commands are cleanly stopped before resuming the exact session ID.
5. **Background Adoption (`claude-adopt` / `--bg --attach`)**: Launches `--bg --resume <session-id>` on the target account's daemon with preserved `respawnFlags` (`--model`, `--effort`, `--permission-mode`) and immediately attaches your terminal.
