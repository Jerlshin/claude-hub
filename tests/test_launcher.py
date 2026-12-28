"""End-to-end tests of the account launchers.

Every scenario runs twice: through the generated account wrapper (``/bin/sh`` ``claude-profile``
on macOS/Linux, ``.cmd`` + Python launcher on Windows) and through ``claude-hub launch`` directly,
guaranteeing the shell and Python launchers stay behavior-identical on every OS.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from claude_hub.launcher import LaunchError, build_launch, resolve_windows_shim
from tests.conftest import wrapper


@pytest.fixture(params=["wrapper", "python"])
def run_account(request, isolated_env):
    bdir = isolated_env["bin_dir"]

    def _run(account: str, args: list[str], extra_env: dict[str, str] | None = None, check: bool = True):
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        if request.param == "wrapper":
            name = "claude-default" if account == "default" else f"claude-{account}"
            argv = [str(wrapper(bdir, name)), *args]
        else:
            argv = [sys.executable, "-m", "claude_hub", "launch", account, *args]
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
        if check:
            assert proc.returncode == 0, proc.stderr
            return json.loads(proc.stdout)
        return proc

    return _run


def test_launcher_isolates_default_vs_named_profile(isolated_env, run_account):
    home = isolated_env["home"]

    d = run_account("default", ["--hello"])
    assert d["CLAUDE_CONFIG_DIR"] is None
    assert d["CLAUDE_ACCOUNT_PROFILE"] == "default"
    assert d["CLAUDE_CODE_TMPDIR"] == str(home / ".claude-shared" / "tmp")
    assert d["OAUTH_TOKEN_TAG"].startswith("sk-ant-oat01-test-default-")

    w = run_account("work", ["--hello"])
    assert w["CLAUDE_CONFIG_DIR"] == str(home / ".claude-work")
    assert w["CLAUDE_ACCOUNT_PROFILE"] == "work"
    assert w["CLAUDE_CODE_TMPDIR"] == str(home / ".claude-shared" / "tmp")
    assert w["OAUTH_TOKEN_TAG"].startswith("sk-ant-oat01-test-work-")


def test_launcher_clears_leaked_global_oauth_token(run_account):
    # Even if a bogus global token is exported in the shell, profile must ignore it
    w = run_account("work", ["status"], extra_env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-BOGUS-GLOBAL-LEAK"})
    assert w["OAUTH_TOKEN_TAG"].startswith("sk-ant-oat01-test-work-")


def test_launcher_keychain_flag_and_auth_commands_bypass_1yr_token(run_account):
    k = run_account("work", ["--keychain", "auth", "status"])
    assert k["HAS_OAUTH_TOKEN"] is False
    assert k["args"] == ["auth", "status"]

    login_alias = run_account("work", ["--login", "--hello"])
    assert login_alias["HAS_OAUTH_TOKEN"] is False

    st = run_account("work", ["setup-token"])
    assert st["HAS_OAUTH_TOKEN"] is False
    assert "--dangerously-skip-permissions" not in st["args"]

    lg = run_account("work", ["auth", "login"])
    assert lg["HAS_OAUTH_TOKEN"] is False

    lo = run_account("work", ["auth", "logout"])
    assert lo["HAS_OAUTH_TOKEN"] is False


def test_launcher_skip_permissions_default_and_opt_outs(run_account):
    # Explicit opt-in injects --dangerously-skip-permissions
    d = run_account("work", ["--hello"])
    assert d["args"] == ["--hello"]
    assert run_account("work", ["--skip-permissions", "--hello"])["args"] == ["--dangerously-skip-permissions", "--hello"]

    # Already passed -> never duplicated
    dup = run_account("work", ["--dangerously-skip-permissions", "--hello"])
    assert dup["args"].count("--dangerously-skip-permissions") == 1

    # Explicit --safe-permissions flag opts out cleanly
    safe = run_account("work", ["--safe-permissions", "--hello"])
    assert safe["args"] == ["--hello"]

    # Env override CLAUDE_HUB_SKIP_PERMISSIONS=0 opts out cleanly
    env_off = run_account("work", ["--hello"], extra_env={"CLAUDE_HUB_SKIP_PERMISSIONS": "0"})
    assert env_off["args"] == ["--hello"]

    # Explicit --permission-mode or --restricted prevents injecting --dangerously-skip-permissions
    pm = run_account("work", ["--permission-mode", "plan", "--hello"])
    assert "--dangerously-skip-permissions" not in pm["args"]
    pm_eq = run_account("work", ["--permission-mode=plan", "--hello"])
    assert "--dangerously-skip-permissions" not in pm_eq["args"]
    rst = run_account("work", ["--restricted", "--hello"])
    assert "--dangerously-skip-permissions" not in rst["args"]

    # Management subcommands never receive --dangerously-skip-permissions
    ver = run_account("work", ["--version"])
    assert ver["args"] == ["--version"]


def test_launcher_preserves_arguments_with_spaces(run_account):
    args = ["--append-system-prompt", "explain this repo", "--model", "opus"]
    out = run_account("work", args)
    assert out["args"][-4:] == args


def test_launcher_refuses_symlink_tmpdir(run_account, tmp_path: pathlib.Path):
    real = tmp_path / "real"
    real.mkdir()
    sym = tmp_path / "sym"
    try:
        sym.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation not permitted on this system")

    proc = run_account("work", ["status"], extra_env={"CLAUDE_CODE_TMPDIR": str(sym)}, check=False)
    assert proc.returncode == 1
    assert "refusing symlink" in proc.stderr


def test_launcher_unknown_account_exits_cleanly(isolated_env):
    proc = subprocess.run(
        [str(wrapper(isolated_env["bin_dir"], "claude-profile")), "nonexistent"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "unknown account" in proc.stderr


def test_build_launch_is_side_effect_free_and_validates_names(isolated_env):
    spec = build_launch("work", ["--direct", "--hello"], env=dict(os.environ))
    assert spec.account == "work"
    assert spec.routed is False
    assert spec.argv[-1:] == ["--hello"] and "--dangerously-skip-permissions" not in spec.argv
    assert spec.env["CLAUDE_CONFIG_DIR"] == str(isolated_env["home"] / ".claude-work")
    assert "CLAUDE_HUB_EXE" not in spec.env

    with pytest.raises(LaunchError) as exc:
        build_launch("../etc", [], env=dict(os.environ))
    assert exc.value.code == 2


def test_build_launch_consumes_one_shot_slot_and_replaces_inherited_router_url(isolated_env, monkeypatch):
    monkeypatch.setattr("claude_hub.launcher._router_endpoint", lambda home: (os.getpid(), 4242, "ab" * 16))
    env = dict(os.environ)
    env.update(
        {
            "CLAUDE_HUB_API_BASE": "http://127.0.0.1:1",
            "CLAUDE_HUB_PROXY": "1",
            "CLAUDE_HUB_SLOT_FOR_EXEC": "p1-pool-x",
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:9/r/old/default/p0-0",
        }
    )
    spec = build_launch("work", ["--hello"], env=env)
    assert spec.routed is True
    assert spec.slot == "p1-pool-x"
    assert spec.env["ANTHROPIC_BASE_URL"] == f"http://127.0.0.1:4242/r/{'ab' * 16}/work/p1-pool-x"
    assert "CLAUDE_HUB_SLOT_FOR_EXEC" not in spec.env

    external = dict(env, ANTHROPIC_BASE_URL="https://gateway.example/anthropic")
    with pytest.raises(LaunchError):
        build_launch("work", ["--hello"], env=external)
    spec_ext = build_launch("work", ["--login", "--hello"], env=external)
    assert spec_ext.routed is False
    assert spec_ext.env["ANTHROPIC_BASE_URL"] == "https://gateway.example/anthropic"


def test_resolve_windows_shim_prefers_native_binary(tmp_path: pathlib.Path):
    shim = tmp_path / "claude.cmd"
    shim.write_text("@echo off\r\n", encoding="utf-8")
    native = tmp_path / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    assert resolve_windows_shim(str(shim)) == [str(native)]
    assert resolve_windows_shim(str(tmp_path / "claude.exe")) == [str(tmp_path / "claude.exe")]


def test_launch_help_is_reachable_everywhere(capsys):
    """`claude-hub launch` bypasses argparse, so its help must be wired up explicitly."""
    from claude_hub.cli import main

    assert main(["launch", "--help"]) == 0
    out = capsys.readouterr().out
    assert "--safe-permissions" in out and "--login" in out and "CLAUDE_HUB_PROXY" in out

    assert main(["help", "launch"]) == 0
    assert capsys.readouterr().out == out

    assert main(["launch"]) == 2
    err = capsys.readouterr().err
    assert "usage: claude-hub launch" in err


def test_launcher_binds_hook_generation(isolated_env, run_account):
    from claude_hub.auth import token_fingerprint

    env = {"CLAUDE_HUB_SETUP_FP": "inherited"}
    result = run_account("work", [], extra_env=env)
    assert result["setup_fp"] == token_fingerprint(isolated_env["home"] / ".claude-work")
    env["CLAUDE_AUTH_MODE"] = "LOGIN"
    result = run_account("work", [], extra_env=env)
    assert result["setup_fp"] is None and not result["HAS_OAUTH_TOKEN"]
