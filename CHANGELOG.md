# Changelog

All notable changes to `claude-hub` will be documented in this file.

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
