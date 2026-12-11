# Changelog

All notable changes to `claude-hub` will be documented in this file.

## [0.3.0] - 2026-12-11

### Added
- **Native Windows support**: `.cmd` account and shortcut wrappers, a pure-Python launcher (`claude-hub launch <account> [args…]`) that mirrors the POSIX `claude-profile` launcher exactly, PowerShell loader (`claude.ps1`) with `$PROFILE` hooks (`--shell powershell`/`pwsh`), Git Bash support, and NTFS junction / hard-link fallbacks when symlinks need Developer Mode.
- **`scripts/install.ps1`** one-command Windows installer (uv → pipx → pip) that also puts `%USERPROFILE%\.local\bin` on the user `PATH`.
- **Cross-platform compatibility layer** (`claude_hub.compat`): process liveness, process table (`/proc`, `ps`, CIM/Toolhelp32), termination, detached daemons, file locks (`fcntl`/`msvcrt`), link handling, link-safe deletion and console setup.
- **Install-method-agnostic wrappers**: generated wrappers and loaders locate `claude-hub` dynamically (uv tool, pipx, pip `--user`, editable installs or `python -m claude_hub`) instead of assuming `~/.local/bin/claude-hub`.
- Linux/Windows `.credentials.json` interactive logins are recognized for status, pooling, handoff eligibility and zero-cost usage checks; `--login` alias for `--keychain`.
- `claude-hub doctor` reports platform/Python details, the resolved `claude-hub` entry point, `PATH` setup, PowerShell hooks and PowerShell/Windows token exports.
- CI now tests Windows, macOS and Linux on Python 3.10 – 3.14, parse-checks the PowerShell installer and smoke-tests the CLI.

### Fixed
- `claude-hub remove --delete-dir` could follow Windows junctions into `~/.claude-shared` on Python < 3.12; deletion is now link-safe and refuses protected directories (home, shared state, default profile, bin dir).
- Router: a failure after the response started streaming wrote a second HTTP status line into the stream; it now closes the connection cleanly instead.
- Router: malformed control payloads (non-numeric thresholds, bad PIDs, non-object JSON, invalid chunked framing or `Content-Length`) crashed the request thread instead of returning HTTP 400; control bodies are size-capped.
- Router: non-ASCII secrets raised `TypeError` in the constant-time comparison; compressed `401` bodies are now decoded before revocation detection; the daemon falls back to another port if its port is taken at bind time and reports early startup crashes.
- Router: Windows `SO_REUSEADDR` allowed another process to bind the same port; `SO_EXCLUSIVEADDRUSE` is used instead.
- Usage: an expired-scope login token was reported as "no token" instead of falling back to header telemetry; concurrent CLI and router cache writes could drop each other's accounts (now serialized with file locks).
- Probe and usage dashboards no longer abort when one account's probe raises.
- `pid_alive` crashed on out-of-range PIDs, and `terminate_process` now refuses `0`/`-1` (which would signal a whole process group or every user process).
- Relative `CLAUDE.md` symlinks were misdetected; subprocess timeouts in `claude-stop` raised uncaught exceptions; `claude-hub token` crashed without a TTY; a corrupt `accounts.json` produced a traceback instead of a clear error.
- Default-account credential detection checked the wrong `.claude.json` path during pooling and `--to auto` selection.
- `claude-sessions --cwd` now compares paths case-insensitively on Windows; scratchpad counting tolerates unreadable directories.

### Changed
- Version is now single-sourced from `claude_hub/__init__.py`; the package ships `py.typed`.
- `launch`, `exec` and `hub` are reserved account names.
- Rewrote the `claude-hub` overview and per-command help: grouped by workflow, accurate on every OS (interactive `--login` instead of Keychain-only wording, PowerShell setup), fits 100 columns, and `claude-hub help launch` / `claude-hub launch --help` now document the launcher, its flags and environment variables.
- `claude-hub doctor` reports optional integrations (such as PowerShell functions) as `INFO` rather than warnings; with `CLAUDE_HUB_HOME` set, PowerShell profile paths are derived from that home instead of the real `$PROFILE`.

## [0.2.0] - 2026-12-10

