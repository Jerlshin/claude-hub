"""Shared pytest fixtures providing completely isolated fake HOME and fake Claude binary.

The fixtures are cross-platform: on Windows, executables are ``.cmd`` shims around Python
scripts, and the account wrappers are the generated ``.cmd`` files.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile

import pytest

from claude_hub.compat import IS_WINDOWS, safe_rmtree
from claude_hub.config import build_default_registry, save_registry
from claude_hub.paths import account_wrapper_path
from claude_hub.sync import sync_all

POSIX_ONLY = pytest.mark.skipif(IS_WINDOWS, reason="POSIX-only behavior")

# Interpreter for spawning stand-in worker processes. On Windows a venv's python.exe is a redirector
# that runs the base interpreter as a *child* process; that child would be seen as a live in-flight
# command of the fake worker, so tests that inspect a process's children must use the base interpreter.
BASE_PYTHON = getattr(sys, "_base_executable", None) or sys.executable


def _shebang() -> str:
    exe = sys.executable
    return f"#!{exe}\n" if " " not in exe else "#!/usr/bin/env python3\n"


def install_python_executable(path: pathlib.Path, source: str) -> tuple[pathlib.Path, pathlib.Path]:
    """Create an executable running Python ``source``.

    Returns ``(executable, script)``: on POSIX both are the same shebang file; on Windows the
    executable is ``<name>.cmd`` invoking the current interpreter on ``<name>.py``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        script = path.with_name(path.name + ".py")
        script.write_text(source, encoding="utf-8")
        shim = path.with_name(path.name + ".cmd")
        shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8", newline="")
        return shim, script
    path.write_text(_shebang() + source, encoding="utf-8")
    os.chmod(path, 0o755)
    return path, path


def wrapper(bdir: pathlib.Path, name: str) -> pathlib.Path:
    """Path of a generated account/convenience wrapper (``.cmd`` on Windows)."""
    return account_wrapper_path(bdir, name)


MOCK_CLAUDE_SOURCE = """import json, os, sys

args = sys.argv[1:]
# Simulate probe mode (-p ok)
if "-p" in args:
    tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    if "revoked" in tok:
        print("Failed to authenticate: OAuth token revoked. Please log in again.")
        sys.exit(1)
    if "limited" in tok:
        print("You've hit your 5-hour limit · resets 9:40pm (UTC)")
        sys.exit(1)
    print("ok")
    sys.exit(0)

# Default: emit redacted environment + args JSON for assertions
tok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
payload = {
    "args": args,
    "cwd": os.getcwd(),
    "HOME": os.environ.get("HOME"),
    "CLAUDE_CONFIG_DIR": os.environ.get("CLAUDE_CONFIG_DIR"),
    "CLAUDE_CODE_TMPDIR": os.environ.get("CLAUDE_CODE_TMPDIR"),
    "CLAUDE_ACCOUNT_PROFILE": os.environ.get("CLAUDE_ACCOUNT_PROFILE"),
    "CLAUDE_CODE_TASK_LIST_ID": os.environ.get("CLAUDE_CODE_TASK_LIST_ID"),
    "ANTHROPIC_BASE_URL": os.environ.get("ANTHROPIC_BASE_URL"),
    "CLAUDE_HUB_SLOT": os.environ.get("CLAUDE_HUB_SLOT"),
    "HAS_OAUTH_TOKEN": bool(tok),
    "setup_fp": os.environ.get("CLAUDE_HUB_SETUP_FP"),
    "OAUTH_TOKEN_TAG": tok if (tok and tok.startswith("sk-ant-oat01-test-")) else ("set" if tok else None),
}
print(json.dumps(payload))
"""


