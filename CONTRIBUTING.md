# Contributing to claude-hub

Contributions, bug reports, and feature proposals are welcome.

## Local Setup

```bash
git clone https://github.com/Jerlshin/claude-hub.git
cd claude-hub
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
```

## Code Quality & Testing

- Keep runtime dependencies at **zero** (Python 3.10+ standard library only).
- Tests must be strictly isolated via `CLAUDE_HUB_HOME` / `tmp_path` and must never modify the developer's real `~/.claude*` profiles.
- Never commit personal paths, personal email addresses, or tokens.

Run checks before opening a PR:

```bash
ruff check src tests
pytest
```
