"""Tests for config discovery, registry persistence, and path helpers."""

from __future__ import annotations

import os
import pathlib

import pytest

from claude_hub.config import (
    discover_existing_accounts,
    load_registry,
    validate_account_name,
)
from claude_hub.paths import (
    decode_sanitized_cwd,
    sanitize_cwd,
    scratchpad_hash,
    short_path,
)


def test_discover_accounts_skips_ignored_dirs(isolated_env):
    home = isolated_env["home"]
    accounts = discover_existing_accounts(home)
    names = [a["name"] for a in accounts]
    assert "default" in names
    assert "work" in names
    assert "backup" in names
    assert "repowise" not in names
    assert "shared" not in names

    by_name = {a["name"]: a for a in accounts}
    assert by_name["default"]["export_config_dir"] is False
    assert by_name["default"]["email"] == "alice@example.com"
    assert by_name["work"]["export_config_dir"] is True
    assert by_name["work"]["email"] == "alice@work.example.com"


def test_validate_account_name():
    assert validate_account_name("Work-2") == "work-2"
    with pytest.raises(ValueError):
        validate_account_name("shared")
    with pytest.raises(ValueError):
        validate_account_name("bad name!")
    with pytest.raises(ValueError):
        validate_account_name("-leading")


def test_scratchpad_hash_deterministic_12_digits():
    h1 = scratchpad_hash("f8833ec2-d5a8-45c8-ac54-db3f42d69bfc")
    h2 = scratchpad_hash("F8833EC2-D5A8-45C8-AC54-DB3F42D69BFC")
    assert h1 == h2
    assert len(h1) == 12
    assert h1.isdigit()
    # Verified against Claude Code 2.1.337's internal b8t()
    assert h1 == "802504397410"


def test_decode_sanitized_cwd_handles_hyphenated_dirs(tmp_path: pathlib.Path):
    nested = tmp_path / "docs" / "agentic-pipeline" / "sub-dir"
    nested.mkdir(parents=True)
    sanitized = sanitize_cwd(str(nested))
    assert decode_sanitized_cwd(sanitized) == str(nested)


def test_short_path(isolated_env):
    home = isolated_env["home"]
    assert short_path(str(home), home) == "~"
    assert short_path(str(home / "proj/a"), home) == os.path.join("~", "proj", "a")
    assert short_path("/tmp/foo", home) == "/tmp/foo"


def test_load_registry_missing(tmp_path: pathlib.Path):
    with pytest.raises(FileNotFoundError):
        load_registry(tmp_path)


# ---------------------------------------------------------------------------
# v0.4.0 review fixes: discovery guards, registry validation, sanitizer
# ---------------------------------------------------------------------------


def test_discovery_skips_reserved_names_symlinks_and_shared_aliases(isolated_env):
    from claude_hub.compat import make_dir_link

    home = isolated_env["home"]
    for nm in ("hub", "profile", "pool", "default"):
        (home / f".claude-{nm}").mkdir()
        (home / f".claude-{nm}/settings.json").write_text("{}", encoding="utf-8")
    make_dir_link(home / ".claude-mirror", home / ".claude-shared")
    names = [a["name"] for a in discover_existing_accounts(home)]
    assert names.count("default") == 1
    for bad in ("hub", "profile", "pool", "mirror"):
        assert bad not in names


def test_account_name_regex_rejects_trailing_newline():
    from claude_hub.config import ACCOUNT_NAME_RE

    assert ACCOUNT_NAME_RE.match("work")
    assert not ACCOUNT_NAME_RE.match("work\n")


def test_normalize_registry_rejects_unsafe_entries(tmp_path: pathlib.Path):
    from claude_hub.config import normalize_registry

    def reg(**acc):
        base = {"name": "work", "config_dir": str(tmp_path / ".claude-work")}
        base.update(acc)
        return {"claude_bin": "/bin/true", "shared_dir": str(tmp_path / "s"), "tmpdir": str(tmp_path / "s/tmp"), "accounts": [base]}

    for bad in ({"wrapper": "../../.zshrc"}, {"wrapper": "claude-hub"}, {"command": "x; rm -rf ~"}, {"name": "evil\n"}):
        with pytest.raises(ValueError):
            normalize_registry(reg(**bad), home=tmp_path)
    with pytest.raises(ValueError):
        normalize_registry(reg(config_dir="relative/dir"), home=tmp_path)
    with pytest.raises(ValueError):
        normalize_registry({"accounts": [{"name": "x"}], "claude_bin": "/bin/true"}, home=tmp_path)

    ok = normalize_registry(
        dict(reg(), shared_subdirs=["projects", "../etc", "sessions"], shared_files=["history.jsonl", ".credentials.json"]),
        home=tmp_path,
    )
    assert "../etc" not in ok["shared_subdirs"] and "sessions" not in ok["shared_subdirs"]
    assert ok["shared_files"] == ["history.jsonl"]
    # New default subdirectories reach older registries unless explicitly excluded
    assert "skills" in ok["shared_subdirs"]
    ok2 = normalize_registry(dict(reg(), shared_subdirs=["projects"], excluded_subdirs=["skills"]), home=tmp_path)
    assert "skills" not in ok2["shared_subdirs"] and "tasks" in ok2["shared_subdirs"]


def test_save_registry_keeps_non_ascii_paths_readable_by_the_launcher(tmp_path: pathlib.Path):
    from claude_hub.config import registry_path, save_registry

    save_registry({"tmpdir": "/home/José/.claude-shared/tmp", "accounts": []}, home=tmp_path)
    raw = registry_path(tmp_path).read_text(encoding="utf-8")
    assert "José" in raw and "\\u00e9" not in raw


def test_validate_config_dir_refuses_shared_store_and_home(isolated_env):
    from claude_hub.config import validate_config_dir

    home = isolated_env["home"]
    reg = isolated_env["reg"]
    for bad in (home, home / ".claude-shared", home / ".claude-shared/projects", home / ".claude-work"):
        with pytest.raises(ValueError):
            validate_config_dir(bad, home, reg)
    assert validate_config_dir(home / ".claude-new", home, reg) == home / ".claude-new"


def test_sanitize_cwd_matches_claude_code_for_underscores_and_dots():
    assert sanitize_cwd("/Users/me/investment_research_system") == "-Users-me-investment-research-system"
    assert sanitize_cwd("/a/b.c d") == "-a-b-c-d"


def test_decode_sanitized_cwd_recovers_underscores_dots_and_hidden_dirs(tmp_path: pathlib.Path):
    nested = tmp_path / "my_repo.v2" / ".hidden" / "sub-dir"
    nested.mkdir(parents=True)
    assert decode_sanitized_cwd(sanitize_cwd(str(nested))) == str(nested)


def test_find_project_dir_handles_truncated_long_names(tmp_path: pathlib.Path):
    from claude_hub.paths import MAX_SANITIZED_LENGTH, find_project_dir, project_dir_matches

    root = tmp_path / "projects"
    root.mkdir()
    short_cwd = "/work/repo"
    (root / sanitize_cwd(short_cwd)).mkdir()
    assert find_project_dir(root, short_cwd) == root / sanitize_cwd(short_cwd)

    long_cwd = "/" + "/".join(["segment"] * 40)
    long_name = sanitize_cwd(long_cwd)[:MAX_SANITIZED_LENGTH] + "-abc123"
    (root / long_name).mkdir()
    assert find_project_dir(root, long_cwd) == root / long_name
    assert project_dir_matches(long_name, long_cwd)
    assert not project_dir_matches(long_name, "/other")
