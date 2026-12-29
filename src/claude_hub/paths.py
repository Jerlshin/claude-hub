"""Filesystem path helpers, constants, scratchpad hashing, and atomic I/O."""

from __future__ import annotations

import contextlib
import hashlib
import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator

from claude_hub.compat import (
    IS_MACOS,
    IS_WINDOWS,
    current_uid,
    file_lock,
    is_link,
    secure_chmod,
    win_long_path,
)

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
    ".credentials.json",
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
# Linux UNIX domain socket path hard limit (struct sockaddr_un.sun_path = 108 bytes).
LINUX_UDS_MAX_BYTES = 108


def uds_max_bytes() -> int | None:
    """Return the platform's UNIX domain socket path cap (None when not applicable, e.g. Windows)."""
    if IS_WINDOWS:
        return None
    return MACOS_UDS_MAX_BYTES if IS_MACOS else LINUX_UDS_MAX_BYTES


def resolve_home() -> pathlib.Path:
    """Resolve the user's real home directory.

    Honors ``CLAUDE_HUB_HOME`` (used by tests and custom installations).
    Guards against sandboxed ``~/.agy2`` HOME overrides on macOS where Keychain
    and profile lookups must target the real user home.
    """
    override = os.environ.get("CLAUDE_HUB_HOME")
    if override:
        return pathlib.Path(override).expanduser().resolve()

    if IS_WINDOWS:
        # USERPROFILE is authoritative on Windows (HOME is often set by Git Bash / MSYS to a POSIX path).
        profile = os.environ.get("USERPROFILE")
        return pathlib.Path(profile) if profile else pathlib.Path.home()

    env_home = os.environ.get("HOME", "")
    if env_home and not env_home.rstrip("/").endswith("/.agy2"):
        return pathlib.Path(env_home).expanduser()

    try:
        import pwd

        return pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        return pathlib.Path.home()


def shared_dir(home: pathlib.Path | None = None) -> pathlib.Path:
    return (home or resolve_home()) / ".claude-shared"


def local_dir(home: pathlib.Path | None = None) -> pathlib.Path:
    """Strictly machine-local private directory (SQLite ledger, machine-id, sync key, locks)."""
    return shared_dir(home) / "local"


def machine_id(home: pathlib.Path | None = None) -> str:
    """Return this machine's stable random identifier (0600, created once, never synced as a secret)."""
    base = local_dir(home)
    ensure_private_real_dir(base)
    mp = base / "machine-id"
    if mp.is_file():
        val = mp.read_text(encoding="utf-8", errors="ignore").strip()
        if re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", val):
            return val
    mid = uuid.uuid4().hex[:16]
    atomic_write_text(mp, mid + "\n", mode=0o600)
    return mid


def bin_dir(home: pathlib.Path | None = None) -> pathlib.Path:
    override = os.environ.get("CLAUDE_HUB_BIN_DIR")
    if override:
        return pathlib.Path(override).expanduser()
    return (home or resolve_home()) / ".local/bin"


def account_wrapper_path(bdir: pathlib.Path, wrapper: str) -> pathlib.Path:
    """Return the on-disk launcher for an account wrapper (``claude-work`` / ``claude-work.cmd``)."""
    return bdir / (f"{wrapper}.cmd" if IS_WINDOWS else wrapper)


def claude_tmp_dirname() -> str:
    """Name of the per-user directory Claude Code creates under its temp root."""
    return "claude" if IS_WINDOWS else f"claude-{current_uid()}"


def claude_tmp_roots(base: pathlib.Path) -> list[pathlib.Path]:
    """Candidate per-user Claude Code temp roots under ``base`` (``claude-<uid>`` on POSIX).

    Windows has no POSIX uid, so every existing ``claude*`` directory is considered, with
    ``claude`` as the default when nothing exists yet.
    """
    if not IS_WINDOWS:
        return [base / claude_tmp_dirname()]
    found: list[pathlib.Path] = []
    with contextlib.suppress(OSError):
        found = sorted(p for p in base.glob("claude*") if p.is_dir() and not is_link(p))
    return found or [base / claude_tmp_dirname()]


def legacy_tmp_root() -> pathlib.Path:
    """Return the platform's default Claude Code temporary root (/private/tmp on macOS)."""
    if IS_WINDOWS:
        return claude_tmp_roots(pathlib.Path(tempfile.gettempdir()))[0]
    uid = current_uid()
    if IS_MACOS and pathlib.Path("/private/tmp").is_dir():
        return pathlib.Path(f"/private/tmp/claude-{uid}")
    return pathlib.Path(f"/tmp/claude-{uid}")


