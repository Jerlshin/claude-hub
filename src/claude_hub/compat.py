"""Cross-platform operating-system abstraction layer (macOS, Linux, and Windows).

Every OS-specific primitive used by claude-hub lives here so the rest of the code base
stays portable. Nothing in this module imports POSIX-only (``fcntl``, ``pwd``) or
Windows-only (``msvcrt``, ``_winapi``) modules at import time.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import platform
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# Windows file attribute / reparse constants (avoid relying on ``stat`` attributes absent on POSIX)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003

WINDOWS_EXECUTABLE_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


def os_label() -> str:
    """Human-friendly operating system label used in diagnostics."""
    if IS_MACOS:
        return f"macOS {platform.mac_ver()[0] or ''}".strip()
    if IS_WINDOWS:
        return f"Windows {platform.release()}".strip()
    if IS_LINUX:
        return f"Linux {platform.release()}".strip()
    return platform.system() or "unknown"


def current_uid() -> int:
    """Return the numeric user id (``0`` on Windows, which has no POSIX uids)."""
    getuid = getattr(os, "getuid", None)
    return int(getuid()) if getuid else 0


def supports_posix_permissions() -> bool:
    """Whether owner/group/other mode bits are meaningful on this platform."""
    return not IS_WINDOWS


def secure_chmod(path: os.PathLike[str] | str, mode: int) -> None:
    """Best-effort ``chmod`` that never raises (Windows only honors the read-only bit)."""
    with contextlib.suppress(OSError, NotImplementedError):
        os.chmod(path, mode)


def create_ssl_context() -> Any:
    """Create a verified TLS context compatible with OS root CAs on Python 3.13+.

    Python 3.13 enabled ``ssl.VERIFY_X509_STRICT`` by default, which rejects many
    corporate/enterprise root CAs in the OS trust store whose Basic Constraints
    extension is not marked critical. Clearing only that flag preserves full chain
    and hostname verification (``CERT_REQUIRED`` + ``check_hostname``).
    """
    import ssl

    ctx = ssl.create_default_context()
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict:
        ctx.verify_flags &= ~strict
    return ctx


def is_executable_file(path: os.PathLike[str] | str) -> bool:
    """Return True if ``path`` is a regular file the OS can execute."""
    p = os.fspath(path)
    if not os.path.isfile(p):
        return False
    if IS_WINDOWS:
        return p.lower().endswith(WINDOWS_EXECUTABLE_SUFFIXES)
    return os.access(p, os.X_OK)


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcInfo:
    pid: int
    ppid: int
    pgid: int
    state: str
    command: str


MAX_PID = 0x7FFFFFFF  # largest PID representable on every supported OS


def _coerce_pid(pid: Any) -> int | None:
    """Normalize untrusted PID input (JSON, slot ids, files) to a valid positive int or None."""
    if isinstance(pid, bool) or (isinstance(pid, float) and not pid.is_integer()):
        return None
    try:
        val = int(pid)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if 0 < val <= MAX_PID else None


def _win_pid_alive(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return ctypes.get_last_error() == error_access_denied
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _posix_pid_state(pid: int) -> str | None:
    """Return the single-letter process state (``Z`` = zombie) or None if unknown."""
    if IS_LINUX:
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                data = fh.read()
            return data.rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return None
    try:
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "state="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip()
        return out or ""
    except (OSError, subprocess.SubprocessError):
        return None


def pid_alive(pid: Any, *, strict: bool = True) -> bool:
    """Return True if ``pid`` refers to a running (non-zombie) process.

    ``strict=False`` skips the zombie check on POSIX (avoids spawning ``ps`` on macOS),
    which is useful on hot paths like the router's health endpoint.
    """
    p = _coerce_pid(pid)
    if p is None:
        return False
    if IS_WINDOWS:
        try:
            return _win_pid_alive(p)
        except (OSError, ValueError, OverflowError):
            return False
    try:
        os.kill(p, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    if not strict:
        return True
    state = _posix_pid_state(p)
    if state is None:
        return True
    return bool(state) and not state.startswith("Z")


_PROC_CACHE: tuple[float, list[ProcInfo]] | None = None
_PROC_CACHE_TTL = 1.0


def _linux_process_table() -> list[ProcInfo]:
    procs: list[ProcInfo] = []
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                stat_raw = fh.read()
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd_raw = fh.read()
        except OSError:
            continue
        try:
            tail = stat_raw.rsplit(")", 1)[1].split()
            state, ppid, pgid = tail[0], int(tail[1]), int(tail[2])
        except (IndexError, ValueError):
            continue
        command = cmd_raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        if not command:
            comm = stat_raw.split("(", 1)[-1].rsplit(")", 1)[0]
            command = f"[{comm}]"
        procs.append(ProcInfo(pid=pid, ppid=ppid, pgid=pgid, state=state, command=command))
    return procs


def _ps_process_table() -> list[ProcInfo]:
    out = subprocess.check_output(
        ["ps", "-axo", "pid=,ppid=,pgid=,stat=,command="],
        text=True,
        stderr=subprocess.DEVNULL,
        timeout=5,
        errors="replace",
    )
    procs: list[ProcInfo] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        try:
            procs.append(
                ProcInfo(
                    pid=int(parts[0]),
                    ppid=int(parts[1]),
                    pgid=int(parts[2]),
                    state=parts[3],
                    command=parts[4],
                )
            )
        except ValueError:
            continue
    return procs


def _windows_process_table() -> list[ProcInfo]:
    """Enumerate processes with full command lines via CIM, falling back to Toolhelp32."""
    import json

    ps_script = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,CommandLine,Name | ConvertTo-Json -Compress"
    )
    for shell in ("powershell", "pwsh"):
        exe = shutil.which(shell)
        if not exe:
            continue
        try:
            out = subprocess.check_output(
                [exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=20,
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            data = json.loads(out or "[]")
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        if isinstance(data, dict):
            data = [data]
        procs: list[ProcInfo] = []
        for row in data:
            try:
                pid = int(row.get("ProcessId") or 0)
                ppid = int(row.get("ParentProcessId") or 0)
            except (TypeError, ValueError):
                continue
            cmd = row.get("CommandLine") or row.get("Name") or ""
            procs.append(ProcInfo(pid=pid, ppid=ppid, pgid=pid, state="R", command=str(cmd)))
        return procs
    return _windows_toolhelp_table()


def _windows_toolhelp_table() -> list[ProcInfo]:
    import ctypes
    from ctypes import wintypes

    th32cs_snapprocess = 0x00000002
    invalid_handle = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = kernel32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
    if not snap or snap == invalid_handle:
        return []
    procs: list[ProcInfo] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            procs.append(
                ProcInfo(
                    pid=pid,
                    ppid=int(entry.th32ParentProcessID),
                    pgid=pid,
                    state="R",
                    command=str(entry.szExeFile),
                )
            )
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return procs


def process_table(*, use_cache: bool = True) -> list[ProcInfo]:
    """Return a snapshot of all processes (best-effort; empty list if unavailable)."""
    global _PROC_CACHE
    now = time.monotonic()
    if use_cache and _PROC_CACHE is not None and now - _PROC_CACHE[0] < _PROC_CACHE_TTL:
        return _PROC_CACHE[1]
    try:
        if IS_WINDOWS:
            procs = _windows_process_table()
        elif IS_LINUX and os.path.isdir("/proc"):
            procs = _linux_process_table()
        else:
            procs = _ps_process_table()
    except (OSError, subprocess.SubprocessError, ValueError):
        procs = []
    _PROC_CACHE = (now, procs)
    return procs


def process_command(pid: Any) -> str | None:
    """Return the full command line of ``pid`` (None if it is not running or unknown)."""
    p = _coerce_pid(pid)
    if p is None or not pid_alive(p):
        return None
    if IS_LINUX:
        try:
            with open(f"/proc/{p}/cmdline", "rb") as fh:
                raw = fh.read()
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            return None
    if IS_WINDOWS:
        for proc in process_table(use_cache=False):
            if proc.pid == p:
                return proc.command
        return None
    try:
        return subprocess.check_output(
            ["ps", "-p", str(p), "-o", "command="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
            errors="replace",
        ).strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def terminate_process(pid: int, *, force: bool = False) -> None:
    """Ask ``pid`` to exit (SIGTERM) or force it (SIGKILL / TerminateProcess). Raises OSError.

    Non-positive PIDs are refused: on POSIX ``kill(0)``/``kill(-1)`` would signal the whole
    process group or every process the user owns.
    """
    p = _coerce_pid(pid)
    if p is None or p == os.getpid():
        raise ProcessLookupError(f"refusing to signal invalid pid {pid!r}")
    if IS_WINDOWS:
        # Windows has no catchable SIGTERM for foreign console processes: TerminateProcess.
        os.kill(p, signal.SIGTERM)
        return
    os.kill(p, signal.SIGKILL if force else signal.SIGTERM)


def wait_for_exit(pid: int, timeout: float = 5.0, *, interval: float = 0.1) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(interval)
    return not pid_alive(pid)


def detached_popen_kwargs() -> dict[str, Any]:
    """``subprocess.Popen`` kwargs that fully detach a background daemon from the terminal."""
    if IS_WINDOWS:
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


def flush_std_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()


def exec_replace(argv: list[str], env: dict[str, str] | None = None) -> int:
    """Replace the current process with ``argv`` (POSIX) or run it and return its exit code (Windows).

    On Windows ``os.exec*`` does not truly replace the process (the console would be handed
    back to the shell immediately), so the child is run in the foreground instead while the
    parent ignores Ctrl+C (the child receives it directly from the shared console).
    """
    flush_std_streams()
    if IS_WINDOWS:
        prev = signal.getsignal(signal.SIGINT)
        try:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            return subprocess.call(argv, env=env)
        finally:
            signal.signal(signal.SIGINT, prev)
    if env is None:
        os.execvp(argv[0], argv)
    os.execvpe(argv[0], argv, env)
    return 0  # pragma: no cover - unreachable


# ---------------------------------------------------------------------------
# File locking
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def file_lock(path: pathlib.Path, *, timeout: float = 30.0) -> Iterator[None]:
    """Cross-process exclusive advisory lock backed by ``path`` (fcntl / msvcrt)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")  # noqa: SIM115 - closed in finally
    try:
        secure_chmod(path, 0o600)
        deadline = time.monotonic() + timeout
        if IS_WINDOWS:
            import msvcrt

            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {path}") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {path}") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