@pytest.fixture()
def fake_claude_bin(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create an executable mock `claude` binary that dumps its env/args cleanly."""
    exe, _ = install_python_executable(tmp_path / "mock-bin" / "claude", MOCK_CLAUDE_SOURCE)
    return exe


@pytest.fixture()
def isolated_env(
    fake_claude_bin: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Build a realistic isolated multi-account HOME with 3 profiles (short path for macOS UDS <=104B)."""
    base = pathlib.Path(tempfile.mkdtemp(prefix="ch-", dir=None if IS_WINDOWS else "/tmp")).resolve()
    home = base / "h"
    home.mkdir(mode=0o700)
    bdir = home / ".local/bin"
    bdir.mkdir(parents=True)

    try:
        # Create 3 profiles with realistic files
        profiles = {
            "default": (home / ".claude", "alice@example.com", "sk-ant-oat01-test-default-" + "A" * 80),
            "work": (home / ".claude-work", "alice@work.example.com", "sk-ant-oat01-test-work-" + "B" * 83),
            "backup": (home / ".claude-backup", "alice@backup.example.com", "sk-ant-oat01-test-limited-" + "C" * 80),
        }

        for name, (pdir, email, tok) in profiles.items():
            pdir.mkdir(mode=0o700, parents=True)
            (pdir / "settings.json").write_text(
                json.dumps({"model": "opus", "env": {"ENABLE_TOOL_SEARCH": "true"}}, indent=2) + "\n",
                encoding="utf-8",
            )
            cfg_file = (home / ".claude.json") if name == "default" else (pdir / ".claude.json")
            cfg_file.write_text(
                json.dumps(
                    {
                        "oauthAccount": {"emailAddress": email},
                        "mcpServers": {"github": {"type": "http"}, "arxiv": {"type": "stdio"}},
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            os.chmod(cfg_file, 0o600)
            (pdir / "oauth_token").write_text(tok + "\n", encoding="utf-8")
            os.chmod(pdir / "oauth_token", 0o600)
            (pdir / "oauth_token.meta").write_text(
                f"account={name}\nalias={'claude' if name == 'default' else 'claude-' + name}\n"
                f"email={email}\ncreated_at=2026-12-01T00:00:00Z\napprox_expires=2027-12-01\n",
                encoding="utf-8",
            )
            os.chmod(pdir / "oauth_token.meta", 0o600)

        # Seed an ignored tool dir (.claude-repowise) to ensure discovery skips it
        (home / ".claude-repowise").mkdir(mode=0o700)
        (home / ".claude-repowise/.claude.json").write_text("{}", encoding="utf-8")

        # Seed pre-existing tasks in work profile to verify non-destructive merge
        tdir = home / ".claude-work/tasks/11111111-2222-3333-4444-555555555555"
        tdir.mkdir(parents=True)
        (tdir / "1.json").write_text(json.dumps({"id": "1", "subject": "Task one", "status": "completed"}))
        (tdir / "2.json").write_text(json.dumps({"id": "2", "subject": "Task two", "status": "in_progress"}))
        (tdir / "3.json").write_text(json.dumps({"id": "3", "subject": "Task three", "status": "pending"}))

        # Create claude-hub executable in bdir using the active Python interpreter
        if IS_WINDOWS:
            hub_stub = bdir / "claude-hub.cmd"
            hub_stub.write_text(f'@"{sys.executable}" -m claude_hub %*\r\n', encoding="utf-8", newline="")
        else:
            hub_stub = bdir / "claude-hub"
            hub_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m claude_hub "$@"\n', encoding="utf-8")
            os.chmod(hub_stub, 0o755)

        monkeypatch.setenv("PATH", str(bdir) + os.pathsep + os.environ.get("PATH", ""))
        monkeypatch.delenv("CLAUDE_HUB_EXE", raising=False)
        monkeypatch.delenv("CLAUDE_AUTH_MODE", raising=False)
        monkeypatch.delenv("CLAUDE_HUB_AUTH_SOURCE", raising=False)
        monkeypatch.delenv("CLAUDE_HUB_SETUP_FP", raising=False)
        monkeypatch.delenv("CLAUDE_HUB_SKIP_PERMISSIONS", raising=False)
        monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
        monkeypatch.setenv("CLAUDE_HUB_BIN_DIR", str(bdir))
        monkeypatch.setenv("CLAUDE_HUB_CLAUDE_BIN", str(fake_claude_bin))
        monkeypatch.setenv("CLAUDE_HUB_API_BASE", "http://127.0.0.1:1")
        monkeypatch.setenv("CLAUDE_HUB_NO_KEYCHAIN", "1")
        monkeypatch.setenv("CLAUDE_HUB_NO_NOTIFY", "1")
        monkeypatch.setenv("CLAUDE_HUB_PROXY", "0")
        # Probes go through the mock `claude -p` (never the real usage API); production needs --cli-probe for this
        monkeypatch.setenv("CLAUDE_HUB_PROBE_MODE", "cli")
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_TMPDIR", raising=False)
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)

        reg = build_default_registry(home=home)
        reg["claude_bin"] = str(fake_claude_bin)
        save_registry(reg, home=home)
        sync_all(reg, home=home)

        yield {
            "home": home,
            "bin_dir": bdir,
            "claude_bin": fake_claude_bin,
            "claude_script": fake_claude_bin.with_suffix(".py") if IS_WINDOWS else fake_claude_bin,
            "reg": reg,
            "session_id": "11111111-2222-3333-4444-555555555555",
        }
    finally:
        try:
            safe_rmtree(base)
        except OSError:
            shutil.rmtree(base, ignore_errors=True)
