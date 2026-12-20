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
| `.credentials.json` | Claude Code's interactive login on Linux and Windows (the macOS equivalent lives in the Keychain) |
| `.claude.json` (`~/.claude.json` for `default`) | Stores `oauthAccount`, organization UUIDs, and account-specific profile metadata |
| `daemon/`, `daemon.lock`, `daemon.log`, `daemon.status.json` | Each profile runs its own background daemon supervisor keyed by `sha256(CLAUDE_CONFIG_DIR)[:8]` |
| `sessions/` | Live PID descriptors and peer tokens for running processes |
| `jobs/` | Daemon job state including `providerEnv.CLAUDE_CONFIG_DIR` and `respawnFlags` |
| `policy-limits.json*`, `remote-settings.json*`, `mcp-needs-auth-cache.json` | Per-organization policy limits and auth caches |
| `settings.json` | Atomic writes by Claude Code replace symlinks; `claude-hub sync` updates `env.CLAUDE_CODE_TMPDIR` in place cleanly |

---

## 2. Persistent Cross-Account Scratchpad (`CLAUDE_CODE_TMPDIR`)

Claude Code stores session scratchpads and background shell outputs in two locations under `{CLAUDE_CODE_TMPDIR || "/tmp"}/claude-{uid}/` (on Windows, a `claude*` directory under `CLAUDE_CODE_TMPDIR` or `%TEMP%`):

1. **Short-hash scratchpad**: `s/<12-digit-id>/scratchpad/` where `<12-digit-id>` is computed solely from `sessionId` (independent of `CLAUDE_CONFIG_DIR`):
   ```python
   digest = hashlib.sha256(session_id.lower().encode("utf-8")).digest()
   scratch_id = f"{int.from_bytes(digest[:8], 'big') % (10**12):012d}"
   ```
2. **Project-scoped scratchpad & task outputs**: `<sanitized-cwd>/<session-id>/{scratchpad,tasks}/`.

Because neither path depends on `CLAUDE_CONFIG_DIR`, exporting the same `CLAUDE_CODE_TMPDIR` across every profile makes scratchpads automatically shared and persistent across reboots.

### Runtime Safety Invariants Enforced by `claude-hub`

- **Real directory, never a link**: Claude Code opens `CLAUDE_CODE_TMPDIR` with `O_NOFOLLOW` and refuses symlinks. Both launchers and `claude-hub sync` refuse symlinked (or junctioned) tmpdirs.
- **Strict ownership & mode (`0700`)**: On macOS/Linux the directory must be owned by the current uid with `0700` permissions. On Windows it lives under the user profile, whose ACL already restricts it to the owner.
- **Unix domain socket path length**: `claude-hub doctor` verifies that the longest socket path under `CLAUDE_CODE_TMPDIR` stays under `struct sockaddr_un.sun_path` (104 bytes on macOS, 108 on Linux; not applicable on Windows).

---

## 3. Decoupled Per-Account Authentication (`claude-profile` / `claude-hub launch`)

Two behavior-identical launchers exist, and the test suite runs every launcher scenario through both:

- **macOS / Linux:** the POSIX `/bin/sh` launcher at `~/.local/bin/claude-profile` (sub-millisecond overhead). Each `claude-<account>` wrapper `exec`s it.
- **Windows (and anywhere as a fallback):** the pure-Python launcher `claude-hub launch <account> [args…]`. The generated `claude-<account>.cmd` wrappers and PowerShell functions call it, and programmatic launches (handoff, pool, stop) on Windows call it in-process so arguments never pass through `cmd.exe` re-parsing. npm `claude.cmd` shims are resolved to the package's native binary for the same reason.

Both launchers:

1. **Eliminates global lock-in**: Runs `unset CLAUDE_CODE_OAUTH_TOKEN` unconditionally so no stale global env var can leak across accounts.
2. **Preserves `default` semantics**: Unsets `CLAUDE_CONFIG_DIR` for `default` so Claude Code continues reading `~/.claude.json` and its default login, while named accounts export `CLAUDE_CONFIG_DIR="$HOME/.claude-<name>"`. Claude Code stores interactive logins in the macOS Keychain (`Claude Code-credentials[-<sha256[:8]>]`) or, on Linux and Windows, in `<config_dir>/.credentials.json`; claude-hub reads both (never logging them) for zero-cost usage checks.
3. **Coexistence of 1-year tokens and interactive logins**:
   - Normally reads `<profile>/oauth_token` and passes `CLAUDE_CODE_OAUTH_TOKEN` **only** into the launched Claude Code process.
   - Skips token injection when `--login`/`--keychain`, `CLAUDE_AUTH_MODE=keychain`, `setup-token`, `auth login`, or `auth logout` is passed.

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
   - Proactive switches only ever move to an account *below* the threshold (two accounts at 96% and 97% never ping-pong), and they are compare-and-swap: when parallel subagent requests of one session all observe the same threshold crossing, the session switches exactly once.
   - Accounts with no usage data yet rank below every known healthy account. Usage knowledge is "sticky": an `OK`/`LIMITED` observation stays authoritative (expired windows count as reset), so a capped account is not retried just because a cache entry aged.
4. **In-place live switching (`claude-switch`) & reactive HTTP 429/401 failover**: Manual switches (`POST /_hub/switch`) and reactive retries happen inside the *same* running `claude` process, with streamed responses forwarded unbuffered (`read1` + `flush`), so running monitors, background shells, thinking signatures, subagents, and scratchpad are unaffected. Failures are classified before acting:
   - `quota`: a `429` whose overall or 5h/7d unified status is `rejected`. The account is marked `LIMITED` and the request moves to the next account. (`overage-status: rejected` is ignored: every account without extra usage reports it on every response.)
   - `throttled`: any other `429` (burst limits, or a request no plan can serve). Retried on at most one other account; the account is never marked limited.
   - `revoked`: a `401` for a revoked token. Fails over and is remembered for 6 hours.
   - `auth`: any other `401`. Fails over only away from a token the router itself substituted; the cached login token is dropped and re-read.
5. **Performance**: Upstream HTTPS connections are kept alive in a small per-host pool (45 s idle TTL, stale-socket check, one transparent retry on a reused connection), so most requests skip the TCP+TLS handshake. Token and registry files are mtime-cached; usage-cache, usage-history and `routes.json` writes happen on a background flusher (at most every 0.5 s) instead of on the request path. `router.log` rotates at 1 MB (`0600`).
6. **Restart resilience & zero-downtime upgrades**: Port, `0600` secret and `routes.json` persist under `~/.claude-shared/router/` (`0700`). `claude-router stop` closes the listener first and lets in-flight responses drain (default 30 s). `claude-router restart` on macOS/Linux performs a **handover**: the running router flushes its state, starts the new code with the listening socket inherited (`pass_fds`), waits until the successor has written the endpoint file, and then drains its own in-flight streams for up to 15 minutes before exiting. The kernel queues new connections on the shared socket throughout, so no connection is ever refused. On Windows (no socket inheritance) the restart drains, then rebinds the same port. Each router reports its version and features on `/_hub/health`; `claude-router status` and `claude-hub doctor` flag a router running older code.
7. **Notifications**: With `claude-router notify important` (default), the router posts a desktop notification (macOS Notification Center via `osascript`, Linux `notify-send`) when a session fails over because of a quota cap or revoked token, or when every account in a pool is exhausted; `all` also reports proactive switches. Notifications are fire-and-forget and rate-limited per event (10 minutes).

---

## 5. Safe Foreground & Background Session Handoff (Legacy / `--direct` / Stopped Sessions)

For stopped sessions or pre-router / `--direct` processes whose API endpoint points directly to `api.anthropic.com`, `claude-handoff` provides safe cross-account process resumption:

