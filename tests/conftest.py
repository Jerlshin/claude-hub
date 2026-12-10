"""Shared pytest fixtures providing completely isolated fake HOME and fake Claude binary."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile

import pytest

from claude_hub.config import build_default_registry, save_registry
from claude_hub.sync import sync_all


@pytest.fixture()
def fake_claude_bin(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create an executable mock `claude` binary that dumps its env/args cleanly."""
    bin_path = tmp_path / "mock-bin" / "claude"
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text(
        """#!/usr/bin/env python3
import json, os, sys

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
    "OAUTH_TOKEN_TAG": tok if (tok and tok.startswith("sk-ant-oat01-test-")) else ("set" if tok else None),
}
print(json.dumps(payload))
""",
        encoding="utf-8",
    )
    os.chmod(bin_path, 0o755)
    return bin_path


@pytest.fixture()
def isolated_env(
    fake_claude_bin: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Build a realistic isolated multi-account HOME with 3 profiles (short path for macOS UDS <=104B)."""
    base = pathlib.Path(tempfile.mkdtemp(prefix="ch-", dir="/tmp"))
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
        hub_stub = bdir / "claude-hub"
        hub_stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m claude_hub "$@"\n', encoding="utf-8")
        os.chmod(hub_stub, 0o755)

        monkeypatch.setenv("CLAUDE_HUB_HOME", str(home))
        monkeypatch.setenv("CLAUDE_HUB_BIN_DIR", str(bdir))
        monkeypatch.setenv("CLAUDE_HUB_CLAUDE_BIN", str(fake_claude_bin))
        monkeypatch.setenv("CLAUDE_HUB_PROXY", "0")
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
            "reg": reg,
            "session_id": "11111111-2222-3333-4444-555555555555",
        }
    finally:
        shutil.rmtree(base, ignore_errors=True)