def scratchpad_hash(session_id: str) -> str:
    """Compute Claude Code's 12-digit session scratchpad directory ID.

    Matches Claude Code's internal ``b8t(sessionId)``:
    ``sha256(session_id.lower())`` big-endian uint64 modulo ``10**12``, zero-padded.
    """
    digest = hashlib.sha256(session_id.lower().encode("utf-8")).digest()
    return f"{int.from_bytes(digest[:8], 'big') % (10**12):012d}"


# Claude Code caps project folder names at this many sanitized characters and appends a hash
# suffix for longer paths; such folders are matched by prefix (see ``find_project_dir``).
MAX_SANITIZED_LENGTH = 200


def sanitize_cwd(cwd: str) -> str:
    """Convert a directory path into Claude Code's project folder name.

    Claude Code replaces every non-alphanumeric character (including ``_`` and ``.``) with ``-``.
    Paths longer than ``MAX_SANITIZED_LENGTH`` are truncated by Claude Code and suffixed with a
    hash this module cannot reproduce; use :func:`find_project_dir` to locate those folders.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def project_dir_matches(name: str, cwd: str) -> bool:
    """True if Claude Code project folder ``name`` belongs to working directory ``cwd``."""
    sanitized = sanitize_cwd(cwd)
    if name == sanitized:
        return True
    if len(sanitized) > MAX_SANITIZED_LENGTH:
        return name.startswith(sanitized[:MAX_SANITIZED_LENGTH] + "-")
    return False


def find_project_dir(projects_root: pathlib.Path, cwd: str) -> pathlib.Path | None:
    """Locate the Claude Code project folder for ``cwd`` (handles truncated+hashed long names)."""
    sanitized = sanitize_cwd(cwd)
    if len(sanitized) <= MAX_SANITIZED_LENGTH:
        exact = projects_root / sanitized
        try:
            return exact if exact.is_dir() else None
        except OSError:
            return None
    prefix = sanitized[:MAX_SANITIZED_LENGTH] + "-"
    try:
        for entry in sorted(os.scandir(projects_root), key=lambda e: e.name):
            if entry.name.startswith(prefix) and entry.is_dir():
                return pathlib.Path(entry.path)
    except OSError:
        return None
    return None


def looks_absolute(path_str: str) -> bool:
    """True for absolute POSIX paths and Windows drive/UNC paths, regardless of host OS."""
    if not path_str:
        return False
    return path_str.startswith(("/", "\\\\")) or bool(re.match(r"^[A-Za-z]:[\\/]", path_str))


def decode_sanitized_cwd(sanitized: str) -> str | None:
    """Best-effort recovery of a real filesystem path from Claude's sanitized project dir name.

    Every ``-`` may stand for any non-alphanumeric character (``/``, ``-``, ``_``, ``.``, space...),
    so directory entries are listed level by level and matched by their *sanitized* names,
    longest match first (``agentic-pipeline`` beats ``agentic/pipeline``; ``.local`` and
    ``my_repo`` are recovered too). Windows drive roots (``C--Users-me-repo``) are supported.
    """
    if not sanitized:
        return None
    drive = re.match(r"^([A-Za-z])--(.*)$", sanitized)
    if drive and IS_WINDOWS:
        root = pathlib.Path(f"{drive.group(1).upper()}:\\")
        rest = drive.group(2)
    elif sanitized.startswith("-"):
        root = pathlib.Path("/")
        rest = sanitized[1:]
    else:
        return None
    if not rest:
        return None

    listing: dict[str, list[tuple[str, str]]] = {}

    def _children(cur: pathlib.Path) -> list[tuple[str, str]]:
        key = str(cur)
        if key not in listing:
            found: list[tuple[str, str]] = []
            try:
                with os.scandir(cur) as it:
                    for ent in it:
                        try:
                            if ent.is_dir():
                                found.append((sanitize_cwd(ent.name), ent.name))
                        except OSError:
                            continue
            except OSError:
                found = []
            found.sort(key=lambda t: len(t[0]), reverse=True)
            listing[key] = found
        return listing[key]

    def _walk(cur: pathlib.Path, remaining: str, depth: int) -> pathlib.Path | None:
        if not remaining:
            return cur
        if depth > 64:
            return None
        for san, real in _children(cur):
            if remaining == san:
                return cur / real
            if remaining.startswith(san + "-"):
                res = _walk(cur / real, remaining[len(san) + 1 :], depth + 1)
                if res is not None:
                    return res
        return None

    try:
        matched = _walk(root, rest, 0)
    except (OSError, RecursionError):
        return None
    return str(matched) if matched else None


def short_path(path_str: str, home: pathlib.Path | None = None) -> str:
    if not path_str:
        return ""
    h = str(home or resolve_home()).rstrip("/\\")
    cmp_path, cmp_home = (path_str.lower(), h.lower()) if IS_WINDOWS else (path_str, h)
    if cmp_path == cmp_home:
        return "~"
    for sep in ("/", "\\"):
        if cmp_path.startswith(cmp_home + sep):
            return "~" + sep + path_str[len(h) + 1 :]
    return path_str


def _replace_with_retry(src: pathlib.Path, dst: pathlib.Path, attempts: int = 20) -> None:
    """``os.replace`` that tolerates transient Windows sharing violations (file briefly open)."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not IS_WINDOWS or i == attempts - 1:
                raise
            time.sleep(0.05 * (i + 1))


