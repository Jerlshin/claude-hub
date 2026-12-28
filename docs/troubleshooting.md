# Troubleshooting

Start with `claude-hub doctor`; `claude-hub doctor --fix` repairs links, permissions and wrappers.

## `claude-work`: command not found

The wrappers live in `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows). `claude-hub doctor` reports whether that directory is on `PATH`. Then reload your shell or open a new terminal. You can always run `claude-hub launch work` directly.

## PowerShell doesn't load the claude-hub functions

Windows PowerShell blocks profile scripts by default. Allow locally created scripts once with `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then run `. $PROFILE`. The `.cmd` wrappers work regardless of execution policy.

## `doctor` reports a socket path that is too long

Claude Code creates Unix sockets under its temp directory, and macOS/Linux limit socket paths to 104/108 bytes. Move the scratchpad to a shorter path by editing `tmpdir` in `~/.claude-shared/accounts.json` (for example `~/.claude-tmp`) and run `claude-hub sync`.

## Missing observations

Check the chosen profile with `claude-hub status` and inspect installed hooks in Claude Code. Restart the client after `claude-hub observe --install` and `claude-hub statusline --install`. Hooks require a Claude Code version with the corresponding events enabled. Headless clients might never invoke the status line. A custom status line, policy disabling hooks, interrupted turn, unavailable transcript, client-side account change or a missing profile environment can leave observations incomplete. Check native `/usage` and `/status` when uncertain. `status --probe` actually runs one prompt per account and can spend quota.

## Authentication rejected

For a setup file run `claude-hub token work`. For a native login use `claude-hub launch work --login auth login`. Substitute the affected profile. Existing setup files take precedence over interactive login unless explicitly disabled. Never paste an access token into the setup-token flow. After native sign-in, run a supervised turn with `claude-hub launch work --login` and the observation hooks enabled. A successful turn or explicit successful native probe clears a recorded native login failure. Setup and login failures stay separate.

## Interrupted task

Inspect `claude-hub overview --json` and `claude-hub sessions --all`. An unconfirmed turn may have performed external work. Check the transcript, task list, job roster, files and any running children before resuming. See [operation boundaries](workflows.md). A legacy router must be retired when idle. A native session has no live switch endpoint.

## Activity database unavailable

Wait for other writers and retry. If corruption persists, finish active clients and close readers first. Make a private backup of the entire `~/.claude-shared/local` directory, then move that directory aside. The next observation creates a new database. This resets history, reservations and scoped readings. Existing profile files, shared transcripts and legacy caches are separate. Preserve the backup for offline recovery.

## Reporting a problem

Report the versions, platform and reproduction steps in a [new issue](https://github.com/Jerlshin/claude-hub/issues/new/choose). Redact paths, emails and session IDs. Never attach transcripts, credentials, router URLs, the local database or full process output.
