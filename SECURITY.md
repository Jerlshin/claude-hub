# Security Policy

## Trust boundary

Use one trusted OS user per installation. All shared profiles can see common project history, memory, scripts and tool settings. Do not combine accounts whose data must remain separate. The local observation database holds sensitive metadata including session IDs and paths. Keep its parent directory private. Never sync authentication or machine state. Only use the legacy loopback transport in isolated synthetic environments. See [migration](docs/migration.md).

## Secret handling

`claude-hub` is designed around strict credential hygiene:

1. **Zero secrets in shell configs**: the generated `claude.fish`, `claude.zsh`, `claude.bash` and `claude.ps1` loaders, and the hooks added to `~/.zshrc`, `~/.bashrc`, `~/.config/fish/config.fish` and PowerShell `$PROFILE`, never contain tokens or global `CLAUDE_CODE_OAUTH_TOKEN` exports.
2. **Owner-only permissions (`0600` / `0700`)**:
   - `~/.claude*/oauth_token`, `~/.claude*/oauth_token.meta`, `~/.claude-shared/accounts.json`, `~/.claude-shared/.probe-cache.json`, and `~/.claude-shared/.usage-cache.json` are written atomically with mode `0600`.
   - `~/.claude-shared/tmp` (`CLAUDE_CODE_TMPDIR`) is enforced as a real (non-symlink) `0700` directory owned by the current UID, matching Claude Code's `O_NOFOLLOW` check.
   - `~/.claude-shared/router/` (`0700`) stores the local loopback router's `secret`, `endpoint`, `config.json`, `state.json`, `routes.json`, and `router.log` with mode `0600`.
   - On Windows, where NTFS has no POSIX mode bits, all state lives under `%USERPROFILE%`, whose default ACL grants access only to the user, SYSTEM and Administrators.
3. **Loopback-only authenticated live router**:
   - The live switching router binds strictly to `127.0.0.1` (never exposed to LAN/external interfaces), with `SO_EXCLUSIVEADDRUSE` on Windows so no other process can share its port.
   - Every proxy path (`/r/<secret>/...`) and control endpoint (`/_hub/*`, `X-Claude-Hub-Secret`) enforces constant-time verification (`hmac.compare_digest`) of the `0600` per-host random secret.
   - Router logs record only timestamps, slot/session IDs, account names, and HTTP status codes — never tokens, secrets, or prompt/response bodies.
4. **Process-scoped injection**: both launchers (`claude-profile` and `claude-hub launch`) clear any inherited `CLAUDE_CODE_OAUTH_TOKEN` and inject the profile's token only into the launched `claude` process.
5. **Link-safe deletion**: `claude-hub remove --delete-dir` removes links and junctions before deleting files, so it can never recurse into shared state, and refuses to delete protected directories.
6. **Output hygiene**: `claude-hub status`, `sessions`, `router`, `switch`, `doctor`, `handoff --dry-run`, `--json`, and probe caches omit raw profile credentials (probe/usage caches store only a truncated SHA-256 fingerprint for cache invalidation on rotation).

Child process arguments, debug output and user-supplied flags may themselves contain sensitive data. Avoid secrets in arguments, review continuity notes locally, and redact diagnostics.

## Auditing Your Installation

Run `claude-hub doctor` at any time to verify permissions, symlink integrity, tmpdir ownership, and shell RC secret hygiene.

## Supported Versions

Security fixes are released for the latest minor version. Please upgrade before reporting.

| Version | Supported |
|---|:---:|
| 0.5.x | ✅ |
| < 0.5 | ❌ |

## Reporting a Vulnerability

Please report security issues privately via [GitHub Security Advisories](https://github.com/Jerlshin/claude-hub/security/advisories/new) rather than opening a public issue. Include the claude-hub version, OS, and reproduction steps, and **never include real tokens**. You can expect an acknowledgement within a few days.