def atomic_write_text(
    path: pathlib.Path,
    content: str,
    mode: int | None = None,
    *,
    newline: str | None = None,
    follow_symlinks: bool = False,
) -> None:
    """Write text atomically via temp file + rename in the target directory.

    With ``follow_symlinks=True`` a symlinked ``path`` (e.g. a dotfiles-managed settings.json)
    is kept as a link and its resolved target is rewritten instead of being replaced by a file.
    """
    if follow_symlinks and os.path.islink(path):
        path = pathlib.Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        if mode is not None and hasattr(os, "fchmod") and not IS_WINDOWS:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_path, path)
        if mode is not None:
            secure_chmod(path, mode)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def locked(path: pathlib.Path, *, timeout: float = 15.0) -> Iterator[None]:
    """Hold a cross-process lock guarding read-modify-write of ``path`` (sidecar ``.lock`` file)."""
    with file_lock(path.with_name(path.name + ".lock"), timeout=timeout):
        yield


def ensure_private_real_dir(path: pathlib.Path) -> None:
    """Ensure ``path`` exists as a real (non-symlink) 0o700 directory owned by current user.

    On Windows (no POSIX mode bits) the directory lives under the user profile, whose ACL
    already restricts it to the owner; only the non-link invariant is enforced.
    """
    if is_link(path):
        raise ValueError(f"Refusing symlink directory for CLAUDE_CODE_TMPDIR: {path}")
    if path.exists() and not path.is_dir():
        raise ValueError(f"Expected directory but found non-directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if IS_WINDOWS:
        return
    os.chmod(path, 0o700)
    st = os.lstat(path)
    if st.st_uid != current_uid():
        raise PermissionError(f"Directory {path} owned by uid {st.st_uid}, expected {current_uid()}")


def is_strict_mode(path: pathlib.Path) -> tuple[bool, int]:
    """Return (is_owner_only, actual_mode) using lstat (always owner-only on Windows)."""
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    if IS_WINDOWS:
        return True, mode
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
        IS_MACOS
        and not dst.exists()
        and os.stat(src).st_dev == os.stat(dst.parent).st_dev
    ):
        res = subprocess.run(["cp", "-cRp", str(src), str(dst)], capture_output=True)
        if res.returncode == 0:
            return sum(1 for _, _, fs in os.walk(dst) for _ in fs)
        # Clean partial dst before falling back
        shutil.rmtree(dst, ignore_errors=True)

    copied = 0
    src_walk = pathlib.Path(win_long_path(src))
    dst_walk = pathlib.Path(win_long_path(dst))
    for root, _, files in os.walk(src_walk):
        rel = pathlib.Path(root).relative_to(src_walk)
        target_dir = dst_walk / rel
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
    try:
        if legacy_root.resolve() == tmpdir.resolve() or tmpdir.resolve() in legacy_root.resolve().parents:
            return 0
    except OSError:
        return 0

    shared_root = claude_tmp_roots(tmpdir)[0]
    shared_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    secure_chmod(shared_root, 0o700)

    copied = 0
    hid = scratchpad_hash(session_id)
    pairs = [(legacy_root / "s" / hid, shared_root / "s" / hid)]
    if cwd:
        scwd = sanitize_cwd(cwd)
        pairs.append((legacy_root / scwd / session_id, shared_root / scwd / session_id))

    for src, dst in pairs:
        if src.is_dir():
            try:
                copied += copy_tree_cow(src, dst)
            except OSError:
                continue
    return copied


def worst_uds_socket_length(tmpdir: pathlib.Path) -> int:
    """Estimate the longest Unix domain socket path Claude Code creates under tmpdir."""
    sample = f"{tmpdir}/cc-daemon-{current_uid()}/12345678/spare/12345678.claim.sock"
    return len(sample.encode("utf-8"))
