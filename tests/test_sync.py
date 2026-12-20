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


def test_merge_conflict_keeps_both_versions_and_backs_up_original(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    # Replace backup's plans symlink with a real dir holding a different (newer) plan.md
    plans_link = home / ".claude-backup/plans"
    remove_link(plans_link)
    plans_link.mkdir()
    shared_plan = home / ".claude-shared/plans/plan.md"
    shared_plan.write_text("old", encoding="utf-8")
    os.utime(shared_plan, (1000, 1000))
    (plans_link / "plan.md").write_text("new", encoding="utf-8")
    os.utime(plans_link / "plan.md", (2000, 2000))

    rep = sync_all(reg, home=home)
    assert rep.files_merged == 1
    assert is_link(plans_link)
    # The shared copy is never overwritten; the profile's differing version is kept beside it
    assert shared_plan.read_text(encoding="utf-8") == "old"
    conflict = home / ".claude-shared/plans/plan.md.conflict-backup"
    assert conflict.read_text(encoding="utf-8") == "new"
    assert any("plan.md.conflict-backup" in c for c in rep.conflicts)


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


# ---------------------------------------------------------------------------
# Data-loss guards, permissions, generated assets (v0.4.0 review fixes)
# ---------------------------------------------------------------------------


def _real_dir(link: pathlib.Path) -> pathlib.Path:
    """Turn a profile's shared link back into a real directory (as before a first sync)."""
    remove_link(link)
    link.mkdir()
    return link


def test_self_merge_when_profile_is_the_shared_store_never_deletes(isolated_env):
    home = isolated_env["home"]
    reg = json.loads(json.dumps(isolated_env["reg"]))
    shared = home / ".claude-shared"
    keep = shared / "projects/-p/keep.jsonl"
    keep.parent.mkdir(parents=True)
    keep.write_text("precious\n", encoding="utf-8")
    (shared / "history.jsonl").write_text("p1\n", encoding="utf-8")
    reg["accounts"].append(
        {"name": "mirror", "command": "claude-mirror", "wrapper": "claude-mirror", "config_dir": str(shared)}
    )
    rep = sync_all(reg, home=home)
    assert "mirror" in rep.skipped_accounts
    assert keep.read_text(encoding="utf-8") == "precious\n"
    assert (shared / "projects").is_dir() and not is_link(shared / "projects")
    assert (shared / "history.jsonl").read_text(encoding="utf-8") == "p1\n"


def test_merge_helper_refuses_same_or_nested_directories(tmp_path: pathlib.Path):
    from claude_hub.sync import _safe_merge_and_link_dir

    shared = tmp_path / "shared"
    (shared / "projects").mkdir(parents=True)
    (shared / "projects/a.jsonl").write_text("x", encoding="utf-8")
    with pytest.raises(RuntimeError, match="same or nested"):
        _safe_merge_and_link_dir(shared / "projects", shared / "projects")
    if not IS_WINDOWS:
        alias = tmp_path / "alias"
        os.symlink(shared, alias)
        with pytest.raises(RuntimeError, match="same or nested"):
            _safe_merge_and_link_dir(alias / "projects", shared / "projects")
    assert (shared / "projects/a.jsonl").read_text(encoding="utf-8") == "x"


def test_merge_moves_original_to_backups_and_keeps_unique_files(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    cmds = _real_dir(home / ".claude-work/commands")
    (cmds / "deploy.md").write_text("WORK deploy\n", encoding="utf-8")
    (cmds / "only-work.md").write_text("unique\n", encoding="utf-8")
    (cmds / "same.md").write_text("identical\n", encoding="utf-8")
    shared_cmds = home / ".claude-shared/commands"
    (shared_cmds / "deploy.md").write_text("SHARED deploy\n", encoding="utf-8")
    (shared_cmds / "same.md").write_text("identical\n", encoding="utf-8")

    rep = sync_all(reg, home=home)
    assert is_link(cmds)
    assert (shared_cmds / "deploy.md").read_text(encoding="utf-8") == "SHARED deploy\n"
    assert (shared_cmds / "deploy.md.conflict-work").read_text(encoding="utf-8") == "WORK deploy\n"
    assert (shared_cmds / "only-work.md").read_text(encoding="utf-8") == "unique\n"
    # Nothing that was in the profile is lost: every byte is in shared or in the backup area
    backups = home / ".claude-shared/.merge-backups"
    assert len(rep.backups) == 1
    backup = pathlib.Path(rep.backups[0])
    assert backup.is_relative_to(backups) and backup.parent.name == "work" and backup.name == "commands"
    assert (backup / "same.md").read_text(encoding="utf-8") == "identical\n"
    if not IS_WINDOWS:
        assert is_strict_mode(backups)[1] == 0o700
    assert not list(home.glob(".claude-work/.commands.claude-hub-bak*"))


def test_merge_never_writes_through_symlinks_inside_shared(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    canon = tmp_path / "dotfiles/skills/foo"
    canon.mkdir(parents=True)
    (canon / "SKILL.md").write_text("CANONICAL\n", encoding="utf-8")
    os.utime(canon / "SKILL.md", (1000, 1000))
    make_dir_link(home / ".claude-shared/skills/foo", canon)
    skills = _real_dir(home / ".claude-work/skills")
    (skills / "foo").mkdir()
    (skills / "foo/SKILL.md").write_text("stale local copy\n", encoding="utf-8")

    rep = sync_all(reg, home=home)
    assert (canon / "SKILL.md").read_text(encoding="utf-8") == "CANONICAL\n"
    assert (home / ".claude-shared/skills/foo.conflict-work/SKILL.md").read_text(encoding="utf-8") == "stale local copy\n"
    assert rep.conflicts


def test_merge_reconciles_appends_made_during_the_merge(isolated_env, monkeypatch):
    from claude_hub import sync as sync_mod

    home = isolated_env["home"]
    reg = isolated_env["reg"]
    proj = _real_dir(home / ".claude-work/projects")
    (proj / "-repo").mkdir()
    live = proj / "-repo/live.jsonl"
    live.write_text('{"turn":1}\n', encoding="utf-8")
    shared_live = home / ".claude-shared/projects/-repo/live.jsonl"
    shared_live.parent.mkdir(parents=True, exist_ok=True)
    shared_live.write_text('{"turn":1}\n', encoding="utf-8")  # already merged earlier

    real_merge_tree = sync_mod._merge_tree

    def merge_then_session_appends(src, dst, ctx, move_ok):
        real_merge_tree(src, dst, ctx, move_ok)
        if pathlib.Path(src).name == "projects":
            with open(pathlib.Path(src) / "-repo/live.jsonl", "a", encoding="utf-8") as fh:
                fh.write('{"turn":2}\n')  # a running Claude Code appends before the link swap

    monkeypatch.setattr(sync_mod, "_merge_tree", merge_then_session_appends)
    sync_all(reg, home=home)
    assert shared_live.read_text(encoding="utf-8") == '{"turn":1}\n{"turn":2}\n'


def test_relinking_a_foreign_symlinked_dir_copies_its_contents(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    dot = tmp_path / "dotfiles/commands"
    dot.mkdir(parents=True)
    (dot / "review.md").write_text("my review\n", encoding="utf-8")
    link = home / ".claude-work/commands"
    remove_link(link)
    make_dir_link(link, dot)

    rep = sync_all(reg, home=home)
    assert link_points_to(link, home / ".claude-shared/commands")
    assert (link / "review.md").read_text(encoding="utf-8") == "my review\n"
    assert (dot / "review.md").is_file(), "the old location must be left untouched"
    assert any("left untouched" in w for w in rep.warnings)


def test_history_merge_handles_partial_last_line_and_keeps_0600(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    shared_hist = home / ".claude-shared/history.jsonl"
    shared_hist.write_text('{"d":"a"}\n{"d":"partial"}', encoding="utf-8")
    hist = home / ".claude-work/history.jsonl"
    remove_link(hist)
    hist.write_text('{"d":"b"}\n{"d":"b"}\n{"d":"a"}\n', encoding="utf-8")
    if not IS_WINDOWS:
        os.chmod(hist, 0o644)

    sync_all(reg, home=home)
    lines = shared_hist.read_text(encoding="utf-8").splitlines()
    assert lines == ['{"d":"a"}', '{"d":"partial"}', '{"d":"b"}']
    if not IS_WINDOWS:
        assert is_strict_mode(shared_hist)[1] == 0o600


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX permission bits")
def test_sync_tightens_preexisting_loose_permissions(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    shared = home / ".claude-shared"
    os.chmod(shared, 0o755)
    os.chmod(shared / "paste-cache", 0o755)
    os.chmod(shared / "history.jsonl", 0o644)
    os.chmod(shared / "accounts.json", 0o644)
    os.chmod(home / ".claude-work", 0o755)

    sync_all(reg, home=home)
    assert is_strict_mode(shared)[1] == 0o700
    assert is_strict_mode(shared / "paste-cache")[1] == 0o700
    assert is_strict_mode(shared / "history.jsonl")[1] == 0o600
    assert is_strict_mode(shared / "accounts.json")[1] == 0o600
    assert is_strict_mode(home / ".claude-work")[1] == 0o700


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX symlinked settings")
def test_symlinked_settings_json_stays_a_link(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    dot = tmp_path / "settings.json"
    dot.write_text('{"model": "opus"}\n', encoding="utf-8")
    sp = home / ".claude-work/settings.json"
    sp.unlink()
    os.symlink(dot, sp)
    sync_all(reg, home=home)
    assert sp.is_symlink()
    assert "CLAUDE_CODE_TMPDIR" in json.loads(dot.read_text(encoding="utf-8"))["env"]


def test_per_account_claude_md_symlink_is_preserved(isolated_env, tmp_path: pathlib.Path):
    if IS_WINDOWS:
        pytest.skip("file symlinks need Developer Mode on Windows")
    home = isolated_env["home"]
    reg = json.loads(json.dumps(isolated_env["reg"]))
    canon = tmp_path / "canon.md"
    canon.write_text("canon\n", encoding="utf-8")
    work_md = tmp_path / "work.md"
    work_md.write_text("work\n", encoding="utf-8")
    os.symlink(work_md, home / ".claude-work/CLAUDE.md")
    os.symlink(tmp_path / "missing.md", home / ".claude-backup/CLAUDE.md")
    reg["claude_md_target"] = str(canon)
    sync_all(reg, home=home)
    assert os.readlink(home / ".claude-work/CLAUDE.md") == str(work_md)
    assert os.readlink(home / ".claude-backup/CLAUDE.md") == str(canon)  # dangling link repaired
    assert os.readlink(home / ".claude/CLAUDE.md") == str(canon)


def test_rc_hook_marker_is_not_fooled_by_substrings(isolated_env):
    home = isolated_env["home"]
    (home / ".zshrc").write_text("# maybe try the oh-my-zsh plugin claude.zsh later\n", encoding="utf-8")
    updated = install_shell_rc_hooks(isolated_env["reg"], home=home, shells=["zsh"])
    assert updated == [str(home / ".zshrc")]
    assert "source" in (home / ".zshrc").read_text(encoding="utf-8")
    assert install_shell_rc_hooks(isolated_env["reg"], home=home, shells=["zsh"]) == []


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX shells")
@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_posix_loader_survives_user_alias_of_same_name(isolated_env, shell):
    import shutil
    import subprocess

    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"{shell} not installed")
    loader = isolated_env["home"] / f".claude-shared/shell/claude.{shell}"
    flags = ["-f", "-i"] if shell == "zsh" else ["--norc", "--noprofile", "-i"]
    script = f"alias claude-work='claude-work --verbose'; source '{loader}' && echo LOADED"
    res = subprocess.run([exe, *flags, "-c", script], capture_output=True, text=True, timeout=30)
    assert "LOADED" in res.stdout, res.stderr


def test_generated_files_carry_version_stamp(isolated_env):
    from claude_hub import __version__

    bdir = isolated_env["bin_dir"]
    name = "claude-work.cmd" if IS_WINDOWS else "claude-work"
    assert f"claude-hub-version: {__version__}" in (bdir / name).read_text(encoding="utf-8")
    loader = isolated_env["home"] / ".claude-shared/shell/claude.zsh"
    assert f"claude-hub-version: {__version__}" in loader.read_text(encoding="utf-8")


def test_wrappers_never_clobber_foreign_executables(isolated_env):
    home = isolated_env["home"]
    bdir = isolated_env["bin_dir"]
    foreign = bdir / ("claude-usage.cmd" if IS_WINDOWS else "claude-usage")
    foreign.write_text("#!/bin/sh\necho someone else's tool\n", encoding="utf-8")
    rep = sync_all(isolated_env["reg"], home=home)
    assert "someone else's tool" in foreign.read_text(encoding="utf-8")
    assert any("Refusing to overwrite" in w for w in rep.warnings)


def test_legacy_token_shim_only_refreshed_when_present(isolated_env):
    home = isolated_env["home"]
    shim = home / ".claude-shared/setup-1yr-token.sh"
    assert not shim.exists()
    if IS_WINDOWS:
        return
    shim.write_text("#!/bin/sh\n# Managed by `claude-hub sync`\n", encoding="utf-8")
    sync_all(isolated_env["reg"], home=home)
    assert "token" in shim.read_text(encoding="utf-8")
    assert is_strict_mode(shim)[1] == 0o700


def test_ensure_generated_assets_current(isolated_env, tmp_path: pathlib.Path, monkeypatch):
    from claude_hub.sync import ASSET_STAMP_FILE, ensure_generated_assets_current

    home = isolated_env["home"]
    bdir = isolated_env["bin_dir"]
    assert ensure_generated_assets_current(home) == []  # sync just wrote the stamp

    wrapper_file = bdir / ("claude-work.cmd" if IS_WINDOWS else "claude-work")
    wrapper_file.write_text("#!/bin/sh\n# Auto-generated by `claude-hub sync` (old)\n", encoding="utf-8")
    (home / ".claude-shared" / ASSET_STAMP_FILE).write_text("0.0.1\nabc\n", encoding="utf-8")
    refreshed = ensure_generated_assets_current(home)
    assert wrapper_file.name in refreshed and "shell loaders" in refreshed
    assert "claude-hub-version:" in wrapper_file.read_text(encoding="utf-8")
    assert ensure_generated_assets_current(home) == []

    # No registry -> nothing to do; broken registry -> never raises
    empty = tmp_path / "empty-home"
    empty.mkdir()
    assert ensure_generated_assets_current(empty) == []
    (home / ".claude-shared" / ASSET_STAMP_FILE).write_text("stale\n", encoding="utf-8")
    (home / ".claude-shared/accounts.json").write_text("{broken", encoding="utf-8")
    assert ensure_generated_assets_current(home) == []
