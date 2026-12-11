# Contributing to claude-hub

Contributions, bug reports, and feature proposals are welcome. Thank you for helping!

## Local setup

```bash
git clone https://github.com/Jerlshin/claude-hub.git
cd claude-hub
uv venv
uv pip install -e ".[dev]"
```

Activate the environment with `source .venv/bin/activate` (macOS/Linux) or `.venv\Scripts\Activate.ps1` (Windows), or prefix commands with `uv run`.

## Ground rules

- **Zero runtime dependencies.** Only the Python 3.10+ standard library may be used at runtime.
- **Cross-platform first.** Code must work on macOS, Linux and Windows. Put OS-specific behavior in `src/claude_hub/compat.py` (or `paths.py` for path layout) rather than sprinkling `os.name` checks around; never call `os.kill(pid, 0)`, `fcntl`, `pwd` or `ps` directly.
- **Launcher parity.** `assets/claude-profile.sh` (POSIX) and `launcher.py` (Windows/portable) must behave identically. `tests/test_launcher.py` runs every scenario through both; add new launcher behavior to both and to that test.
- **Isolated tests.** Tests must use the `isolated_env` fixture or `tmp_path`, never touch the developer's real `~/.claude*` profiles, and never make network calls or spend tokens.
- **Hygiene.** Never commit tokens, personal paths, or personal email addresses (CI greps for them).

## Checks

Run these before opening a pull request (CI runs them on all three operating systems):

```bash
uv run ruff check src tests
uv run pytest
sh -n src/claude_hub/assets/claude-profile.sh
```

## Pull requests

- Keep changes focused, and describe *why* as well as *what*.
- Update `README.md`, `docs/` and `CHANGELOG.md` when user-visible behavior changes.
- Mention which operating systems you tested on.
