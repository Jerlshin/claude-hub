"""End-to-end tests of the POSIX sh `claude-profile` launcher."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess


def _run_wrapper(wrapper: pathlib.Path, args: list[str], extra_env: dict[str, str] | None = None) -> dict:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run([str(wrapper), *args], env=env, capture_output=True, text=True, check=True)
    return json.loads(proc.stdout)


def test_launcher_isolates_default_vs_named_profile(isolated_env):
    bdir = isolated_env["bin_dir"]
    home = isolated_env["home"]

    d = _run_wrapper(bdir / "claude-default", ["--hello"])
    assert d["CLAUDE_CONFIG_DIR"] is None
    assert d["CLAUDE_ACCOUNT_PROFILE"] == "default"
    assert d["CLAUDE_CODE_TMPDIR"] == str(home / ".claude-shared/tmp")
    assert d["OAUTH_TOKEN_TAG"].startswith("sk-ant-oat01-test-default-")

    w = _run_wrapper(bdir / "claude-work", ["--hello"])
    assert w["CLAUDE_CONFIG_DIR"] == str(home / ".claude-work")
    assert w["CLAUDE_ACCOUNT_PROFILE"] == "work"
    assert w["CLAUDE_CODE_TMPDIR"] == str(home / ".claude-shared/tmp")
    assert w["OAUTH_TOKEN_TAG"].startswith("sk-ant-oat01-test-work-")


def test_launcher_clears_leaked_global_oauth_token(isolated_env):
    bdir = isolated_env["bin_dir"]
    # Even if a bogus global token is exported in the shell, profile must ignore it
    w = _run_wrapper(
        bdir / "claude-work",
        ["status"],
        extra_env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-BOGUS-GLOBAL-LEAK"},
    )
    assert w["OAUTH_TOKEN_TAG"].startswith("sk-ant-oat01-test-work-")


def test_launcher_keychain_flag_and_auth_commands_bypass_1yr_token(isolated_env):
    bdir = isolated_env["bin_dir"]

    k = _run_wrapper(bdir / "claude-work", ["--keychain", "auth", "status"])
    assert k["HAS_OAUTH_TOKEN"] is False
    assert k["args"] == ["auth", "status"]

    st = _run_wrapper(bdir / "claude-work", ["setup-token"])
    assert st["HAS_OAUTH_TOKEN"] is False

    lg = _run_wrapper(bdir / "claude-work", ["auth", "login"])
    assert lg["HAS_OAUTH_TOKEN"] is False

    lo = _run_wrapper(bdir / "claude-work", ["auth", "logout"])
    assert lo["HAS_OAUTH_TOKEN"] is False


def test_launcher_refuses_symlink_tmpdir(isolated_env, tmp_path: pathlib.Path):
    bdir = isolated_env["bin_dir"]
    real = tmp_path / "real"
    real.mkdir()
    sym = tmp_path / "sym"
    sym.symlink_to(real)

    env = os.environ.copy()
    env["CLAUDE_CODE_TMPDIR"] = str(sym)
    proc = subprocess.run([str(bdir / "claude-work"), "status"], env=env, capture_output=True, text=True)
    assert proc.returncode == 1
    assert "refusing symlink" in proc.stderr


def test_launcher_unknown_account_exits_cleanly(isolated_env):
    bdir = isolated_env["bin_dir"]
    proc = subprocess.run([str(bdir / "claude-profile"), "nonexistent"], capture_output=True, text=True)
    assert proc.returncode == 1
    assert "unknown account" in proc.stderr