# ---------------------------------------------------------------------------
# Links (symlinks, Windows junctions & hard links)
# ---------------------------------------------------------------------------


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        return bool(isjunction(path))
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and tag == _IO_REPARSE_TAG_MOUNT_POINT


def is_link(path: os.PathLike[str] | str) -> bool:
    """True for symlinks and (on Windows) directory junctions."""
    p = os.fspath(path)
    if os.path.islink(p):
        return True
    return IS_WINDOWS and _is_junction(p)


def _strip_win_prefix(raw: str) -> str:
    for prefix in ("\\\\?\\UNC\\", "\\\\?\\", "\\??\\"):
        if raw.startswith(prefix):
            return ("\\\\" + raw[len(prefix):]) if prefix.endswith("UNC\\") else raw[len(prefix):]
    return raw


def win_long_path(path: os.PathLike[str] | str) -> str:
    """Return an extended-length ``\\\\?\\`` path on Windows so >260-char trees work without LongPathsEnabled.

    Returns ``os.fspath(path)`` unchanged on POSIX.
    """
    p = os.fspath(path)
    if not IS_WINDOWS or p.startswith(("\\\\?\\", "\\??\\")):
        return p
    abs_p = os.path.abspath(p)
    if abs_p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + abs_p[2:]
    return "\\\\?\\" + abs_p