### Added
- **Unified Multi-Account Pool Station (`claude-hub pool` / `claude-pool`)**: Launch Claude Code backed by your entire fleet of accounts — or pass `-a work,backup` to pool 2–3 chosen accounts interchangeably — with `--resume`, `--bg`, `--threshold`, and `--policy`.
- **Proactive pre-limit account switching (default `96%`)**: Both pre-flight (before sending `/v1/messages`) and post-response (immediately after an HTTP 200 pushes `5h` or `7d` utilization to `>= threshold`), the local router pre-switches the session to the next optimal account in its pool BEFORE Claude Code ever hits 100% — plus reactive HTTP 429/401 failover as a safety net.
- **Intelligent expiry-first scheduler (`smart` policy, default)**: Prioritizes spending tokens whose weekly (`7d`) or active `5h` windows expire soonest (avoiding wasted expiring quotas) while protecting weekly caps, applying an anti-thrash runway guard, and automatically re-admitting accounts once their reset timestamp elapses. Configurable via `claude-router policy smart|headroom|priority` and `claude-router threshold <50-99>`.
- **Default `--dangerously-skip-permissions` with `--safe-permissions` opt-out**: `claude-profile`, `claude-pool`, `claude-handoff`, and `claude-adopt` now pass `--dangerously-skip-permissions` automatically for interactive/resumed sessions (skipping management subcommands and explicit `--permission-mode`/`--restricted`/`--safe-mode` flags; opt out anytime with `--safe-permissions` or `CLAUDE_HUB_SKIP_PERMISSIONS=0`).
- **Zero-restart live account switching (`claude-hub switch` / `claude-switch`)**: Local loopback auth-routing daemon (`claude-hub router` / `claude-router`) on `127.0.0.1` lets you hot-swap any running Claude Code session's account or live `--pool` in place with **0ms downtime** — keeping all running monitors, background shells, subagents, thinking state, scratchpad, and terminal context 100% untouched.
- **Router performance & hardening**: Reuses a single TLS context across HTTPS requests, mtime-caches `accounts.json` and per-account `oauth_token` files (<1ms routing overhead), mirrors usage state in memory, and rotates `router.log` at 1 MB (`0600`).
- **Unified `claude-usage` quota dashboard & graph**: Displays a **Unified Fleet Capacity** overview (5h pool, 7d pool, and proportional multi-account usable headroom bar) plus a high-precision 1/8-block dual-window bar graph (`0%..100%`) showing **both** 5-hour session and 7-day weekly status, exact reset countdowns, live session tags (`[fg:1]`, `[bg:1 ⚡]`), rolling trend sparklines, proactive high-usage switch hints, `--compact` table mode, and `--watch [sec]` live refresh.
- **Live child shell & monitor detection across both FG and BG sessions**: `claude-sessions`, `claude-switch`, `claude-handoff`, and `claude-stop` now inspect active background shells and monitors spawned by live foreground and background Claude processes (unwrapping Claude Code's shell-snapshot boilerplate cleanly).
- **FG-LIVE protection & scratchpad continuity snapshots**: For legacy/direct sessions started without the router, `claude-handoff` protects running foreground sessions and their shells/monitors (auto-forking by default, or saving `handoff-continuity-<id>.md` into the shared scratchpad when `--stop-source` is passed).
- **Rich, scenario-driven help & router doctor checks**: `claude-hub` / `--help` and `claude-hub help <command>` walk through `claude-pool`, zero-restart switching, proactive rotation, permissions defaults, and legacy handoffs with copy-pasteable examples; `claude-hub doctor` audits `0700`/`0600` router permissions and status.

## [0.1.0] - 2026-12-08

### Added
- Registry-driven multi-account architecture (`~/.claude-shared/accounts.json`) with `init`, `add`, `remove`, `priority`, and `sync`.
- Full cross-account state unification across 17 entries (`projects`, `tasks`, `plans`, `todos`, `teams`, `agent-memory`, `agents`, `commands`, `output-styles`, `rules`, `workflows`, `file-history`, `paste-cache`, `plugins`, `session-env`, `skills`, `history.jsonl`) with non-destructive merging.
- Persistent shared scratchpad (`CLAUDE_CODE_TMPDIR=~/.claude-shared/tmp`) with `0700` non-symlink enforcement, macOS 104-byte UDS path validation, and APFS copy-on-write legacy `/tmp` cloning.
- Portable zero-dependency POSIX `/bin/sh` launcher (`claude-profile`) eliminating global `CLAUDE_CODE_OAUTH_TOKEN` lock-in while supporting both 1-year `oauth_token` files and `--keychain` interactive logins.
- Seamless foreground and background session handoff (`handoff` / `adopt`), automatic `CLAUDE_CODE_TASK_LIST_ID` pinning across forks, in-flight shell command protection, and `--to auto` fallback selection.
- Safe cross-account session stopper (`claude-hub stop` / `claude-stop`) supporting both background daemon workers and verified foreground PIDs by session ID, with in-flight shell protection, `--account`, `--force`, `--kill`, `--rm`, and `--dry-run`.
- Built-in 1-year token manager (`claude-hub token`) with format validation, duplicate-paste protection, and automatic probe-cache invalidation.
- Live 5-hour session and 7-day weekly quota dashboard (`claude-hub usage` / `claude-usage`) with concurrent HTTP inspection, color-coded progress bars, exact reset countdowns, `★ Recommended` headroom ranking, zero-token Keychain `/api/oauth/usage` support, and `--local` telemetry.
- Rich color-coded grouped help (`claude-hub help [command]`) with real-world examples and shortcuts.
- Concurrent live API/quota probing (`claude-accounts --probe`) with token-fingerprint-aware TTL caching.
- Terminal-width-aware ANSI/Unicode rendering engine (`ui.py`) with dynamic gutters, middle path elision, clean tree sub-lines, `NO_COLOR`, and `--json` output.
- Comprehensive security & integrity auditor (`claude-hub doctor [--probe] [--fix]`) and auto-generated Fish/Zsh/Bash shell loaders.
