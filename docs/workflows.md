# Everyday Workflows

## 1. Handling a 5-Hour or Weekly Usage Limit Mid-Task

Suppose you are running a multi-step session on `claude-work` (`3e9e32c0`) with 34 tasks and a scratchpad, and it hits its weekly quota limit:

```bash
# Check live 5h/7d quotas and see which backup account has the most headroom
claude-usage

# Inspect active/blocked sessions across all accounts
claude-sessions

# Option A: Resume interactively in your current terminal on a specific backup account
claude-handoff 3e9e32c0 --to backup

# Option B: Let claude-hub pick the blocked session and highest-headroom available account
claude-handoff --to auto

# Option C: Adopt the session into the backup account's background daemon and attach
claude-adopt 3e9e32c0 --to backup
```

Your resumed session starts in the original repository directory with:
- Full conversation history
- The exact same task checklist (`CLAUDE_CODE_TASK_LIST_ID` pinned)
- Shared `plans/`, `todos/`, `skills/`, `plugins/`, and persistent `CLAUDE_CODE_TMPDIR` scratchpad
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
pbpaste | claude-hub token team --from-stdin
```

`claude-hub token` validates format, blocks accidental duplicate pastes across accounts, writes `0600` `oauth_token` + `oauth_token.meta`, and immediately invalidates any cached `REVOKED` probe status.

---

## 4. Switching Between 1-Year Token and Interactive Keychain Login

Both auth methods coexist per profile without overwriting each other:

```bash
claude-work                    # Uses ~/.claude-work/oauth_token (1-year token)
claude-work --keychain         # Uses ~/.claude-work Keychain OAuth login for this run
claude-work auth login         # Interactive Keychain login (automatically skips oauth_token)
```

---

## 5. Adding or Removing Accounts

```bash
# Add a new profile
claude-hub add client-x dev@client-x.io --priority 2
claude-hub token client-x
source ~/.config/fish/config.fish   # or ~/.zshrc / ~/.bashrc

# Adjust --to auto fallback order (lower number = picked first)
claude-hub priority client-x 1

# Unregister a profile safely (preserves ~/.claude-client-x by default)
claude-hub remove client-x
```

---

## 6. IDE, T3 Code, and Automation Integration

Because `claude-hub sync` writes standalone POSIX executables into `~/.local/bin/claude-<profile>`, tools that spawn Claude Code without loading your interactive shell (such as T3 Code, cron jobs, CI runners, or subagents) work automatically by pointing their binary path to:

- `~/.local/bin/claude-default`
- `~/.local/bin/claude-<name>`

For scripting and status bars, pass `--json` to `claude-hub status`, `claude-hub sessions`, `claude-hub doctor`, or `claude-hub handoff --dry-run`.
