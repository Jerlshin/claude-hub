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
