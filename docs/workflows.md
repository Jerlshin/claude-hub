# Everyday Workflows

## 1. Unified Multi-Account Pool Station (`claude-pool`)

Launch a single Claude Code session backed by your entire quota pool — or pin 2–3 specific accounts interchangeably — with zero restarts:

```bash
# Pool ALL configured healthy accounts (starts with --dangerously-skip-permissions by default)
claude-pool

# Interchangeably pool just 2 or 3 specific accounts
claude-pool -a work,backup
claude-pool -a work,backup,team --threshold 95

# Resume an existing session inside the unified pool
claude-pool --resume 3e9e32c0

# Opt out of default --dangerously-skip-permissions anytime
claude-pool --safe-permissions
```

The local loopback router (`127.0.0.1`) automatically:
- Picks accounts using the **`smart` (expiry-first)** policy — prioritizing tokens whose weekly (`7d`) or active `5h` windows expire soonest so unused quotas are never wasted.
- **Pre-emptively rotates at `96%`** (on either `5h` or `7d`) *before* Claude Code ever hits 100%, keeping all running monitors, background shells, subagents, thinking signatures, and scratchpad files 100% untouched.
- Catches unexpected HTTP `429` / `401` bursts mid-turn and retries transparently on the next eligible account in the pool.

### Live Switching & Router Controls

```bash
# 1. Check unified fleet capacity + 5h & 7d bar graph
claude-usage
claude-usage --watch            # Auto-refreshing live dashboard

# 2. Inspect active sessions (⚡ = routed, live-switchable)
claude-sessions

# 3. Switch accounts or update a running session's failover pool LIVE (0ms downtime!)
claude-switch 3e9e32c0 --to backup
claude-switch --to auto                      # Auto-pick best expiry-aware account
claude-switch 3e9e32c0 --pool work,backup    # Pin running session's pool live
claude-switch --all --to auto                # Move all live routed sessions at once

# 4. Tune the local router live (zero restart)
claude-router status            # View port, threshold, policy & live slots
claude-router threshold 96      # Proactive pre-switch threshold (50-99, default 96)
claude-router policy smart      # smart (expiry-first) | headroom | priority
claude-router failover on       # Enable proactive + HTTP 429/401 failover (default)
claude-router logs              # Inspect recent proactive switches & failovers
```

---

## 2. Handing Off Stopped, Legacy, or `--direct` Sessions

If a session is already stopped or was started before the router / with `--direct`:

```bash
# Option A: Keep the old window + its running shells/monitors untouched; fork onto backup
claude-handoff 3e9e32c0 --to backup --fork

# Option B: Save active shell/monitor commands to scratchpad, stop old session & resume exact ID
claude-handoff 3e9e32c0 --to backup --stop-source

# Option C: Adopt the session into the backup account's background daemon and attach
claude-adopt 3e9e32c0 --to backup

# Preview the exact plan without changing anything
claude-handoff 3e9e32c0 --to auto --dry-run
```

Your resumed session starts in the original repository directory with:
- Full conversation history
- The exact same task checklist (`CLAUDE_CODE_TASK_LIST_ID` pinned)
- Shared `plans/`, `todos/`, `skills/`, `plugins/`, and persistent `CLAUDE_CODE_TMPDIR` scratchpad (including `handoff-continuity-<id>.md` if `--stop-source` captured running shells/monitors)
- Preserved `--model`, `--effort`, and `--permission-mode` flags

---

## 2. Background Sessions with Running Child Commands

If the quota-blocked background worker still has live shell commands running (e.g., a long-running build, watcher, or GPU monitor):

- `claude-handoff` detects `inFlight.tasks > 0` and **refuses to kill the source worker** by default.
- It keeps the source worker alive, forks cleanly if launching in foreground mode, and pins `CLAUDE_CODE_TASK_LIST_ID` to the original session ID so your tasks remain unified.
- If you *want* to terminate the source worker first, pass `--stop-source`:
  ```bash
  claude-handoff 3e9e32c0 --to backup --stop-source
  ```
