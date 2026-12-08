# Security Policy

## Secret Handling Guarantees

`claude-hub` is designed around strict credential hygiene:

1. **Zero secrets in shell configs**: `claude.fish`, `claude.zsh`, `claude.bash`, `~/.zshrc`, `~/.bashrc`, and `~/.config/fish/config.fish` never contain tokens or global `CLAUDE_CODE_OAUTH_TOKEN` exports.
2. **Owner-only permissions (`0600` / `0700`)**:
   - `~/.claude*/oauth_token`, `~/.claude*/oauth_token.meta`, `~/.claude-shared/accounts.json`, and `~/.claude-shared/.probe-cache.json` are written atomically with mode `0600`.
   - `~/.claude-shared/tmp` (`CLAUDE_CODE_TMPDIR`) is enforced as a real (non-symlink) `0700` directory owned by the current UID, matching Claude Code's `O_NOFOLLOW` check.
3. **Process-scoped injection**: `claude-profile` clears any inherited `CLAUDE_CODE_OAUTH_TOKEN` and injects the profile's token only into the `exec`'d `claude` process.
4. **Zero secret printing**: `claude-hub status`, `sessions`, `doctor`, `handoff --dry-run`, `--json`, and probe caches never log, store, or display raw OAuth tokens (probe cache stores only a truncated SHA-256 fingerprint for cache invalidation on rotation).

## Auditing Your Installation

Run `claude-hub doctor` at any time to verify permissions, symlink integrity, tmpdir ownership, and shell RC secret hygiene.

## Reporting a Vulnerability

Please report security issues privately via [GitHub Security Advisories](https://github.com/Jerlshin/claude-hub/security/advisories/new) rather than opening a public issue.
