"""Allow running `python -m claude_hub`."""

from __future__ import annotations

from claude_hub.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
