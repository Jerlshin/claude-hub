# Troubleshooting

Start with `claude-hub doctor` (or `claude-hub doctor --fix` to repair safe link, permission, and wrapper issues).

## `claude-work`: command not found

Generated wrappers live in `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows). Run `claude-hub doctor` to verify `PATH`, then reload your shell (`exec $SHELL` or open a new terminal). You can always invoke `claude-hub launch <account>` or `claude-hub run` directly.

## PowerShell doesn't load `claude.ps1`

Windows PowerShell blocks profile scripts by default. Allow locally generated scripts once with `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then run `. $PROFILE`. The `.cmd` wrappers work regardless of execution policy.

## `doctor` reports a socket path that is too long

macOS and Linux cap Unix domain socket paths at 104 / 108 bytes. Set a shorter `tmpdir` (e.g. `~/.claude-tmp`) in `~/.claude-shared/accounts.json` and run `claude-hub sync`.

## Live router unresponsive, crashed, or outdated

- Check health and live routes: `claude-hub router status` and `claude-hub router logs --lines 50`.
- Upgrade an outdated router without dropping in-flight streams (POSIX zero-downtime handover): `claude-hub router upgrade`.
- Recover a hung router: `claude-hub router restart --force` (persisted `routes.json` pins reload automatically).
- Inspect tripped circuit breakers after upstream outages: `claude-hub router circuits`.

## Authentication rejected, revoked, or contaminated

- Run `claude-hub accounts --health` to inspect token expiry, organization hashes, and duplicate-token contamination.
- Replace a revoked or expired 1-year setup-token: `claude-hub token <account>` (automatically clears stale revocation blocks in SQLite and usage cache).
- Re-authenticate a native interactive login: `claude-hub launch <account> --login auth login`.
- Never paste the same token into two accounts or export `CLAUDE_CODE_OAUTH_TOKEN` globally in shell RC files.

## Session interrupted mid-stream

`claude-hub` never blindly replays an ambiguous `POST /v1/messages` after request bytes were transmitted (preventing duplicate file edits or tool calls). Inspect `claude-hub sessions --all` and the transcript in your workspace before continuing or resuming.

## Cross-machine sync warnings or conflict copies

- Check peer freshness and clock skew: `claude-hub sync status`.
- **Tampered / wrong key error**: Verify both machines joined with the same passphrase or `sync.key` (`key_id` in `sync status` must match).
- **Transcript conflict copy (`<id>.conflict-<peer>.jsonl`)**: Created intentionally when two computers edited the same session offline so neither machine's work is overwritten.

## SQLite ledger integrity or rollback

- Verify DB integrity anytime via `claude-hub doctor` (`PRAGMA integrity_check`).
- If you upgraded from `v0.5.0` and need to revert to Schema v1, see [docs/migration.md](migration.md#rollback-to-v050-or-v040) (`rollback_v2_to_v1()`).
- For persistent corruption on a single host, stop active sessions, copy `~/.claude-shared/local/` aside as a backup, and restore from `claude-hub sync restore <file>` or `claude-hub sync pull` from a healthy peer.

## Reporting a Problem

Include `claude-hub --version`, OS/Python version, and sanitized reproduction steps in a [GitHub issue](https://github.com/Jerlshin/claude-hub/issues/new/choose). Never attach OAuth tokens, transcripts, `sync.key`, `router/secret`, or `activity.sqlite3`.
