"""Filesystem path helpers, constants, scratchpad hashing, and atomic I/O."""

from __future__ import annotations

import hashlib
import os
import pathlib
import platform
import pwd
import re
import shutil
import stat
import subprocess
import tempfile

SHARED_SUBDIRS: tuple[str, ...] = (
    "projects",
    "tasks",
    "plans",
    "todos",
    "teams",
    "agent-memory",
    "agents",
    "commands",
    "output-styles",
    "rules",
    "workflows",
    "file-history",
    "paste-cache",
    "plugins",
    "session-env",
    "skills",
)

SHARED_FILES: tuple[str, ...] = ("history.jsonl",)

# Profile-local entries that MUST remain isolated per account.
ISOLATED_ENTRIES: tuple[str, ...] = (
    ".claude.json",
    "oauth_token",
    "oauth_token.meta",
    "daemon",
    "daemon.lock",
    "daemon.log",
    "daemon.status.json",
    "sessions",
    "jobs",
    "policy-limits.json",
    "policy-limits.json.signature.json",
    "policy-limits.json.stamp.json",
    "remote-settings.json",
    "remote-settings.json.synced-at",
    "mcp-needs-auth-cache.json",
    "settings.json",
    "cache",
    "state",
    "stats-cache.json",
    "backups",
    "shell-snapshots",
    "telemetry",
    "debug",
)

# Directories under $HOME matching .claude-* that are tool-managed and should not be auto-imported.
IGNORED_PROFILE_DIRS: frozenset[str] = frozenset(
    {
        ".claude-shared",
        ".claude-tmp",
        ".claude-repowise",
    }
)

# macOS UNIX domain socket path hard limit (struct sockaddr_un.sun_path = 104 bytes).
MACOS_UDS_MAX_BYTES = 104


def resolve_home() -> pathlib.Path:
    """Resolve the user's real home directory.

    Honors ``CLAUDE_HUB_HOME`` (used by tests and custom installations).
    Guards against sandboxed ``~/.agy2`` HOME overrides on macOS where Keychain
    and profile lookups must target the real user home.
    """
    override = os.environ.get("CLAUDE_HUB_HOME")
    if override:
        return pathlib.Path(override).expanduser().resolve()

    env_home = os.environ.get("HOME", "")
    if env_home and not env_home.rstrip("/").endswith("/.agy2"):
        return pathlib.Path(env_home).expanduser()

    try:
        return pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return pathlib.Path.home()


def shared_dir(home: pathlib.Path | None = None) -> pathlib.Path:
    return (home or resolve_home()) / ".claude-shared"


def bin_dir(home: pathlib.Path | None = None) -> pathlib.Path:
    override = os.environ.get("CLAUDE_HUB_BIN_DIR")
    if override:
        return pathlib.Path(override).expanduser()
    return (home or resolve_home()) / ".local/bin"


def legacy_tmp_root() -> pathlib.Path:
    """Return the platform's default Claude Code temporary root (/private/tmp on macOS)."""
    uid = os.getuid()
    if platform.system() == "Darwin" and pathlib.Path("/private/tmp").is_dir():
        return pathlib.Path(f"/private/tmp/claude-{uid}")
    return pathlib.Path(f"/tmp/claude-{uid}")


def scratchpad_hash(session_id: str) -> str:
    """Compute Claude Code's 12-digit session scratchpad directory ID.

    Matches Claude Code's internal ``b8t(sessionId)``:
    ``sha256(session_id.lower())`` big-endian uint64 modulo ``10**12``, zero-padded.
    """
    digest = hashlib.sha256(session_id.lower().encode("utf-8")).digest()
    return f"{int.from_bytes(digest[:8], 'big') % (10**12):012d}"


