"""Registry management, Claude binary discovery, and existing-profile auto-detection."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
from typing import Any

from claude_hub.paths import (
    IGNORED_PROFILE_DIRS,
    SHARED_FILES,
    SHARED_SUBDIRS,
    atomic_write_text,
    bin_dir,
    resolve_home,
    shared_dir,
)

SCHEMA_VERSION = 1
ACCOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,24}$")


def registry_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / "accounts.json"


def _is_claude_hub_wrapper(path: pathlib.Path) -> bool:
    """Detect whether ``path`` is a claude-hub wrapper script so we never self-loop."""
    try:
        if not path.is_file() or path.stat().st_size > 8192:
            return False
        head = path.read_text(encoding="utf-8", errors="ignore")[:512]
        return "claude-profile" in head or "claude-hub" in head
    except OSError:
        return False


def detect_claude_binary(home: pathlib.Path | None = None) -> str:
    """Locate the real Claude Code executable, avoiding wrapper self-loops."""
    env_bin = os.environ.get("CLAUDE_HUB_CLAUDE_BIN")
    if env_bin:
        p = pathlib.Path(env_bin).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)

    h = home or resolve_home()
    candidates = [
        pathlib.Path("/opt/homebrew/bin/claude"),
        pathlib.Path("/usr/local/bin/claude"),
        h / ".claude/local/claude",
        h / ".local/bin/claude",
        pathlib.Path("/usr/bin/claude"),
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK) and not _is_claude_hub_wrapper(cand):
            return str(cand)

    # Scan PATH skipping our own bin_dir wrappers
    own_bin = bin_dir(h).resolve()
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        ep = pathlib.Path(entry)
        try:
            if ep.resolve() == own_bin:
                continue
        except OSError:
            pass
        cand = ep / "claude"
        if cand.is_file() and os.access(cand, os.X_OK) and not _is_claude_hub_wrapper(cand):
            return str(cand)

    found = shutil.which("claude")
    if found and not _is_claude_hub_wrapper(pathlib.Path(found)):
        return found
    return "claude"


def _extract_email_from_profile(config_dir: pathlib.Path, is_default: bool, home: pathlib.Path) -> str:
    meta = config_dir / "oauth_token.meta"
    if meta.is_file():
        for line in meta.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("email="):
                email = line.split("=", 1)[1].strip()
                if email:
                    return email

    cfg = (home / ".claude.json") if is_default else (config_dir / ".claude.json")
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            oa = data.get("oauthAccount") or {}
            email = oa.get("emailAddress")
            if isinstance(email, str) and email:
                return email
        except Exception:
            pass
    return ""


def _detect_claude_md_target(home: pathlib.Path, profile_dirs: list[pathlib.Path]) -> str | None:
    """Detect if existing profiles already point CLAUDE.md at an external canonical file (e.g. AREI)."""
    for pdir in profile_dirs:
        link = pdir / "CLAUDE.md"
        if link.is_symlink():
            tgt = pathlib.Path(os.readlink(link))
            if tgt.exists():
                return str(tgt)
    shared_md = shared_dir(home) / "CLAUDE.md"
    if shared_md.exists():
        return str(shared_md)
    return None


def discover_existing_accounts(
    home: pathlib.Path | None = None,
    *,
    exclude: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Auto-discover ~/.claude and ~/.claude-* profiles on this machine."""
    h = home or resolve_home()
    excluded = set(IGNORED_PROFILE_DIRS) | (exclude or set())
    accounts: list[dict[str, Any]] = []
    priority = 1

    default_dir = h / ".claude"
    if default_dir.is_dir() or (h / ".claude.json").is_file():
        accounts.append(
            {
                "name": "default",
                "command": "claude",
                "wrapper": "claude-default",
                "config_dir": str(default_dir),
                "export_config_dir": False,
                "email": _extract_email_from_profile(default_dir, True, h),
                "display_name": "DF",
                "priority": priority,
            }
        )
        priority += 1

    for entry in sorted(h.iterdir(), key=lambda p: p.name) if h.is_dir() else []:
        if not entry.is_dir() or not entry.name.startswith(".claude-"):
            continue
        if entry.name in excluded:
            continue
        suffix = entry.name[len(".claude-") :]
        if not ACCOUNT_NAME_RE.match(suffix):
            continue
        # Only import dirs that look like real Claude Code profiles
        markers = (
            entry / ".claude.json",
            entry / "settings.json",
            entry / "oauth_token",
            entry / "projects",
        )
        if not any(m.exists() or m.is_symlink() for m in markers):
            continue
        accounts.append(
            {
                "name": suffix,
                "command": f"claude-{suffix}",
                "wrapper": f"claude-{suffix}",
                "config_dir": str(entry),
                "export_config_dir": True,
                "email": _extract_email_from_profile(entry, False, h),
                "display_name": suffix[:2].upper(),
                "priority": priority,
            }
        )
        priority += 1

    return accounts