1. **Session & CWD Resolution**: Resolves full UUID, 8-char prefix, slot ID, or `latest` across all profiles' daemon rosters, active `sessions/*.json`, `jobs/*/state.json`, live router slots, and shared `projects/` transcripts (with greedy filesystem path decoding if a transcript was pruned).
2. **Live Child Shell & Monitor Inspection**: Scans active child processes of both `FG-LIVE` and `BG-LIVE` Claude PIDs via a single process-table pass (`/proc` on Linux, `ps` on macOS, CIM/Toolhelp32 on Windows), unwrapping Claude Code's shell-snapshot boilerplate to detect and classify active background shells and monitors (excluding MCP servers).
3. **Legacy Scratchpad Sync & Continuity Snapshots**: Copies newer scratchpad files from the OS temp root (`/private/tmp/claude-<uid>/`, `/tmp/claude-<uid>/`, or `%TEMP%\claude`) into `~/.claude-shared/tmp/` (APFS copy-on-write on macOS). When `--stop-source` is used on a non-routed session with active shells/monitors, writes `handoff-continuity-<id>.md` into the shared scratchpad with every running PID and exact command before stopping.
4. **In-Flight Shell & FG Protection**:
   - Live BG/FG sessions with active shells/monitors are kept alive and safely forked (`--fork-session` + pinned `CLAUDE_CODE_TASK_LIST_ID`) unless `--stop-source` is explicitly passed.
   - Quota-blocked BG workers with **0** in-flight child commands are cleanly stopped before resuming the exact session ID.
5. **Background Adoption (`claude-adopt` / `--bg --attach`)**: Launches `--bg --resume <session-id>` on the target account's daemon with preserved `respawnFlags` (`--model`, `--effort`, `--permission-mode`) and immediately attaches your terminal.

---

## 6. Cross-Platform Design

All OS-specific behavior lives in one module, `claude_hub/compat.py`, so the rest of the code base is platform-neutral.

| Concern | macOS / Linux | Windows |
|---|---|---|
| Shared directory links | symlinks | symlinks with Developer Mode, otherwise NTFS junctions (no privilege needed) |
| Shared `history.jsonl` | symlink | symlink, otherwise a hard link (append-only file, so it stays in sync) |
| Account wrappers | `/bin/sh` scripts exporting a hint for locating `claude-hub` | `.cmd` files calling `claude-hub launch` |
| Process liveness | `kill(pid, 0)` plus zombie check | `OpenProcess` + `GetExitCodeProcess` (never `os.kill(pid, 0)`, which sends `CTRL_C_EVENT` on Windows) |
| Process table | `/proc` (Linux), `ps` (macOS) | `Get-CimInstance Win32_Process`, falling back to Toolhelp32 |
| Stopping sessions | `SIGTERM`, then `SIGKILL` with `--kill` | `TerminateProcess` |
| Cross-process locks | `fcntl.flock` | `msvcrt.locking` |
| Router port binding | `SO_REUSEADDR` | `SO_EXCLUSIVEADDRUSE` (Windows `SO_REUSEADDR` would allow port sharing) |
| Detached router daemon | new session (`setsid`) | `DETACHED_PROCESS` + new process group |
| Process hand-off | `execvpe` | foreground child process with Ctrl+C delegated to it |
| Console | ANSI colors | UTF-8 output and virtual-terminal colors enabled automatically |

Every launch path (`claude-hub launch`, `.cmd` wrappers, PowerShell functions, `/bin/sh` wrappers) resolves the `claude-hub` entry point dynamically, so `uv tool`, `pipx`, `pip --user`, editable installs and plain `python -m claude_hub` all work without assuming `~/.local/bin/claude-hub`.

Deleting a profile (`claude-hub remove --delete-dir`) removes links and junctions before deleting files, so the operation can never recurse into `~/.claude-shared` (a real risk on Windows with Python < 3.12, whose `shutil.rmtree` follows junctions).
