# ADR-005: Python Stack & Zero-Bloat Native Terminal UI Engine

**Status:** Accepted (2026-12-29)

## Context
We evaluated Python stdlib vs. Rust for the router and Textual/Rich vs. a dedicated native ANSI/Unicode engine for the TUI.

## Decision
1. **Keep Python 3.10+ for runtime and router:** Measured loopback proxy overhead is ~0.35 ms median (p95 <2 ms) across 6 concurrent clients, with ~12 ms `--version` cold start and ~37 MiB idle RSS. Compared to 400–3000 ms upstream inference latency, Rust would add multi-platform build complexity for <0.1% end-to-end gain.
2. **Single minimal runtime dependency (`cryptography>=43.0`):** Used strictly (and lazy-imported) for audited AES-256-GCM authenticated encryption in cross-machine sync so we never roll custom cryptography.
3. **Native cross-platform ANSI/Unicode TUI engine (`tui.py` + `ui.py`):** Built directly on `compat.py` non-blocking keyboard input (`select` on POSIX, `msvcrt.kbhit` on Windows) and double-buffered single-write alternate-screen rendering. Avoids Textual's 200+ ms startup latency and ~15 transitive packages while delivering 6 interactive views, live auto-refresh, Unicode + ASCII fallback charts, narrow-terminal responsiveness, `NO_COLOR` support, and fast deterministic PTY testing across macOS, Linux, and Windows.

## Consequences
- Fast startup, minimal install footprint, deterministic cross-platform terminal behavior, and audited encryption.