- Or stop any live background or foreground session directly by ID across any account (preserving transcripts, tasks, plans, and scratchpad):
  ```bash
  claude-stop 3e9e32c0                       # Safe graceful stop (refuses if shell cmds are in flight)
  claude-stop 3e9e32c0 --force               # Force-stop even with in-flight commands
  claude-stop 3e9e32c0 --force --rm          # Stop and also remove from `claude agents`
  claude-stop b2c246e1 --account default     # Stop only on a specific account
  ```

---

## 3. Rotating or Minting a 1-Year Setup Token

If an account's token expires or is revoked server-side (`✕ REVOKED` in `claude-accounts --probe`):

```bash
# Interactive browser flow isolated to that profile
claude-hub token team

# Or non-interactive from stdin / file (useful when minted on another host)
pbpaste | claude-hub token team --from-stdin          # macOS
xclip -o | claude-hub token team --from-stdin         # Linux (X11)
Get-Clipboard | claude-hub token team --from-stdin    # Windows PowerShell
claude-hub token team --file ./token.txt              # any OS
```

`claude-hub token` validates format, blocks accidental duplicate pastes across accounts, writes `0600` `oauth_token` + `oauth_token.meta`, and immediately invalidates any cached `REVOKED` probe status.

---

## 4. Switching Between 1-Year Token and Interactive Login

Both auth methods coexist per profile without overwriting each other. The interactive login lives in the macOS Keychain, or in `<profile>/.credentials.json` on Linux and Windows:

```bash
claude-work                    # Uses ~/.claude-work/oauth_token (1-year token)
claude-work --login            # Uses the profile's interactive login for this run (alias: --keychain)
claude-work auth login         # Interactive login (automatically skips oauth_token)
```

---

## 5. Adding or Removing Accounts

```bash
# Add a new profile
claude-hub add client-x dev@client-x.io --priority 2
claude-hub token client-x
exec $SHELL                         # macOS / Linux  (PowerShell: . $PROFILE)

# Adjust --to auto fallback order (lower number = picked first)
claude-hub priority client-x 1

# Unregister a profile safely (preserves ~/.claude-client-x by default)
claude-hub remove client-x
```

---

## 6. IDE, T3 Code, and Automation Integration

Because `claude-hub sync` writes standalone executables into `~/.local/bin`, tools that spawn Claude Code without loading your interactive shell (IDEs, T3 Code, cron jobs, Task Scheduler, CI runners, or subagents) work automatically by pointing their binary path to:

- `~/.local/bin/claude-default` / `~/.local/bin/claude-<name>` (macOS & Linux)
- `%USERPROFILE%\.local\bin\claude-default.cmd` / `claude-<name>.cmd` (Windows)
- or, on any OS, the portable form: `claude-hub launch <name> [claude args…]`

For scripting and status bars, pass `--json` to `claude-hub status`, `claude-hub sessions`, `claude-hub doctor`, or `claude-hub handoff --dry-run`.

---

## 7. Windows Tips

- **Install & PATH:** `scripts/install.ps1` installs claude-hub and adds `%USERPROFILE%\.local\bin` to your user `PATH`, so the `claude-<name>.cmd` wrappers work from `cmd.exe`, PowerShell, Windows Terminal and IDEs.
- **PowerShell functions:** `claude-hub init --install-shell --shell powershell` hooks your `$PROFILE` with `claude.ps1`, which defines `claude`, `claude-<name>`, `claude-pool`, `claude-switch`, etc. If profiles are blocked, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.
- **Special characters:** prefer the PowerShell functions (or `claude-hub launch <name> …`) over `.cmd` wrappers when passing prompts that contain `%`, `^`, `&` or quotes: they bypass `cmd.exe` argument re-parsing entirely.
- **Symlinks vs. junctions:** with Developer Mode on, shared state uses symlinks; otherwise junctions and a hard-linked `history.jsonl`. `claude-hub doctor` accepts both, and `claude-hub sync` repairs anything Claude Code replaced.
- **Git Bash / MSYS2:** source `~/.claude-shared/shell/claude.bash`; it calls the Python launcher with Windows paths.