def read_link(path: os.PathLike[str] | str) -> pathlib.Path | None:
    """Return the absolute target of a symlink/junction, or None if ``path`` is not a link."""
    p = os.fspath(path)
    if not is_link(p):
        return None
    try:
        raw = os.readlink(p)
    except (OSError, ValueError):
        return None
    target = pathlib.Path(_strip_win_prefix(os.fspath(raw)))
    if not target.is_absolute():
        target = pathlib.Path(p).parent / target
    return target


def normalize_path(path: os.PathLike[str] | str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(_strip_win_prefix(os.fspath(path)))))


def same_path(a: os.PathLike[str] | str, b: os.PathLike[str] | str) -> bool:
    """Lexically compare two paths (case-insensitive on Windows, no symlink resolution)."""
    return normalize_path(a) == normalize_path(b)


def link_points_to(link: os.PathLike[str] | str, target: os.PathLike[str] | str) -> bool:
    tgt = read_link(link)
    return tgt is not None and same_path(tgt, target)


def file_link_ok(link: pathlib.Path, target: pathlib.Path) -> bool:
    """True if ``link`` is a symlink to ``target`` or (Windows fallback) a hard link of it."""
    if link_points_to(link, target):
        return True
    if IS_WINDOWS and link.is_file() and target.is_file():
        with contextlib.suppress(OSError):
            return os.path.samefile(link, target)
    return False


