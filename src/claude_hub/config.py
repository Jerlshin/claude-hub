"""Registry management, Claude binary discovery, and existing-profile auto-detection."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sys
from typing import Any

from claude_hub.compat import (
    IS_MACOS,
    IS_WINDOWS,
    is_executable_file,
    is_link,
    paths_overlap,
    read_link,
    same_path,
)
from claude_hub.paths import (
    IGNORED_PROFILE_DIRS,
    ISOLATED_ENTRIES,
    SHARED_FILES,
    SHARED_SUBDIRS,
    account_wrapper_path,
    atomic_write_text,
    bin_dir,
    looks_absolute,
    resolve_home,
    shared_dir,
)

SCHEMA_VERSION = 1
# ``\Z`` (not ``$``): ``$`` would also accept a trailing newline ("work\n").
ACCOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,24}\Z")
# Shell function names / wrapper file names generated for an account.
SAFE_COMMAND_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
# Names allowed in ``shared_subdirs`` / ``shared_files`` (single path component).
SAFE_ENTRY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")

RESERVED_ACCOUNT_NAMES: frozenset[str] = frozenset(
    {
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
        "launch",
        "exec",
    }
)

# Executables in the claude-hub bin dir an account wrapper may never take the name of.
RESERVED_BIN_NAMES: frozenset[str] = frozenset(
    {
        "claude",
        "claude-hub",
        "claude-profile",
        "claude-pool",
        "claude-accounts",
        "claude-usage",
        "claude-sessions",
        "claude-switch",
        "claude-router",
        "claude-handoff",
        "claude-adopt",
        "claude-stop",
    }
)


def registry_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / "accounts.json"


def _is_claude_hub_wrapper(path: pathlib.Path) -> bool:
    """Detect whether ``path`` is a claude-hub wrapper script so we never self-loop."""
    try:
        if not path.is_file() or path.stat().st_size > 8192:
            return False
        head = path.read_text(encoding="utf-8", errors="ignore")[:512]
        return "claude-profile" in head or "claude-hub" in head or "claude_hub" in head
    except OSError:
        return False


def _binary_names() -> tuple[str, ...]:
    return ("claude.exe", "claude.cmd", "claude.bat", "claude") if IS_WINDOWS else ("claude",)


def _usable_binary(cand: pathlib.Path) -> bool:
    return is_executable_file(cand) and not _is_claude_hub_wrapper(cand)


def detect_claude_binary(home: pathlib.Path | None = None) -> str:
    """Locate the real Claude Code executable on macOS, Linux, or Windows (never a wrapper)."""
    env_bin = os.environ.get("CLAUDE_HUB_CLAUDE_BIN")
    if env_bin:
        p = pathlib.Path(env_bin).expanduser()
        if is_executable_file(p):
            return str(p)

    h = home or resolve_home()
    candidates: list[pathlib.Path] = []
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        candidates += [h / ".local/bin/claude.exe", h / ".claude/local/claude.exe"]
        if appdata:
            candidates += [pathlib.Path(appdata) / "npm/claude.cmd"]
        if localappdata:
            candidates += [pathlib.Path(localappdata) / "Programs/claude/claude.exe"]
    else:
        if IS_MACOS:
            candidates.append(pathlib.Path("/opt/homebrew/bin/claude"))
        candidates += [
            pathlib.Path("/usr/local/bin/claude"),
            h / ".claude/local/claude",
            h / ".local/bin/claude",
            pathlib.Path("/usr/bin/claude"),
        ]
    for cand in candidates:
        if _usable_binary(cand):
            return str(cand)

    # Scan PATH (honoring PATHEXT names on Windows) while skipping our own wrapper directory
    own_bin = bin_dir(h)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        ep = pathlib.Path(entry.strip('"'))
        try:
            if same_path(ep.resolve(), own_bin.resolve()):
                continue
        except OSError:
            pass
        for name in _binary_names():
            cand = ep / name
            if _usable_binary(cand):
                return str(cand)

    found = shutil.which("claude")
    if found and not _is_claude_hub_wrapper(pathlib.Path(found)):
        return found
    return "claude"


def detect_hub_command(home: pathlib.Path | None = None) -> list[str]:
    """Return the most stable argv prefix that invokes claude-hub itself.

    Works for every install method (uv tool, pipx, pip --user, editable dev installs, or
    plain ``python -m claude_hub``) instead of assuming ``~/.local/bin/claude-hub``.
    """
    env_exe = os.environ.get("CLAUDE_HUB_EXE")
    if env_exe and is_executable_file(env_exe):
        return [env_exe]
    bdir = bin_dir(home)
    names = ("claude-hub.exe", "claude-hub.cmd", "claude-hub") if IS_WINDOWS else ("claude-hub",)
    for name in names:
        cand = bdir / name
        if is_executable_file(cand):
            return [str(cand)]
    found = shutil.which("claude-hub")
    if found:
        return [found]
    return [sys.executable, "-m", "claude_hub"]


def account_command(acc: dict[str, Any], home: pathlib.Path | None = None) -> list[str]:
    """argv prefix that launches Claude Code as ``acc`` (wrapper on POSIX, Python launcher on Windows).

    On Windows the generated ``.cmd`` wrapper is bypassed for programmatic launches so that
    arguments never pass through ``cmd.exe`` re-parsing.
    """
    if IS_WINDOWS:
        return [*detect_hub_command(home), "launch", str(acc["name"])]
    return [str(account_wrapper_path(bin_dir(home), str(acc["wrapper"])))]


def account_has_credentials(acc: dict[str, Any], home: pathlib.Path | None = None) -> bool:
    """True if an account has a 1-year token, a stored OAuth login, or a profile identity file."""
    h = home or resolve_home()
    cdir = pathlib.Path(acc["config_dir"])
    if (cdir / "oauth_token").is_file() or (cdir / ".credentials.json").is_file():
        return True
    identity = (h / ".claude.json") if not acc.get("export_config_dir", True) else (cdir / ".claude.json")
    return identity.is_file()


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
        tgt = read_link(pdir / "CLAUDE.md")
        if tgt is not None and tgt.exists():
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
    if "default" not in excluded and (default_dir.is_dir() or (h / ".claude.json").is_file()):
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

    try:
        entries = sorted(h.iterdir(), key=lambda p: p.name) if h.is_dir() else []
    except OSError:
        entries = []
    sdir = shared_dir(h)
    for entry in entries:
        if not entry.name.startswith(".claude-") or entry.name in excluded:
            continue
        # Symlinked aliases (e.g. ~/.claude-x -> ~/.claude-shared) are never imported as accounts
        if is_link(entry) or not entry.is_dir():
            continue
        suffix = entry.name[len(".claude-") :]
        if not ACCOUNT_NAME_RE.match(suffix) or suffix in RESERVED_ACCOUNT_NAMES or suffix == "default":
            continue
        if f"claude-{suffix}" in RESERVED_BIN_NAMES or paths_overlap(entry, sdir):
            continue
        # Only import dirs that look like real Claude Code profiles
        markers = (
            entry / ".claude.json",
            entry / "settings.json",
            entry / "oauth_token",
            entry / ".credentials.json",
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
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Registry {rp} is not valid JSON ({exc}). Fix it by hand or re-run `claude-hub init --force`."
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"Registry {rp} must contain a JSON object.")
    return normalize_registry(data, home=home)


def normalize_registry(reg: dict[str, Any], home: pathlib.Path | None = None) -> dict[str, Any]:
    """Fill optional fields and ensure forward compatibility across schema versions."""
    h = home or resolve_home()
    sdir = shared_dir(h)
    reg.setdefault("schema_version", SCHEMA_VERSION)
    if "claude_bin" not in reg:  # detection scans PATH: only when actually missing
        reg["claude_bin"] = detect_claude_binary(h)
    reg.setdefault("shared_dir", str(sdir))
    reg.setdefault("tmpdir", str(sdir / "tmp"))
    for key in ("shared_dir", "tmpdir"):
        val = os.path.expanduser(str(reg[key]))
        if not looks_absolute(val):
            raise ValueError(f"Registry field '{key}' must be an absolute path (got {reg[key]!r}).")
        reg[key] = val

    # Newly introduced shared subdirectories reach existing registries automatically;
    # list a name in ``excluded_subdirs`` to keep it per-profile.
    excluded = {str(x) for x in reg.get("excluded_subdirs", []) if isinstance(x, str)}
    stored_subdirs = reg.get("shared_subdirs")
    subdirs = list(stored_subdirs) if isinstance(stored_subdirs, list) else list(SHARED_SUBDIRS)
    subdirs += [s for s in SHARED_SUBDIRS if s not in subdirs and s not in excluded]
    reg["shared_subdirs"] = _safe_entries(subdirs)
    stored_files = reg.get("shared_files")
    reg["shared_files"] = _safe_entries(list(stored_files) if isinstance(stored_files, list) else list(SHARED_FILES))

    reg.setdefault("accounts", [])
    if not isinstance(reg["accounts"], list):
        raise ValueError("Registry field 'accounts' must be a list.")
    for idx, acc in enumerate(reg["accounts"]):
        if not isinstance(acc, dict) or not acc.get("name") or not acc.get("config_dir"):
            raise ValueError(
                f"Registry account #{idx + 1} must be an object with 'name' and 'config_dir'; fix accounts.json."
            )
        name = str(acc["name"])
        if not (ACCOUNT_NAME_RE.match(name)):
            raise ValueError(f"Registry account name {name!r} is invalid ([a-z0-9][a-z0-9_-]*, max 25 chars).")
        acc.setdefault("command", "claude" if name == "default" else f"claude-{name}")
        acc.setdefault("wrapper", f"claude-{name}")
        for key in ("command", "wrapper"):
            if not SAFE_COMMAND_RE.match(str(acc[key])):
                raise ValueError(f"Registry account {name!r} has an unsafe {key!r} value {acc[key]!r}.")
        if str(acc["wrapper"]) in RESERVED_BIN_NAMES:
            raise ValueError(f"Registry account {name!r} uses reserved wrapper name {acc['wrapper']!r}.")
        cdir = os.path.expanduser(str(acc["config_dir"]))
        if not looks_absolute(cdir):
            raise ValueError(f"Registry account {name!r} config_dir must be absolute (got {acc['config_dir']!r}).")
        acc["config_dir"] = cdir
        acc.setdefault("export_config_dir", name != "default")
        acc.setdefault("email", "")
        acc.setdefault("display_name", name[:2].upper())
        acc.setdefault("priority", 99)
        raw_aliases = acc.get("aliases")
        if isinstance(raw_aliases, list):
            acc["aliases"] = [str(x).strip().lower() for x in raw_aliases if isinstance(x, str) and x.strip()]
        else:
            acc["aliases"] = []
    if "claude_md_target" not in reg:
        pdirs = [pathlib.Path(a["config_dir"]) for a in reg["accounts"]]
        md_target = _detect_claude_md_target(h, pdirs)
        if md_target:
            reg["claude_md_target"] = md_target
    return reg


def _safe_entries(names: list[Any]) -> list[str]:
    """Keep only single-component shared entry names that are never per-account secrets/state."""
    out: list[str] = []
    for raw in names:
        name = str(raw)
        if SAFE_ENTRY_RE.match(name) and name not in ISOLATED_ENTRIES and name not in out:
            out.append(name)
    return out


def save_registry(reg: dict[str, Any], home: pathlib.Path | None = None) -> pathlib.Path:
    rp = registry_path(home)
    # ensure_ascii=False: the POSIX launcher greps paths straight out of this file, and
    # \uXXXX escapes would corrupt non-ASCII paths such as ~/Documents/José.
    atomic_write_text(rp, json.dumps(reg, indent=2, ensure_ascii=False) + "\n", mode=0o600, follow_symlinks=True)
    return rp


def validate_config_dir(
    path: str | os.PathLike[str],
    home: pathlib.Path | None = None,
    reg: dict[str, Any] | None = None,
) -> pathlib.Path:
    """Validate a user-supplied account ``config_dir`` (e.g. ``claude-hub add --config-dir``).

    Refuses relative paths, the home directory itself, anything overlapping the shared store
    or tmpdir, and directories already used by (or nested in) another registered account.
    """
    h = home or resolve_home()
    p = pathlib.Path(os.path.expanduser(os.fspath(path)))
    if not p.is_absolute():
        p = pathlib.Path(os.path.abspath(p))
    if same_path(os.path.realpath(p), os.path.realpath(h)):
        raise ValueError(f"Refusing config_dir {p}: it is your home directory.")
    sdir = pathlib.Path(reg["shared_dir"]) if reg and reg.get("shared_dir") else shared_dir(h)
    if paths_overlap(p, sdir):
        raise ValueError(f"Refusing config_dir {p}: it overlaps the shared store {sdir}.")
    if reg and reg.get("tmpdir") and paths_overlap(p, reg["tmpdir"]):
        raise ValueError(f"Refusing config_dir {p}: it overlaps the persistent tmpdir.")
    for acc in (reg or {}).get("accounts", []):
        other = acc.get("config_dir")
        if other and paths_overlap(p, other):
            raise ValueError(f"Refusing config_dir {p}: it overlaps account {acc.get('name')!r} ({other}).")
    return p


def account_map(reg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {a["name"]: a for a in reg.get("accounts", [])}


def resolve_account_name(reg: dict[str, Any], query: str) -> str | None:
    """Resolve canonical account name or configured alias to canonical account name."""
    q = (query or "").strip().lower()
    if not q:
        return None
    for acc in reg.get("accounts", []):
        if str(acc.get("name", "")).lower() == q:
            return str(acc["name"])
    for acc in reg.get("accounts", []):
        aliases = acc.get("aliases") or []
        if q in [str(a).lower() for a in aliases]:
            return str(acc["name"])
    return None


def validate_account_name(name: str) -> str:
    clean = name.strip().lower()
    if not ACCOUNT_NAME_RE.match(clean):
        raise ValueError(
            f"Invalid account name {name!r}: must start with [a-z0-9] and contain only [a-z0-9_-] (max 25 chars)."
        )
    if clean in RESERVED_ACCOUNT_NAMES:
        raise ValueError(f"Reserved account name {clean!r}; choose a different profile name.")
    return clean
