"""Tests for doctor security/integrity checks and --fix remediation."""

from __future__ import annotations

import os

from claude_hub.compat import IS_WINDOWS, remove_link
from claude_hub.doctor import run_doctor
from claude_hub.paths import uds_max_bytes
from tests.conftest import POSIX_ONLY


def test_doctor_passes_clean_setup_with_concurrent_probe(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    rep = run_doctor(reg, home=home, probe=True)
    problems = [c for c in rep.checks if c.level in ("WARN", "FAIL")]
    assert rep.failures == 0, problems
    assert rep.warnings == 0, problems
    assert rep.probes["default"].status == "OK"
    assert rep.probes["work"].status == "OK"
    assert rep.probes["backup"].status == "LIMITED"


def test_doctor_detects_leaked_token_and_global_export_in_rc(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    (home / ".zshrc").write_text('export CLAUDE_CODE_OAUTH_TOKEN="foo"\n', encoding="utf-8")

    rep = run_doctor(reg, home=home)
    assert rep.failures >= 1
    assert any(c.category == "secrets" and c.level == "FAIL" for c in rep.checks)

    (home / ".zshrc").write_text('alias x="sk-ant-oat01-SECRETSECRETSECRET"\n', encoding="utf-8")
    rep2 = run_doctor(reg, home=home)
    assert any("Hardcoded Anthropic token" in c.message for c in rep2.checks)


def test_doctor_detects_broken_symlink_and_loose_perms_and_fixes_them(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]

    # Break a shared symlink and loosen oauth_token permissions
    remove_link(home / ".claude-work/tasks")
    os.chmod(home / ".claude-work/oauth_token", 0o644)

    rep = run_doctor(reg, home=home)
    assert any(c.category == "symlinks" and c.level == "FAIL" for c in rep.checks)
    if not IS_WINDOWS:  # NTFS has no POSIX mode bits; ACLs protect the profile instead
        assert rep.failures >= 2
        assert any(c.category == "perms" and c.level == "FAIL" for c in rep.checks)

    # --fix must repair both automatically
    fixed = run_doctor(reg, home=home, fix=True)
    assert fixed.failures == 0


@POSIX_ONLY
def test_doctor_flags_overlong_uds_tmpdir(isolated_env, tmp_path):
    long_dir = tmp_path / ("very_long_directory_segment_" * 3) / "tmp"
    long_dir.mkdir(mode=0o700, parents=True)
    os.chmod(long_dir, 0o700)
    reg = dict(isolated_env["reg"])
    reg["tmpdir"] = str(long_dir)

    rep = run_doctor(reg, home=isolated_env["home"])
    cap = str(uds_max_bytes())
    assert any(c.category == "tmpdir" and c.level == "FAIL" and cap in c.message for c in rep.checks)


# ---------------------------------------------------------------------------
# v0.4.0 review fixes
# ---------------------------------------------------------------------------


@POSIX_ONLY
def test_doctor_fails_loose_shared_root_and_history_and_fix_tightens(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    shared = home / ".claude-shared"
    os.chmod(shared, 0o755)
    os.chmod(shared / "history.jsonl", 0o644)
    os.chmod(shared / "file-history", 0o755)
    os.chmod(shared / "accounts.json", 0o644)

    rep = run_doctor(reg, home=home)
    perms = [c for c in rep.checks if c.category == "perms"]
    assert sum(1 for c in perms if c.level == "FAIL") == 2
    assert any(c.level == "WARN" and "file-history" in c.message and "accounts.json" in c.message for c in perms)

    fixed = run_doctor(reg, home=home, fix=True)
    assert fixed.failures == 0
    assert not any(c.category == "perms" and c.level != "PASS" for c in fixed.checks)


def test_doctor_flags_dangling_links_and_fix_recreates_target(isolated_env):
    import shutil

    home = isolated_env["home"]
    reg = isolated_env["reg"]
    shutil.rmtree(home / ".claude-shared/todos")
    rep = run_doctor(reg, home=home)
    assert any(c.category == "symlinks" and c.level == "FAIL" and "todos" in c.message for c in rep.checks)
    fixed = run_doctor(reg, home=home, fix=True)
    assert not any(c.category == "symlinks" and c.level == "FAIL" for c in fixed.checks)


def test_doctor_warns_on_stale_launcher_and_wrappers(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    bdir = isolated_env["bin_dir"]
    launcher = bdir / ("claude-profile.cmd" if IS_WINDOWS else "claude-profile")
    launcher.write_text(launcher.read_text(encoding="utf-8").replace("claude-hub-version", "old-version"), encoding="utf-8")
    if not IS_WINDOWS:
        with open(launcher, "a", encoding="utf-8") as fh:
            fh.write("# older launcher\n")
    wp = bdir / ("claude-work.cmd" if IS_WINDOWS else "claude-work")
    wp.write_text(wp.read_text(encoding="utf-8").replace("claude-hub-version: ", "claude-hub-version: 0.0."), encoding="utf-8")

    rep = run_doctor(reg, home=home)
    assert any(c.category == "launcher" and c.level == "WARN" and "Stale launcher" in c.message for c in rep.checks)
    assert any(c.category == "wrappers" and c.level == "WARN" and wp.name in c.message for c in rep.checks)
    fixed = run_doctor(reg, home=home, fix=True)
    assert not any(c.level == "WARN" and c.category in ("launcher", "wrappers") for c in fixed.checks)


def test_doctor_router_stale_and_unresponsive(isolated_env, monkeypatch):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    monkeypatch.setattr(
        "claude_hub.doctor.get_router_status",
        lambda h: {"running": True, "pid": 123, "port": 1, "version": "0.2.0", "stale": True, "unresponsive_pid": None},
    )
    rep = run_doctor(reg, home=home)
    assert any(c.category == "router" and c.level == "WARN" and "claude-router restart" in c.message for c in rep.checks)

    monkeypatch.setattr(
        "claude_hub.doctor.get_router_status",
        lambda h: {"running": False, "unresponsive_pid": 4242, "stale": False},
    )
    rep2 = run_doctor(reg, home=home)
    assert any(c.category == "router" and c.level == "FAIL" and "4242" in c.message for c in rep2.checks)


def test_doctor_detects_fish_universal_token_export(isolated_env):
    home = isolated_env["home"]
    fv = home / ".config/fish/fish_variables"
    fv.parent.mkdir(parents=True, exist_ok=True)
    fv.write_text("SETUVAR --export CLAUDE_CODE_OAUTH_TOKEN:placeholder\n", encoding="utf-8")
    rep = run_doctor(isolated_env["reg"], home=home)
    assert any(c.category == "secrets" and c.level == "FAIL" and "fish_variables" in c.message for c in rep.checks)

    fv.write_text("", encoding="utf-8")
    (home / ".config/fish/config.fish").write_text("set -Ux CLAUDE_CODE_OAUTH_TOKEN placeholder\n", encoding="utf-8")
    rep2 = run_doctor(isolated_env["reg"], home=home)
    assert any(c.category == "secrets" and c.level == "FAIL" and "config.fish" in c.message for c in rep2.checks)


def test_doctor_fix_never_merges_real_profile_dirs(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    plans = home / ".claude-work/plans"
    remove_link(plans)
    plans.mkdir()
    (plans / "mine.md").write_text("local plan\n", encoding="utf-8")

    rep = run_doctor(reg, home=home, fix=True)
    assert (plans / "mine.md").read_text(encoding="utf-8") == "local plan\n"
    assert not (home / ".claude-shared/plans/mine.md").exists()
    assert any(c.category == "fix" and "claude-hub sync" in c.message for c in rep.checks)


def test_doctor_reports_shell_hook(isolated_env):
    home = isolated_env["home"]
    rep = run_doctor(isolated_env["reg"], home=home)
    if IS_WINDOWS:
        return
    assert any(c.category == "shell" and c.level == "INFO" for c in rep.checks)
    from claude_hub.sync import install_shell_rc_hooks

    install_shell_rc_hooks(isolated_env["reg"], home=home, shells=["zsh"])
    rep2 = run_doctor(isolated_env["reg"], home=home)
    assert any(c.category == "shell" and c.level == "PASS" and ".zshrc" in c.message for c in rep2.checks)