def remove_link(path: os.PathLike[str] | str) -> None:
    """Remove a symlink or junction without touching what it points to."""
    p = os.fspath(path)
    try:
        os.unlink(p)
    except (IsADirectoryError, PermissionError):
        if not is_link(p):
            raise
        os.rmdir(p)


def _create_junction(target: str, link: str) -> None:
    try:
        import _winapi  # type: ignore[import-not-found]

        _winapi.CreateJunction(target, link)
        return
    except (ImportError, AttributeError):
        pass
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", link, target],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        raise OSError(f"mklink /J failed for {link}: {(res.stderr or res.stdout).strip()}")


def make_dir_link(link: pathlib.Path, target: pathlib.Path) -> str:
    """Create a directory link. Returns ``"symlink"`` or (Windows without privilege) ``"junction"``."""
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return "symlink"
    except OSError:
        if not IS_WINDOWS:
            raise
    _create_junction(str(target), str(link))
    return "junction"


def make_file_link(link: pathlib.Path, target: pathlib.Path) -> str:
    """Create a file link. Returns ``"symlink"`` or (Windows without privilege) ``"hardlink"``."""
    try:
        os.symlink(str(target), str(link))
        return "symlink"
    except OSError:
        if not IS_WINDOWS:
            raise
    os.link(str(target), str(link))
    return "hardlink"


def replace_link(link: pathlib.Path, target: pathlib.Path, *, directory: bool) -> str:
    """Point an existing link (or a missing path) at ``target`` without a window where it is absent.

    On POSIX a temporary symlink is renamed over ``link`` (atomic). Windows cannot rename over a
    junction, so the old link is removed and recreated. Refuses to replace real files/directories.
    """
    link = pathlib.Path(link)
    if os.path.lexists(link) and not is_link(link):
        raise FileExistsError(f"Refusing to replace non-link {link} with a link")
    if not IS_WINDOWS:
        tmp = link.with_name(f".{link.name}.claude-hub-link-{os.getpid()}")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        os.symlink(str(target), str(tmp), target_is_directory=directory)
        try:
            os.replace(tmp, link)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        return "symlink"
    if os.path.lexists(link):
        remove_link(link)
    return make_dir_link(link, target) if directory else make_file_link(link, target)


def paths_overlap(a: os.PathLike[str] | str, b: os.PathLike[str] | str) -> bool:
    """True if ``a`` and ``b`` resolve to the same directory or one contains the other.

    Symlinks (and junctions) are resolved; on case-insensitive filesystems or bind mounts the
    parent chains are additionally compared by inode identity.
    """
    try:
        ra = os.path.realpath(os.fspath(a))
        rb = os.path.realpath(os.fspath(b))
    except (OSError, ValueError):
        return False
    na, nb = normalize_path(ra), normalize_path(rb)
    if na == nb:
        return True
    sep = os.sep
    if na.startswith(nb.rstrip(sep) + sep) or nb.startswith(na.rstrip(sep) + sep):
        return True
    for inner, outer in ((ra, rb), (rb, ra)):
        p = pathlib.Path(inner)
        for cand in (p, *p.parents):
            try:
                if os.path.samefile(cand, outer):
                    return True
            except (OSError, ValueError):
                continue
    return False


def _make_writable_and_retry(func: Any, path: str, _exc: Any) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    func(path)


def safe_rmtree(path: os.PathLike[str] | str) -> None:
    """Delete a directory tree WITHOUT following symlinks or junctions into shared data."""
    p = win_long_path(path)
    if is_link(p):
        remove_link(p)
        return
    if not os.path.exists(p):
        return
    for root, dirs, files in os.walk(p, topdown=True, followlinks=False):
        keep: list[str] = []
        for d in dirs:
            dp = os.path.join(root, d)
            if is_link(dp):
                remove_link(dp)
            else:
                keep.append(d)
        dirs[:] = keep
        for f in files:
            fp = os.path.join(root, f)
            if is_link(fp):
                remove_link(fp)
    if sys.version_info >= (3, 12):
        shutil.rmtree(p, onexc=_make_writable_and_retry)
    else:
        shutil.rmtree(p, onerror=_make_writable_and_retry)