def sanitize_cwd(cwd: str) -> str:
    """Convert a directory path into Claude Code's project folder name."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", cwd)


def decode_sanitized_cwd(sanitized: str) -> str | None:
    """Best-effort recovery of a real filesystem path from Claude's sanitized project dir name.

    Handles hyphenated directory names (e.g. ``docs-agentic-pipeline`` -> ``docs/agentic-pipeline``)
    by greedily matching existing filesystem entries from root ``/``.
    """
    if not sanitized or not sanitized.startswith("-"):
        return None
    tokens = sanitized.lstrip("-").split("-")
    if not tokens:
        return None

    def _walk(cur: pathlib.Path, idx: int) -> pathlib.Path | None:
        if idx == len(tokens):
            return cur if cur.exists() else None
        # Try longest hyphenated segment match first (greedy) so `agentic-pipeline` beats `agentic/pipeline`.
        for end in range(len(tokens), idx, -1):
            seg = "-".join(tokens[idx:end])
            cand = cur / seg
            if cand.exists():
                res = _walk(cand, end)
                if res is not None:
                    return res
            # Also try dot-prefixed hidden dirs when empty token precedes (e.g. `--local-bin` -> `/.local/bin`)
            if seg == "" and end == idx + 1 and idx + 1 < len(tokens):
                for hend in range(len(tokens), idx + 1, -1):
                    hseg = "." + "-".join(tokens[idx + 1 : hend])
                    hcand = cur / hseg
                    if hcand.exists():
                        res = _walk(hcand, hend)
                        if res is not None:
                            return res
        return None

    matched = _walk(pathlib.Path("/"), 0)
    return str(matched) if matched else None


def short_path(path_str: str, home: pathlib.Path | None = None) -> str:
    if not path_str:
        return ""
    h = str(home or resolve_home())
    if path_str == h:
        return "~"
    if path_str.startswith(h + "/"):
        return "~/" + path_str[len(h) + 1 :]
    return path_str


def atomic_write_text(path: pathlib.Path, content: str, mode: int | None = None) -> None:
    """Write text atomically via temp file + rename in the target directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        if mode is not None:
            os.chmod(path, mode)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def ensure_private_real_dir(path: pathlib.Path) -> None:
    """Ensure ``path`` exists as a real (non-symlink) 0o700 directory owned by current user."""
    if path.is_symlink():
        raise ValueError(f"Refusing symlink directory for CLAUDE_CODE_TMPDIR: {path}")
    if path.exists() and not path.is_dir():
        raise ValueError(f"Expected directory but found non-directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    st = os.lstat(path)
    if st.st_uid != os.getuid():
        raise PermissionError(f"Directory {path} owned by uid {st.st_uid}, expected {os.getuid()}")


def is_strict_mode(path: pathlib.Path) -> tuple[bool, int]:
    """Return (is_owner_only, actual_mode) using lstat."""
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    return (mode & 0o077) == 0, mode


def copy_tree_cow(src: pathlib.Path, dst: pathlib.Path) -> int:
    """Copy missing or newer regular files from ``src`` to ``dst`` without touching ``src``.

    Uses APFS copy-on-write cloning on macOS when ``dst`` does not exist and both paths
    reside on the same filesystem device. Returns the number of files copied/cloned.
    """
    if not src.is_dir():
        return 0
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Fast path: whole-tree APFS clone when dst does not exist yet on macOS same device
    if (
        platform.system() == "Darwin"
        and not dst.exists()
        and os.stat(src).st_dev == os.stat(dst.parent).st_dev
    ):
        res = subprocess.run(["cp", "-cRp", str(src), str(dst)], capture_output=True)
        if res.returncode == 0:
            return sum(1 for _, _, fs in os.walk(dst) for _ in fs)
        # Clean partial dst before falling back
        shutil.rmtree(dst, ignore_errors=True)

    copied = 0
    for root, _, files in os.walk(src):
        rel = pathlib.Path(root).relative_to(src)
        target_dir = dst / rel
        target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        for fn in files:
            sf = pathlib.Path(root) / fn
            df = target_dir / fn
            try:
                if sf.is_symlink() or not sf.is_file():
                    continue
                if not df.exists() or sf.stat().st_mtime > df.stat().st_mtime:
                    shutil.copy2(sf, df)
                    copied += 1
            except OSError:
                continue
    return copied


def sync_legacy_session_tmp(tmpdir: pathlib.Path, session_id: str, cwd: str) -> int:
    """Copy newer scratchpad / task-output files from legacy /tmp into persistent tmpdir."""
    legacy_root = legacy_tmp_root()
    if not legacy_root.is_dir():
        return 0

    uid = os.getuid()
    shared_root = tmpdir / f"claude-{uid}"
    shared_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(shared_root, 0o700)

    copied = 0
    hid = scratchpad_hash(session_id)
    pairs = [(legacy_root / "s" / hid, shared_root / "s" / hid)]
    if cwd:
        scwd = sanitize_cwd(cwd)
        pairs.append((legacy_root / scwd / session_id, shared_root / scwd / session_id))

    for src, dst in pairs:
        if src.is_dir():
            copied += copy_tree_cow(src, dst)
    return copied


def worst_uds_socket_length(tmpdir: pathlib.Path) -> int:
    """Estimate the longest Unix domain socket path Claude Code creates under tmpdir."""
    sample = f"{tmpdir}/cc-daemon-{os.getuid()}/12345678/spare/12345678.claim.sock"
    return len(sample.encode("utf-8"))