def build_default_registry(
    home: pathlib.Path | None = None,
    accounts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    h = home or resolve_home()
    sdir = shared_dir(h)
    accs = accounts if accounts is not None else discover_existing_accounts(h)
    pdirs = [pathlib.Path(a["config_dir"]) for a in accs]
    reg: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "claude_bin": detect_claude_binary(h),
        "shared_dir": str(sdir),
        "tmpdir": str(sdir / "tmp"),
        "shared_subdirs": list(SHARED_SUBDIRS),
        "shared_files": list(SHARED_FILES),
        "accounts": accs,
    }
    md_target = _detect_claude_md_target(h, pdirs)
    if md_target:
        reg["claude_md_target"] = md_target
    return reg


def load_registry(home: pathlib.Path | None = None) -> dict[str, Any]:
    rp = registry_path(home)
    if not rp.exists():
        raise FileNotFoundError(
            f"Registry not found at {rp}. Run `claude-hub init` to initialize your multi-account setup."
        )
    data = json.loads(rp.read_text(encoding="utf-8"))
    return normalize_registry(data, home=home)


def normalize_registry(reg: dict[str, Any], home: pathlib.Path | None = None) -> dict[str, Any]:
    """Fill optional fields and ensure forward compatibility across schema versions."""
    h = home or resolve_home()
    sdir = shared_dir(h)
    reg.setdefault("schema_version", SCHEMA_VERSION)
    reg.setdefault("claude_bin", detect_claude_binary(h))
    reg.setdefault("shared_dir", str(sdir))
    reg.setdefault("tmpdir", str(sdir / "tmp"))
    reg.setdefault("shared_subdirs", list(SHARED_SUBDIRS))
    reg.setdefault("shared_files", list(SHARED_FILES))
    reg.setdefault("accounts", [])
    if "claude_md_target" not in reg:
        pdirs = [pathlib.Path(a["config_dir"]) for a in reg["accounts"]]
        md_target = _detect_claude_md_target(h, pdirs)
        if md_target:
            reg["claude_md_target"] = md_target
    return reg


def save_registry(reg: dict[str, Any], home: pathlib.Path | None = None) -> pathlib.Path:
    rp = registry_path(home)
    atomic_write_text(rp, json.dumps(reg, indent=2) + "\n", mode=0o600)
    return rp


def account_map(reg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {a["name"]: a for a in reg.get("accounts", [])}


def validate_account_name(name: str) -> str:
    clean = name.strip().lower()
    if not ACCOUNT_NAME_RE.match(clean):
        raise ValueError(
            f"Invalid account name {name!r}: must start with [a-z0-9] and contain only [a-z0-9_-] (max 25 chars)."
        )
    if clean in {
        "shared",
        "tmp",
        "hub",
        "profile",
        "accounts",
        "sessions",
        "handoff",
        "switch",
        "adopt",
        "router",
        "pool",
        "station",
        "stop",
        "usage",
        "quota",
        "status",
    }:
        raise ValueError(f"Reserved account name {clean!r}; choose a different profile name.")
    return clean
