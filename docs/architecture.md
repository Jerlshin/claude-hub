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

Both launchers

1. **Eliminates global lock-in**: Runs `unset CLAUDE_CODE_OAUTH_TOKEN` unconditionally so no stale global env var can leak across accounts.
2. **Preserves `default` semantics**: Unsets `CLAUDE_CONFIG_DIR` for `default` so Claude Code continues reading `~/.claude.json` and its default login, while named accounts export `CLAUDE_CONFIG_DIR="$HOME/.claude-<name>"`. Claude Code stores interactive logins in the macOS Keychain (`Claude Code-credentials[-<sha256[:8]>]`) or, on Linux and Windows, in `<config_dir>/.credentials.json`; native Claude Code owns refresh. The scheduler checks Keychain item metadata or grant availability and expiry metadata on disk.
3. **Coexistence of 1-year tokens and interactive logins**:
   - Normally reads `<profile>/oauth_token` and passes `CLAUDE_CODE_OAUTH_TOKEN` **only** into the launched Claude Code process.
   - Skips token injection when `--login`/`--keychain`, `CLAUDE_AUTH_MODE=keychain`, `setup-token`, `auth login`, or `auth logout` is passed.

---

## 4. What the hub can observe

Native profile environments identify launch intent. [Claude hooks](https://code.claude.com/docs/en/hooks) report UserPromptSubmit, Stop, StopFailure and Interrupt. Profile and config directory must agree. An observed completion is evidence of a finished turn under a local profile. The hub cannot independently verify a billing principal, a login change inside a running client, or an external service's side effect. No PID or quota sample proves progress. Status line fields update only supplied windows. Native transient throttles may be indistinguishable from quota rejection.

For a monitored prompt the hub records the current end of its own shared transcript. A later status or terminal hook reads new complete lines, restricted to the matching session under shared projects, at most the last 8 MiB per observation. Copied fork history, missing identifiers, unmonitored work and partial final lines are excluded. Native transcript formats, status line fields, daemon metadata, task-list IDs and scratchpad layout depend on the installed Claude Code version. Test these locally after upgrading Claude Code.

The local SQLite file is `~/.claude-shared/local/activity.sqlite3`. Schema version 1 uses short transactions, an immediate write transaction for decisions and reservations, and a three-second busy timeout. No prompt, response, raw error body or shell command belongs in the ledger. It contains profile names, local paths, model names, session IDs, outcomes, timing and counts, plus a short token fingerprint for invalidation. Keep it private. Roughly 50,000 events and 100,000 observed messages are retained, pruning every 256 events. Quota windows retain the last reading per profile, authentication method and key. Launchers supply a short setup token fingerprint so a late hook cannot revoke the replacement token. On POSIX this needs system sha256sum or shasum. If neither exists the hook skips setup quota and rejection updates. Interactive login changes inside one profile are not distinguishable. Legacy JSON is read in place. The quota cache and history remain available for existing commands.

History uses UTC calendar days, Monday weeks, months or years, by observation time. Coverage spans the first through last retained message, with possible gaps. Each assistant message ID (request ID fallback) is hashed and counted once across profiles and shared transcripts. Repeated cumulative counts use the largest observed value per field. Distinct responses count individually even in a failed turn. Error events add no invented tokens. Unknown counts remain null, and aggregates total only known fields. The [standard API price snapshot](https://platform.claude.com/docs/en/about-claude/pricing) checked 2026-12-27 covers exact Sonnet 4.5/4.6, Opus 4.5–4.8 and Haiku 4.5 IDs at $3, $5 and $1 per million input respectively. Output, cache creation and reads use 5×, 1.25× and 0.1× input, assuming five-minute writes. Incomplete or unpriced rows are excluded from the estimate. Subscription invoices, discounts and extra fees are outside the estimate.

Only the local test transport measures response first-byte time, elapsed request time, attempt count, acceptance and body bytes delivered. Native CLI traffic bypasses this transport. Internal retries, individual request timing and some interruption causes are unknown in native mode. A live client and an unmatched prompt-start hook indicate a pending turn. Check [workflows](workflows.md) for recovery.

## 5. Machine boundaries

`sync` reconciles profiles on one machine. It keeps divergent siblings and local merge backups. There is no network sync or machine import. Do not mirror the shared directory. A future export could carry immutable token observations keyed by response ID, with maxima on duplicate imports. Transcript branches, tasks, plans and memory would need explicit conflict copies for offline edits, a manifest of hashes, temporary staging and atomic publish after verification. Keep credentials, account mappings, user settings, paths, scratch state, PIDs, locks, sockets, live jobs, local DB and router state on their originating machine.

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
