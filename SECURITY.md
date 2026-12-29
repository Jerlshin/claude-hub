# Security Policy

## Trust Boundary

`claude-hub` is a personal multi-account CLI orchestrator intended for a single trusted OS user per machine. All profiles registered on one host share project transcripts, tasks, plans, and skills through `~/.claude-shared/`; only register accounts whose local project data you trust together.

## Credential Isolation & Secret Hygiene

1. **Zero secrets in shell configs**: Generated `claude.fish`, `claude.zsh`, `claude.bash`, and `claude.ps1` loaders—and hooks added to shell RC files—never contain tokens or global `CLAUDE_CODE_OAUTH_TOKEN` exports. `claude-hub doctor` flags any leaked token or global export as `FAIL`.
2. **Owner-only permissions (`0600` / `0700`)**:
   - `~/.claude*/oauth_token`, `~/.claude*/oauth_token.meta`, `~/.claude-shared/accounts.json`, `~/.claude-shared/local/activity.sqlite3`, `~/.claude-shared/local/sync.key`, `~/.claude-shared/local/sync.json`, and router control files are written atomically with mode `0600`.
   - `~/.claude-shared/`, `~/.claude-shared/local/`, `~/.claude-shared/tmp/` (`CLAUDE_CODE_TMPDIR`), and `~/.claude-shared/router/` are enforced as real (non-symlink) `0700` directories.
   - On Windows, all state lives under `%USERPROFILE%`, protected by user-profile NTFS ACLs.
3. **Loopback-only authenticated live router**:
   - Binds strictly to `127.0.0.1` (`SO_EXCLUSIVEADDRUSE` on Windows).
   - Every proxy path (`/r/<secret>/...`) and control endpoint (`/_hub/*`, `X-Claude-Hub-Secret`) verifies the per-host `0600` random secret using `hmac.compare_digest`.
   - Router logs and SQLite tables store only operational telemetry (timestamps, account names, model IDs, token counts, latencies, HTTP status codes)—never OAuth tokens, API keys, secrets, prompt text, or response bodies.
4. **Process-scoped injection & external gateway guard**:
   - Both launchers (`claude-profile` and `claude-hub launch`) clear inherited `CLAUDE_CODE_OAUTH_TOKEN` and inject the profile's token only into the launched `claude` process.
   - Launchers refuse to inject a personal setup-token when an external `ANTHROPIC_BASE_URL` is configured.
5. **Cross-machine sync encryption & credential firewall**:
   - All cross-machine sync segments (`seg-*.enc`), heartbeats, opt-in transcripts, and encrypted backups use **AES-256-GCM** authenticated encryption (with scrypt key derivation for passphrases and AAD context binding). Tampered segments fail authentication and are rejected.
   - A strict recursive serialization firewall (`SyncFirewallError`) inspects every outbound and inbound payload and refuses any key or value matching OAuth/API tokens (`sk-ant-*`), refresh tokens, local PIDs, or raw secret blobs.
   - Credentials remain strictly machine-local (each machine authenticates its own profiles independently).
   - Sync passphrases are never accepted as CLI flags (avoiding `ps` and shell-history leaks); use hidden prompts, `--passphrase-stdin`, or a `0600` `--key-file`.
6. **Cross-account contamination detection**:
   - `claude-hub token` rejects pasting a token already stored under another account.
   - `claude-hub doctor` and `claude-hub accounts --health` detect duplicate token fingerprints (`FAIL`) and shared organization UUIDs (`warning`).
7. **Link-safe deletion**: `claude-hub remove --delete-dir` unlinks symlinks and NTFS junctions before deleting files so it never recurses into `~/.claude-shared`.

## Auditing Your Installation

Run `claude-hub doctor` at any time to verify permissions, symlink integrity, tmpdir ownership, SQLite integrity, credential isolation, sync configuration, router permissions, and shell RC hygiene.

## Supported Versions

| Version | Supported |
|---|:---:|
| 1.0.x | Yes |
| 0.5.x | Security migration to 1.0.x |
| < 0.5 | No |

## Reporting a Vulnerability

Report security issues privately via [GitHub Security Advisories](https://github.com/Jerlshin/claude-hub/security/advisories/new). Include the `claude-hub` version, OS, and reproduction steps, and **never include real tokens or credentials**.