# ---------------------------------------------------------------------------
# Terminal
# ---------------------------------------------------------------------------

_CONSOLE_READY = False


def prepare_console() -> None:
    """Make stdout/stderr safe for Unicode box-drawing glyphs and enable ANSI on Windows."""
    global _CONSOLE_READY
    if _CONSOLE_READY:
        return
    _CONSOLE_READY = True
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(Exception):
            if IS_WINDOWS and enc != "utf8":
                reconfigure(encoding="utf-8", errors="replace")
            elif enc not in ("utf8", "utf16", "utf32"):
                reconfigure(errors="replace")
    if IS_WINDOWS:
        enable_windows_vt_mode()


def enable_windows_vt_mode() -> bool:
    """Enable ANSI escape processing on legacy Windows consoles. Returns True on success."""
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        enable_vt = 0x0004
        ok_any = False
        for std_handle in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
            handle = kernel32.GetStdHandle(std_handle)
            mode = wintypes.DWORD()
            if (
                handle
                and kernel32.GetConsoleMode(handle, ctypes.byref(mode))
                and kernel32.SetConsoleMode(handle, mode.value | enable_vt)
            ):
                ok_any = True
        return ok_any
    except (OSError, AttributeError):
        return False


@contextlib.contextmanager
def console_keys():
    """Single-key input, restoring terminal settings even on interruption."""
    if IS_WINDOWS:
        import msvcrt

        def read():
            key = msvcrt.getwch()
            if key in ("\x00", "\xe0"):
                return {"H": "k", "P": "j", "M": "\t"}.get(msvcrt.getwch(), "")
            return key

        yield read
    else:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            yield lambda: sys.stdin.read(1)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


@contextlib.contextmanager
def console_keys_poll():
    """Non-blocking / timeout single-key reader with arrow & paging key decoding.

    Yields ``read(timeout: float | None = 0.25) -> str | None``. Returns ``None`` when no key
    arrives within ``timeout`` seconds, enabling flicker-free live TUI auto-refresh.
    """
    if IS_WINDOWS:
        import msvcrt

        ext_map = {
            "H": "UP",
            "P": "DOWN",
            "K": "LEFT",
            "M": "RIGHT",
            "I": "PGUP",
            "Q": "PGDN",
            "G": "HOME",
            "O": "END",
        }

        def read(timeout: float | None = 0.25) -> str | None:
            deadline = None if timeout is None else (time.monotonic() + max(0.0, timeout))
            while True:
                if msvcrt.kbhit():
                    key = msvcrt.getwch()
                    if key in ("\x00", "\xe0"):
                        return ext_map.get(msvcrt.getwch(), "")
                    return key
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                time.sleep(0.025)

        yield read
    else:
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        csi_map = {
            "A": "UP",
            "B": "DOWN",
            "C": "RIGHT",
            "D": "LEFT",
            "H": "HOME",
            "F": "END",
            "Z": "BTAB",
            "5~": "PGUP",
            "6~": "PGDN",
            "1~": "HOME",
            "4~": "END",
        }

        def _read_byte(wait: float) -> str:
            r, _, _ = select.select([fd], [], [], max(0.0, wait))
            if not r:
                return ""
            raw = os.read(fd, 1)
            return raw.decode("utf-8", errors="replace") if raw else ""

        def read(timeout: float | None = 0.25) -> str | None:
            wait = None if timeout is None else max(0.0, timeout)
            try:
                r, _, _ = select.select([fd], [], [], wait)
            except (InterruptedError, OSError):
                return None
            if not r:
                return None
            raw = os.read(fd, 1)
            if not raw:
                return ""
            ch = raw.decode("utf-8", errors="replace")
            if ch != "\x1b":
                return ch
            # Peek briefly for CSI / SS3 escape sequence (arrow keys, PgUp/PgDn, Shift-Tab)
            nxt = _read_byte(0.02)
            if not nxt:
                return "\x1b"
            if nxt in ("[", "O"):
                seq = ""
                for _ in range(4):
                    c = _read_byte(0.015)
                    if not c:
                        break
                    seq += c
                    if c.isalpha() or c == "~":
                        break
                return csi_map.get(seq, "\x1b")
            return "\x1b"

        try:
            tty.setcbreak(fd)
            yield read
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
