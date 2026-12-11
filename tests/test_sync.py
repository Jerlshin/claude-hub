"""Tests for sync_all, non-destructive merging, symlinks, tmpdir safety, and shell loaders."""

from __future__ import annotations

import json
import os
import pathlib

import pytest

from claude_hub.compat import (
    IS_WINDOWS,
    is_link,
    link_points_to,
    make_dir_link,
    remove_link,
    win_long_path,
)
from claude_hub.paths import SHARED_SUBDIRS, is_strict_mode
from claude_hub.sync import install_shell_rc_hooks, sync_all


def test_sync_merges_tasks_and_links_all_profiles(isolated_env):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]

    # Every profile must now see all 3 tasks via symlink to ~/.claude-shared/tasks
    for pdir in (home / ".claude", home / ".claude-work", home / ".claude-backup"):
        for sub in SHARED_SUBDIRS:
            link = pdir / sub
            assert is_link(link), f"{link} should be a symlink/junction"
            assert link_points_to(link, home / ".claude-shared" / sub)
        tdir = pdir / "tasks" / sid
        assert len(list(tdir.glob("*.json"))) == 3


def test_sync_is_idempotent(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    rep = sync_all(reg, home=home)
    assert rep.links_created == 0
    assert rep.files_merged == 0
    assert rep.accounts_synced == 3


def test_sync_sets_tmpdir_in_settings_and_enforces_0700(isolated_env):
    home = isolated_env["home"]
    tmpdir = home / ".claude-shared/tmp"
    assert tmpdir.is_dir() and not tmpdir.is_symlink()
    strict, mode = is_strict_mode(tmpdir)
    assert strict
    if not IS_WINDOWS:  # NTFS has no POSIX mode bits; the profile ACL protects the directory
        assert mode == 0o700

    for pdir in (home / ".claude", home / ".claude-work", home / ".claude-backup"):
        data = json.loads((pdir / "settings.json").read_text(encoding="utf-8"))
        assert data["env"]["CLAUDE_CODE_TMPDIR"] == str(tmpdir)
        assert data["env"]["ENABLE_TOOL_SEARCH"] == "true"


def test_sync_refuses_symlink_tmpdir(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = dict(isolated_env["reg"])
    evil_target = tmp_path / "other"
    evil_target.mkdir()
    bad_link = tmp_path / "sym-tmp"
    make_dir_link(bad_link, evil_target)
    reg["tmpdir"] = str(bad_link)
    with pytest.raises(ValueError, match="symlink"):
        sync_all(reg, home=home)


def test_shell_loaders_contain_zero_secrets_and_rc_hook_idempotent(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    for sh in ("claude.fish", "claude.zsh", "claude.bash"):
        txt = (home / ".claude-shared/shell" / sh).read_text(encoding="utf-8")
        assert "sk-ant-" not in txt
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in txt
        assert "claude-work" in txt

    updated1 = install_shell_rc_hooks(reg, home=home, shells=["fish", "zsh", "bash"])
    assert len(updated1) == 3
    # Running again must not duplicate blocks
    updated2 = install_shell_rc_hooks(reg, home=home, shells=["fish", "zsh", "bash"])
    assert updated2 == []
    assert (home / ".zshrc").read_text(encoding="utf-8").count("claude.zsh") == 2


def test_merge_preserves_newer_file_on_conflict(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    # Replace backup's plans symlink with a real dir containing a newer plan file
    plans_link = home / ".claude-backup/plans"
    remove_link(plans_link)
    plans_link.mkdir()
    (home / ".claude-shared/plans/plan.md").write_text("old", encoding="utf-8")
    os.utime(home / ".claude-shared/plans/plan.md", (1000, 1000))
    (plans_link / "plan.md").write_text("new", encoding="utf-8")
    os.utime(plans_link / "plan.md", (2000, 2000))

    rep = sync_all(reg, home=home)
    assert rep.files_merged == 1
    assert is_link(plans_link)
    assert (home / ".claude-shared/plans/plan.md").read_text(encoding="utf-8") == "new"


def test_sync_merges_deep_paths_over_windows_max_path(isolated_env):
    """Merging and replacing profile dirs containing >260-char paths must succeed on Windows."""
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    plugins_link = home / ".claude-backup/plugins"
    remove_link(plugins_link)
    plugins_link.mkdir()

    # Build a deeply nested file exceeding the legacy 260-character Windows MAX_PATH limit.
    deep_rel = pathlib.Path(
        "cache",
        "a" * 60,
        "b" * 60,
        "c" * 60,
        "d" * 60,
        "deep-plugin-schema.json",
    )
    deep_src = pathlib.Path(win_long_path(plugins_link)) / deep_rel
    deep_src.parent.mkdir(parents=True, exist_ok=True)
    deep_src.write_text('{"ok": true}\n', encoding="utf-8")

    rep = sync_all(reg, home=home)
    assert not any("plugins" in w for w in rep.warnings), rep.warnings
    assert is_link(plugins_link)
    deep_dst = pathlib.Path(win_long_path(home / ".claude-shared/plugins")) / deep_rel
    assert deep_dst.is_file()
    assert deep_dst.read_text(encoding="utf-8") == '{"ok": true}\n'
