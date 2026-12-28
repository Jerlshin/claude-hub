# claude-hub

Choose a Claude Code profile for a long run, see what happened overnight, and resume from a local transcript. Python 3.10+, standard library only, on macOS, Linux and Windows.

**Upgrading from 0.4?** [Read the migration notes first](docs/migration.md). Native Claude Code owns authentication, renewal and inference. The pool chooses at launch. It cannot move a running subscription session or promise automatic overnight continuation. Permission bypass is opt-in.

## Set up

Install [Claude Code](https://code.claude.com/docs/en/overview) and the [release wheel](https://github.com/Jerlshin/claude-hub/releases/latest). For example, in a terminal with uv installed, run

```sh
uv tool install https://github.com/Jerlshin/claude-hub/releases/download/v0.5.0/claude_hub-0.5.0-py3-none-any.whl
claude-hub init
claude-hub doctor
```

Back up profiles first. Init discovers profiles and merges shared files on this computer, including transcripts, memory, plans and skills. Only combine accounts you trust with each other's data. Optional shell shortcuts use `init --install-shell` (add `--shell powershell` on Windows). Open a new terminal afterwards. For another profile use `claude-hub add work`, then `claude-hub launch work --login auth login`. Existing one-year tokens also work.

## Before leaving a task

```sh
claude-hub observe --install
claude-hub statusline --install
claude-hub overview --model opus
claude-hub pool -a work,default --dry-run --json -- --model opus
claude-hub pool -a work,default --wait 28800 -- --model opus
```

The first two commands opt in to local hook and quota observations for new sessions. Review the hook settings in Claude Code. Existing custom status lines are preserved unless you explicitly use `--force`. The eight-hour wait applies **before** launching. For unattended use, configure appropriate native permissions and verify your intended workflow in a supervised session first.

## In the morning

```sh
claude-hub
claude-hub tui
claude-hub history --period weekly --group project
claude-hub overview --model fable --json
```

Use Tab or 1–4 for sessions, accounts, history and decisions. Move with j/k, inspect with Enter, filter with /, refresh with r, exit with q. Piped output is plain text. A profile identifies the local launch or hook source. The billing identity and server-side progress can remain unknown. Check the transcript and external effects before repeating any work.

See [recovery workflows](docs/workflows.md), [scheduling and flags](docs/configuration.md), [storage and attribution](docs/architecture.md), [troubleshooting](docs/troubleshooting.md), [release evidence](docs/release-0.5.md), [security](SECURITY.md) and [changes](CHANGELOG.md).
