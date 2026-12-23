# Troubleshooting

Start with `claude-hub doctor`; `claude-hub doctor --fix` repairs links, permissions and wrappers.

## `claude-work`: command not found

The wrappers live in `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows). `claude-hub doctor` reports whether that directory is on `PATH`. Then reload your shell or open a new terminal. You can always run `claude-hub launch work` directly.

## PowerShell doesn't load the claude-hub functions

Windows PowerShell blocks profile scripts by default. Allow locally created scripts once with `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then run `. $PROFILE`. The `.cmd` wrappers work regardless of execution policy.

## `doctor` reports a socket path that is too long

Claude Code creates Unix sockets under its temp directory, and macOS/Linux limit socket paths to 104/108 bytes. Move the scratchpad to a shorter path by editing `tmpdir` in `~/.claude-shared/accounts.json` (for example `~/.claude-tmp`) and run `claude-hub sync`.

## An account shows `REVOKED` or `no login`

Mint a new token with `claude-hub token <account>`, or log in interactively with `claude-<account> auth login`. Check with `claude-hub status --probe`.

## The router won't start, or a session isn't live-switchable

Check `claude-router status` and `claude-router logs`.

- Sessions launched with `--direct`, with `CLAUDE_HUB_PROXY=0`, or with a custom `ANTHROPIC_BASE_URL` aren't routed; use `claude-handoff` for those.
- If the default port is busy, the router picks another free port automatically.
- If status reports the router as outdated, run `claude-router restart`.
- If it reports the router as unresponsive, run `claude-router restart --force`.

## Something else

Run `CLAUDE_HUB_DEBUG=1 claude-hub <command>` for a full traceback and [open an issue](https://github.com/Jerlshin/claude-hub/issues/new/choose) with the output.
