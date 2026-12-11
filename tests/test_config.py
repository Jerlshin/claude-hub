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
