"""Cross-account session, task, plan, live child shell/monitor, router, and scratchpad discovery."""

from __future__ import annotations

import calendar
import json
import os
import pathlib
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from typing import Any

from claude_hub.compat import IS_LINUX, IS_WINDOWS, ProcInfo, process_command, process_table
from claude_hub.compat import pid_alive as _compat_pid_alive
from claude_hub.paths import (
    claude_tmp_roots,
    decode_sanitized_cwd,
    legacy_tmp_root,
    looks_absolute,
    project_dir_matches,
    resolve_home,
    sanitize_cwd,
    scratchpad_hash,
)
from claude_hub.router import query_router_routes

UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)
FULL_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

# Claude Code job states after which a background job no longer runs anything.
TERMINAL_JOB_STATES = frozenset(
    {"done", "stopped", "failed", "error", "errored", "cancelled", "canceled", "killed", "exited", "finished"}
)

# Substrings identifying MCP servers, language servers & internal helper processes
# (excluded from user shell/monitor counts)
_IGNORED_CHILD_MARKERS: tuple[str, ...] = (
    "-mcp",
    "_mcp",
    "mcp-server",
    " mcp",
    "/mcp",
    "context7",
    "repowise",
    "mlflow-mcp",
    "kgx mcp",
    "arxiv-mcp",
    "playwright-mcp",
    "caffeinate",
    "osascript",
    "langserver",
    "language-server",
    "--stdio",
    "gopls",
    "rust-analyzer",
    "clangd",
    "jdtls",
)

# Claude Code's own "kill the child when my stdin closes" wrapper used for internal helpers
# (git status, gh, ...): `/bin/sh -c exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & ...`
_CLAUDE_INTERNAL_WRAPPER_MARKER = '"$@" & watcher=$!'

_MONITOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\blogs\s+-f\b"),
    re.compile(r"\btail\s+.*-[a-zA-Z]*[fF]\b"),
    re.compile(r"\bwhile\s+true\b"),
    re.compile(r"\bwatch\b"),
    re.compile(r"--follow\b"),
    re.compile(r"\bsleep\s+\d+.*\bdone\b"),
)

_EVAL_PAYLOAD_RE = re.compile(r"\beval\s+'(.*)'\s*(?:<\s*/dev/null|&&\s*pwd\b|$)", re.S)

_MAX_PID = 0x7FFFFFFF


def pid_alive(pid: Any) -> bool:
    """True if ``pid`` is a running, non-zombie process (cross-platform)."""
    return _compat_pid_alive(pid)


def _as_pid(pid: Any) -> int | None:
    if isinstance(pid, bool) or (isinstance(pid, float) and not pid.is_integer()):
        return None
    try:
        val = int(pid)
    except (TypeError, ValueError, OverflowError):
        return None
    return val if 0 < val <= _MAX_PID else None


def is_full_session_id(value: Any) -> bool:
    """True for a complete Claude Code session UUID."""
    return isinstance(value, str) and bool(FULL_UUID_RE.match(value))


# ---------------------------------------------------------------------------
# Process identity (PID-reuse guard)
# ---------------------------------------------------------------------------

TEST_CLAUDE_NAMES_ENV = "CLAUDE_HUB_TEST_CLAUDE_NAMES"
_CLAUDE_EXECUTABLE_NAMES = frozenset({"claude", "claude.exe"})
_JS_RUNTIME_NAMES = frozenset({"node", "node.exe", "nodejs", "bun", "bun.exe"})
_CLAUDE_PACKAGE_MARKER = "@anthropic-ai/claude-code"
_NATIVE_VERSIONS_MARKER = "/claude/versions/"
_LSTART_FORMAT = "%a %b %d %H:%M:%S %Y"


def _extra_claude_names() -> set[str]:
    """Extra executable/script basenames accepted as Claude Code (test escape hatch only)."""
    raw = os.environ.get(TEST_CLAUDE_NAMES_ENV, "")
    return {n.strip().lower() for n in re.split(r"[,;]", raw) if n.strip()}


def _basename(token: str) -> str:
    t = token.strip().strip('"').strip("'").replace("\\", "/").rstrip("/")
    return t.rsplit("/", 1)[-1].lower()


def _split_command(command: str, argv0_hint: str | None = None) -> tuple[str, str]:
    """Best-effort ``(argv0, argv1)`` from a flattened command line (handles quoted Windows paths)."""
    cmd = command.strip()
    if argv0_hint and cmd.startswith(argv0_hint):
        argv0, rest = argv0_hint, cmd[len(argv0_hint) :].strip()
    elif cmd.startswith('"'):
        end = cmd.find('"', 1)
        argv0, rest = (cmd[1:], "") if end == -1 else (cmd[1:end], cmd[end + 1 :].strip())
    else:
        parts = cmd.split(None, 1)
        argv0 = parts[0] if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
    if rest.startswith('"'):
        end = rest.find('"', 1)
        argv1 = rest[1:end] if end != -1 else rest[1:]
    else:
        argv1 = rest.split(None, 1)[0] if rest else ""
    return argv0, argv1


def command_looks_like_claude(command: str, *, argv0: str | None = None, argv1: str | None = None) -> bool:
    """True if a process command line is Claude Code itself (never a shell, MCP server or the router).

    Accepts a ``claude``/``claude.exe`` executable, the native installer's versioned binary,
    or a JS runtime (node/bun) running ``@anthropic-ai/claude-code`` or a ``claude`` script.
    """
    if not command:
        return False
    s0, s1 = _split_command(command, argv0)
    a0 = argv0 if argv0 is not None else s0
    a1 = argv1 if argv1 is not None else s1
    b0, b1 = _basename(a0), _basename(a1)
    if b0 in _CLAUDE_EXECUTABLE_NAMES:
        return True
    if _NATIVE_VERSIONS_MARKER in a0.replace("\\", "/").lower():
        return True
    if b0 in _JS_RUNTIME_NAMES and (
        b1 in _CLAUDE_EXECUTABLE_NAMES or _CLAUDE_PACKAGE_MARKER in command.replace("\\", "/").lower()
    ):
        return True
    extra = _extra_claude_names()
    if extra:
        tokens = [b0, b1, *(_basename(t) for t in command.split()[:3])]
        return any(t in extra for t in tokens if t)
    return False


def process_identity(pid: Any) -> tuple[str, str, str] | None:
    """Return ``(argv0, argv1, full_command)`` for a running process, or None if unknown."""
    p = _as_pid(pid)
    if p is None:
        return None
    if IS_LINUX and os.path.isdir(f"/proc/{p}"):
        try:
            with open(f"/proc/{p}/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:
            return None
        args = [a.decode("utf-8", errors="replace") for a in raw.split(b"\x00") if a]
        if not args:
            return None
        return args[0], (args[1] if len(args) > 1 else ""), " ".join(args)
    command = process_command(p)
    if not command:
        return None
    hint: str | None = None
    if not IS_WINDOWS:
        try:
            hint = (
                subprocess.check_output(
                    ["ps", "-p", str(p), "-o", "comm="],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    errors="replace",
                ).strip()
                or None
            )
        except (OSError, subprocess.SubprocessError):
            hint = None
    argv0, argv1 = _split_command(command, hint)
    return argv0, argv1, command


def process_start_times(pids: Iterable[Any]) -> dict[int, str]:
    """Start time of each PID in Claude Code's ``procStart`` format (``TZ=UTC ps -o lstart=``).

    One ``ps`` call for all PIDs. Returns ``{}`` where unavailable (Windows, BusyBox ``ps``).
    """
    if IS_WINDOWS:
        return {}
    valid = sorted({p for p in (_as_pid(x) for x in pids) if p is not None})
    if not valid:
        return {}
    env = dict(os.environ, TZ="UTC", LC_ALL="C", LANG="C")
    try:
        out = subprocess.check_output(
            ["ps", "-o", "pid=,lstart=", "-p", ",".join(str(p) for p in valid)],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
            env=env,
            errors="replace",
        )
    except subprocess.CalledProcessError as exc:  # exits 1 when some PIDs are gone
        out = exc.output or ""
    except (OSError, subprocess.SubprocessError):
        return {}
    res: dict[int, str] = {}
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            res[int(parts[0])] = " ".join(parts[1].split())
    return res


def proc_start_matches(expected: Any, actual: Any) -> bool:
    """Compare a recorded ``procStart`` with the live process start time.

    Unknown/unparseable formats count as a match (best effort), so only a provable
    mismatch marks a PID as recycled.
    """
    e = " ".join(str(expected or "").split())
    a = " ".join(str(actual or "").split())
    if not e or not a or e == a:
        return True
    try:
        te = calendar.timegm(time.strptime(e, _LSTART_FORMAT))
        ta = calendar.timegm(time.strptime(a, _LSTART_FORMAT))
    except ValueError:
        return True
    return abs(te - ta) <= 2


def verify_claude_process(pid: Any, proc_start: str | None = None) -> bool:
    """Confirm ``pid`` is still the same running Claude Code process before signaling it."""
    p = _as_pid(pid)
    if p is None or not _compat_pid_alive(p):
        return False
    if proc_start:
        actual = process_start_times([p]).get(p)
        if actual and not proc_start_matches(proc_start, actual):
            return False
    ident = process_identity(p)
    if ident is None:
        return False
    argv0, argv1, command = ident
    return command_looks_like_claude(command, argv0=argv0, argv1=argv1)


def ancestor_pids(pid: int | None = None) -> set[int]:
    """PIDs of every ancestor of ``pid`` (default: this process), best effort."""
    start = pid or os.getpid()
    parent = {p.pid: p.ppid for p in process_table(use_cache=False)}
    out: set[int] = set()
    cur = parent.get(start) or (os.getppid() if start == os.getpid() else 0)
    while cur and cur > 0 and cur not in out:
        out.add(cur)
        cur = parent.get(cur, 0)
    return out


def _liveness_probe(procs: list[ProcInfo]) -> Callable[[Any], bool]:
    """PID liveness from one process-table snapshot (falls back to a direct check if absent)."""
    by_pid = {p.pid: p for p in procs}
    cache: dict[int, bool] = {}

    def alive(pid: Any) -> bool:
        p = _as_pid(pid)
        if p is None:
            return False
        if p not in cache:
            info = by_pid.get(p)
            cache[p] = (not info.state.startswith("Z")) if info is not None else _compat_pid_alive(p)
        return cache[p]

    return alive


# ---------------------------------------------------------------------------
# Child shells & monitors
# ---------------------------------------------------------------------------


def _extract_claude_shell_command(raw_cmd: str) -> str:
    """Unwrap Claude Code's zsh/bash snapshot boilerplate to recover the user's real command."""
    cmd = raw_cmd.strip()
    m = _EVAL_PAYLOAD_RE.search(cmd)
    if m:
        inner = m.group(1)
        # Unescape POSIX single-quote sequence: '"'"' -> '
        inner = inner.replace("'\"'\"'", "'")
        # macOS `ps` encodes literal newlines inside argv as `\012`
        inner = inner.replace("\\012", "\n")
        cmd = inner.strip()
    return cmd


def _summarize_command(cmd: str, max_len: int = 110) -> str:
    lines = [ln.strip() for ln in cmd.splitlines() if ln.strip()]
    # Skip leading `cd /path` when followed by the actual working command
    if len(lines) > 1 and lines[0].startswith("cd "):
        lines = lines[1:]
    flat = " ; ".join(lines)
    flat = re.sub(r"\s+", " ", flat).strip()
    if len(flat) <= max_len:
        return flat
    return flat[: max_len - 1].rstrip() + "…"


def _classify_child_kind(cmd: str) -> str:
    for pat in _MONITOR_PATTERNS:
        if pat.search(cmd):
            return "monitor"
    return "shell"


def _is_ignored_child(raw_cmd: str) -> bool:
    low = raw_cmd.lower()
    is_user_shell = "shell-snapshots" in low
    if _CLAUDE_INTERNAL_WRAPPER_MARKER in raw_cmd and not is_user_shell:
        return True
    if (
        any(marker in low for marker in _IGNORED_CHILD_MARKERS)
        and not is_user_shell
        and not low.startswith(("/bin/zsh -c", "/bin/bash -c", "/bin/sh -c"))
    ):
        return True
    # Skip conhost helpers on Windows and bare `npm exec` / `uvx` MCP launchers everywhere
    if "conhost.exe" in low:
        return True
    return low.startswith(("npm exec ", "/opt/homebrew/bin/uv tool uvx ", "uv tool uvx ", "npx "))


def detect_session_children(
    parent_pids: set[int], procs: list[ProcInfo] | None = None
) -> dict[int, list[dict[str, Any]]]:
    """Inspect active user background shells and monitors spawned by live Claude Code PIDs.

    Uses one process-table snapshot (``procs``, or a fresh one) for all PIDs.
    """
    if not parent_pids:
        return {}

    result: dict[int, list[dict[str, Any]]] = {}
    for proc in procs if procs is not None else process_table():
        pid, ppid, pgid = proc.pid, proc.ppid, proc.pgid
        if ppid not in parent_pids:
            continue
        if proc.state.startswith("Z"):
            continue
        raw_cmd = proc.command
        if _is_ignored_child(raw_cmd):
            continue
        # Only treat actual shell/script/worker children as live session commands
        cleaned = _extract_claude_shell_command(raw_cmd)
        if not cleaned:
            continue
        kind = _classify_child_kind(cleaned)
        if re.search(r"(?i)sk-ant-|bearer |password|api[_-]?key|token[ =]|authorization:|/r/[0-9a-f]{16}", cleaned):
            cleaned = "[sensitive command hidden]"
        result.setdefault(ppid, []).append(
            {
                "pid": pid,
                "pgid": pgid,
                "kind": kind,
                "command": cleaned,
                "summary": _summarize_command(cleaned),
            }
        )
    return result


def format_live_children_badge(shells: int, monitors: int) -> str:
    parts: list[str] = []
    if shells:
        parts.append(f"{shells} shell" + ("s" if shells != 1 else ""))
    if monitors:
        parts.append(f"{monitors} monitor" + ("s" if monitors != 1 else ""))
    return " · ".join(parts)


def task_summary(shared: pathlib.Path, session_id: str) -> dict[str, int] | None:
    tdir = shared / "tasks" / session_id
    if not tdir.is_dir():
        return None
    counts = {"total": 0, "completed": 0, "in_progress": 0, "pending": 0}
    for f in tdir.glob("*.json"):
        try:
            obj = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(obj, dict) or "id" not in obj:
            continue
        counts["total"] += 1
        st = str(obj.get("status", "pending")).lower()
        if st in ("completed", "done"):
            counts["completed"] += 1
        elif st == "in_progress":
            counts["in_progress"] += 1
        else:
            counts["pending"] += 1
    return counts if counts["total"] > 0 else None


def format_tasks_plain(ts: dict[str, int] | None) -> str:
    if not ts:
        return "·"
    parts = [f"{ts['completed']}/{ts['total']}"]
    sub: list[str] = []
    if ts["in_progress"]:
        sub.append(f"{ts['in_progress']} wip")
    if ts["pending"]:
        sub.append(f"{ts['pending']} open")
    if sub:
        parts.append(" · ".join(sub))
        return f"{parts[0]} ({parts[1]})"
    return f"{parts[0]} done"


def scratchpad_counts(tmpdir: pathlib.Path, session_id: str, cwd: str = "") -> tuple[int, int]:
    """Return (persistent_file_count, legacy_tmp_file_count) across both scratchpad layouts."""
    hid = scratchpad_hash(session_id)
    shared_roots = claude_tmp_roots(tmpdir)
    legacy_root: pathlib.Path | None = legacy_tmp_root()
    if any(legacy_root == r for r in shared_roots):
        legacy_root = None  # CLAUDE_CODE_TMPDIR already points at the default temp root

    rels = [pathlib.Path("s") / hid / "scratchpad"]
    if cwd:
        rels.append(pathlib.Path(sanitize_cwd(cwd)) / session_id / "scratchpad")

    def _count(d: pathlib.Path) -> int:
        try:
            return sum(1 for _ in d.iterdir()) if d.is_dir() else 0
        except OSError:
            return 0

    s_cnt = 0
    l_cnt = 0
    for rel in rels:
        for root in shared_roots:
            s_cnt += _count(root / rel)
        if legacy_root is not None:
            l_cnt += _count(legacy_root / rel)
    return s_cnt, l_cnt


def infer_cwd_from_transcript(jsonl_path: pathlib.Path) -> str | None:
    if not jsonl_path.is_file():
        return None
    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 200:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                cwd = obj.get("cwd") if isinstance(obj, dict) else None
                if isinstance(cwd, str) and looks_absolute(cwd):
                    return cwd
    except OSError:
        pass
    # Fallback: decode project parent directory name against the real filesystem
    return decode_sanitized_cwd(jsonl_path.parent.name)


def _path_tail(path_str: str) -> str:
    return re.split(r"[\\/]", path_str)[-1]


def _infer_cwd_from_job_dir(job_dir: pathlib.Path, state: dict[str, Any]) -> str:
    for key in ("cwd", "projectPath", "workdir"):
        val = state.get(key)
        if isinstance(val, str) and looks_absolute(val):
            return val

    lp = state.get("linkScanPath") or ""
    if isinstance(lp, str) and lp:
        lp_path = pathlib.Path(lp)
        found = infer_cwd_from_transcript(lp_path)
        if found:
            return found
        # Even if the .jsonl was deleted/archived, recover CWD from its project dir segment
        decoded = decode_sanitized_cwd(lp_path.parent.name)
        if decoded:
            return decoded

    tl = job_dir / "timeline.jsonl"
    if tl.is_file():
        try:
            with tl.open("r", encoding="utf-8", errors="replace") as fh:
                for i, line in enumerate(fh):
                    if i > 60:
                        break
                    if '"cwd"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    cwd = obj.get("cwd") if isinstance(obj, dict) else None
                    if isinstance(cwd, str) and looks_absolute(cwd):
                        return cwd
        except OSError:
            pass
    return ""


def _ms_to_s(val: Any) -> float:
    try:
        return float(val or 0) / 1000.0
    except (TypeError, ValueError):
        return 0.0


def new_session_record(session_id: str, **overrides: Any) -> dict[str, Any]:
    """Return a blank session record with every key consumers rely on."""
    rec: dict[str, Any] = {
        "session_id": session_id,
        "short_id": session_id[:8],
        "account": None,
        "accounts_seen": [],
        "mode": "RECENT",
        "pid": None,
        "cwd": "",
        "name": "",
        "activity": "",
        "status": "",
        "detail": "",
        "in_flight": 0,
        "in_flight_shells": [],
        "live_children": [],
        "live_shells": 0,
        "live_monitors": 0,
        "children_unknown": False,
        "routed": False,
        "route_slot": None,
        "initial_account": None,
        "routed_account": None,
        "route_requests": 0,
        "route_swaps": [],
        "pooled": False,
        "pool_accounts": None,
        "respawn_flags": [],
        "updated_at": 0.0,
        "bg_live": False,
        "fg_live": False,
        "bg_account": None,
        "bg_accounts": set(),
        "fg_accounts": set(),
        "job_accounts": set(),
        "bg_pids": {},
        "fg_pids": {},
        "proc_starts": {},
        "tasks": None,
        "scratch_shared": 0,
        "scratch_legacy": 0,
    }
    rec.update(overrides)
    return rec


class _TranscriptIndex:
    """Lazily built ``{session_stem: transcript_path}`` map of ``projects/*/*.jsonl`` (one scan)."""

    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        self._paths: dict[str, pathlib.Path] | None = None

    def _load(self) -> dict[str, pathlib.Path]:
        if self._paths is None:
            paths: dict[str, pathlib.Path] = {}
            try:
                pdirs = [d for d in self.root.iterdir() if d.is_dir()] if self.root.is_dir() else []
            except OSError:
                pdirs = []
            for pdir in pdirs:
                try:
                    for jf in pdir.glob("*.jsonl"):
                        paths.setdefault(jf.stem, jf)
                except OSError:
                    continue
            self._paths = paths
        return self._paths

    def find(self, sid_or_prefix: str) -> list[pathlib.Path]:
        key = sid_or_prefix.lower()
        paths = self._load()
        if is_full_session_id(key):
            hit = paths.get(key)
            return [hit] if hit else []
        return [p for stem, p in paths.items() if stem.lower().startswith(key)]


def _job_session_id(short: str, st: dict[str, Any], records: dict[str, Any], index: _TranscriptIndex) -> str:
    """Map a ``jobs/<short>`` directory to its full session ID (authoritative ``sessionId`` first)."""
    sid = st.get("sessionId")
    if is_full_session_id(sid):
        return str(sid)
    lp = st.get("linkScanPath")
    if isinstance(lp, str) and lp:
        stem = _path_tail(lp)
        stem = stem[: -len(".jsonl")] if stem.endswith(".jsonl") else stem
        if is_full_session_id(stem):
            return stem
    known = [k for k in records if k.startswith(short) and is_full_session_id(k)]
    if len(known) == 1:
        return known[0]
    found = {p.stem for p in index.find(short)}
    if len(found) == 1:
        return found.pop()
    return short


def collect_sessions(
    reg: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    include_children: bool = True,
) -> list[dict[str, Any]]:
    """Aggregate live foreground, live background, router-linked, and job-tracked sessions across all accounts."""
    h = home or resolve_home()
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])
    records: dict[str, dict[str, Any]] = {}
    index = _TranscriptIndex(shared / "projects")

    def ensure(sid: str) -> dict[str, Any]:
        if sid not in records:
            records[sid] = new_session_record(sid)
        return records[sid]

    def seen(rec: dict[str, Any], aname: str) -> None:
        if aname not in rec["accounts_seen"]:
            rec["accounts_seen"].append(aname)

    roster_rows: list[tuple[str, str, dict[str, Any]]] = []
    sess_rows: list[tuple[str, dict[str, Any]]] = []
    job_rows: list[tuple[str, pathlib.Path, dict[str, Any], float]] = []

    for acc in reg.get("accounts", []):
        aname = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])

        roster_p = cdir / "daemon/roster.json"
        if roster_p.is_file():
            try:
                roster = json.loads(roster_p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                roster = None
            workers = roster.get("workers") if isinstance(roster, dict) else None
            if isinstance(workers, dict):
                items: Iterable[tuple[Any, Any]] = workers.items()
            elif isinstance(workers, list):
                items = ((w.get("short") or w.get("sessionId") or "", w) for w in workers if isinstance(w, dict))
            else:
                items = ()
            for short, w in items:
                if isinstance(w, dict) and (w.get("sessionId") or short):
                    roster_rows.append((aname, str(short), w))

        sdir = cdir / "sessions"
        if sdir.is_dir():
            for jf in sorted(sdir.glob("*.json")):
                try:
                    s = json.loads(jf.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(s, dict) and isinstance(s.get("sessionId"), str) and s["sessionId"]:
                    sess_rows.append((aname, s))

        jdir = cdir / "jobs"
        try:
            job_dirs = list(jdir.iterdir()) if jdir.is_dir() else []
        except OSError:
            job_dirs = []
        for sub in job_dirs:
            sf = sub / "state.json"
            try:
                if not sub.is_dir() or not sf.is_file():
                    continue
                st = json.loads(sf.read_text(encoding="utf-8"))
                mtime = sf.stat().st_mtime
            except (OSError, ValueError):
                continue
            if isinstance(st, dict):
                job_rows.append((aname, sub, st, mtime))

    # Avoid a process table scan on idle machines.
    procs = process_table() if not IS_WINDOWS and (sess_rows or roster_rows) else []
    alive = _liveness_probe(procs)

    # Batched start-time lookup: a recorded procStart that no longer matches means the PID was recycled
    want = [w.get("pid") for _, _, w in roster_rows if w.get("procStart") and alive(w.get("pid"))]
    want += [s.get("pid") for _, s in sess_rows if s.get("procStart") and alive(s.get("pid"))]
    starts = process_start_times(want) if want else {}

    def live_pid(pid: Any, proc_start: Any) -> bool:
        if not alive(pid):
            return False
        if proc_start:
            actual = starts.get(_as_pid(pid) or 0)
            if actual and not proc_start_matches(proc_start, actual):
                return False
        return True

    # 1. Background daemon roster
    for aname, short, w in roster_rows:
        sid = w.get("sessionId") if isinstance(w.get("sessionId"), str) and w.get("sessionId") else short
        rec = ensure(sid)
        seen(rec, aname)
        wpid = w.get("pid")
        if isinstance(w.get("cwd"), str) and w.get("cwd"):
            rec["cwd"] = w["cwd"]
        ts = _ms_to_s(w.get("startedAt"))
        if live_pid(wpid, w.get("procStart")):
            rec["bg_live"] = True
            rec["bg_account"] = aname
            rec["bg_accounts"].add(aname)
            p = _as_pid(wpid)
            if p is not None:
                rec["bg_pids"][aname] = p
                if w.get("procStart"):
                    rec["proc_starts"][p] = str(w["procStart"])
            rec["account"] = aname
            rec["mode"] = "BG-LIVE"
            rec["pid"] = p
            rec["updated_at"] = max(rec["updated_at"], ts)
        elif rec["mode"] == "RECENT":
            rec["mode"] = "BG-STOPPED"
            rec["account"] = rec["account"] or aname
            rec["updated_at"] = max(rec["updated_at"], ts)

    # 2. Active sessions/<pid>.json descriptors
    for aname, s in sess_rows:
        rec = ensure(s["sessionId"])
        seen(rec, aname)
        spid = s.get("pid")
        if isinstance(s.get("cwd"), str) and s.get("cwd"):
            rec["cwd"] = s["cwd"]
        if isinstance(s.get("name"), str) and s.get("name"):
            rec["name"] = s["name"]
        ts = _ms_to_s(s.get("updatedAt") or s.get("startedAt"))
        if not live_pid(spid, s.get("procStart")):
            continue
        if isinstance(s.get("status"), str):
            rec["activity"] = s["status"]
        if aname not in rec["bg_accounts"]:
            rec["fg_live"] = True
            rec["fg_accounts"].add(aname)
            p = _as_pid(spid)
            if p is not None:
                rec["fg_pids"].setdefault(aname, [])
                if p not in rec["fg_pids"][aname]:
                    rec["fg_pids"][aname].append(p)
                if s.get("procStart"):
                    rec["proc_starts"][p] = str(s["procStart"])
            if not rec["bg_live"]:
                rec["mode"] = "FG-LIVE"
                rec["account"] = aname
                rec["pid"] = p
        rec["updated_at"] = max(rec["updated_at"], ts)

    # 3. jobs/<short>/state.json: oldest first so the newest job describes a stopped session, while a
    #    live session only takes status/in-flight data from the job its worker currently runs.
    respawn_from_live: set[str] = set()
    for aname, sub, st, mtime in sorted(job_rows, key=lambda r: r[3]):
        sid = _job_session_id(sub.name, st, records, index)
        rec = ensure(sid)
        seen(rec, aname)
        rec["job_accounts"].add(aname)
        live_here = aname in rec["bg_accounts"]
        is_live = bool(rec["bg_live"] or rec["fg_live"])
        state = st.get("state") if isinstance(st.get("state"), str) else ""
        detail = st.get("detail") if isinstance(st.get("detail"), str) else ""

        if live_here or not is_live:
            rec["status"] = state or rec["status"]
            rec["detail"] = detail
            if not is_live:
                rec["account"] = aname
                if rec["mode"] == "RECENT":
                    rec["mode"] = "BG-STOPPED"
        if live_here and state.lower() not in TERMINAL_JOB_STATES:
            inf = st.get("inFlight")
            try:
                rec["in_flight"] = int((inf.get("tasks") if isinstance(inf, dict) else 0) or 0)
            except (TypeError, ValueError):
                rec["in_flight"] = 0
            fan = st.get("fan") if isinstance(st.get("fan"), list) else []
            rec["in_flight_shells"] = [
                str(f.get("label", ""))[:100]
                for f in fan
                if isinstance(f, dict) and f.get("kind") == "shell" and not f.get("doneAt")
            ]
        flags = st.get("respawnFlags")
        if isinstance(flags, list) and flags and (live_here or sid not in respawn_from_live):
            rec["respawn_flags"] = [str(x) for x in flags if isinstance(x, (str, int, float))]
            if live_here:
                respawn_from_live.add(sid)
        rec["updated_at"] = max(rec["updated_at"], mtime)
        if not rec["cwd"]:
            rec["cwd"] = _infer_cwd_from_job_dir(sub, st)

    # 4. Inspect active child shells/monitors on all live Claude PIDs with one process snapshot
    if include_children:
        live_pids: set[int] = set()
        for rec in records.values():
            if not (rec["bg_live"] or rec["fg_live"]):
                continue
            for p in rec["bg_pids"].values():
                if isinstance(p, int) and p != os.getpid():
                    live_pids.add(p)
            for plist in rec["fg_pids"].values():
                for p in plist:
                    if isinstance(p, int) and p != os.getpid():
                        live_pids.add(p)
        table = procs if procs else (process_table() if live_pids else [])
        children_by_pid = detect_session_children(live_pids, procs=table)
        for rec in records.values():
            if not (rec["bg_live"] or rec["fg_live"]):
                continue
            sess_pids: list[int] = list(rec["bg_pids"].values())
            for plist in rec["fg_pids"].values():
                sess_pids.extend(plist)
            if not table and any(p in live_pids for p in sess_pids):
                # Could not list processes: in-flight commands are unknown, never "none"
                rec["children_unknown"] = True
            found_children: list[dict[str, Any]] = []
            seen_cpids: set[int] = set()
            for p in sess_pids:
                for ch in children_by_pid.get(p, []):
                    if ch["pid"] not in seen_cpids:
                        seen_cpids.add(ch["pid"])
                        found_children.append(ch)
            if found_children:
                rec["live_children"] = found_children
                rec["live_shells"] = sum(1 for c in found_children if c["kind"] == "shell")
                rec["live_monitors"] = sum(1 for c in found_children if c["kind"] == "monitor")
                rec["in_flight"] = max(int(rec["in_flight"] or 0), len(found_children))
                if not rec["in_flight_shells"]:
                    rec["in_flight_shells"] = [c["summary"] for c in found_children]

    # 5. Merge live local auth-router state: a session is routed only if an ALIVE slot matches it
    router_snap = query_router_routes(h)
    if router_snap:
        s_routes = router_snap.get("session_routes") or {}
        if not isinstance(s_routes, dict):
            s_routes = {}
        slots = router_snap.get("slots") or {}
        alive_slots = [sl for sl in slots.values() if isinstance(sl, dict) and sl.get("alive")] if isinstance(slots, dict) else []

        slot_by_sid: dict[str, dict[str, Any]] = {}
        slot_by_pid: dict[int, dict[str, Any]] = {}
        for sl in alive_slots:
            sl_pid = _as_pid(sl.get("pid"))
            if sl_pid is not None:
                slot_by_pid[sl_pid] = sl
            for sl_sid in sl.get("session_ids") or []:
                if isinstance(sl_sid, str):
                    slot_by_sid[sl_sid] = sl
            if isinstance(sl.get("session_id"), str) and sl.get("session_id"):
                slot_by_sid[sl["session_id"]] = sl

        for sid, rec in records.items():
            if not (rec["bg_live"] or rec["fg_live"]):
                continue
            matched_slot: dict[str, Any] | None = None
            cand_pids: list[int] = list(rec["bg_pids"].values())
            for plist in rec["fg_pids"].values():
                cand_pids.extend(plist)
            for p in cand_pids:
                if p in slot_by_pid:
                    matched_slot = slot_by_pid[p]
                    break
            if matched_slot is None:
                matched_slot = slot_by_sid.get(sid)
            if matched_slot is None:
                continue
            rec["routed"] = True
            rec["route_slot"] = matched_slot.get("slot")
            rec["initial_account"] = matched_slot.get("initial_account") or rec["account"]
            rec["routed_account"] = s_routes.get(sid) or matched_slot.get("active_account") or rec["initial_account"]
            try:
                rec["route_requests"] = int(matched_slot.get("requests") or 0)
            except (TypeError, ValueError):
                rec["route_requests"] = 0
            rec["route_swaps"] = list(matched_slot.get("swaps") or [])
            rec["pooled"] = bool(matched_slot.get("pooled"))
            rec["pool_accounts"] = matched_slot.get("pool_accounts")

    # 6. Enrich missing cwds from shared projects, plus task & scratchpad counts
    for sid, rec in records.items():
        if not rec["cwd"] and len(sid) >= 8:
            for jf in index.find(sid if is_full_session_id(sid) else sid[:8]):
                rec["cwd"] = infer_cwd_from_transcript(jf) or ""
                if rec["cwd"]:
                    break
        rec["tasks"] = task_summary(shared, sid)
        s_cnt, l_cnt = scratchpad_counts(tmpdir, sid, rec["cwd"])
        rec["scratch_shared"] = s_cnt
        rec["scratch_legacy"] = l_cnt

    out = list(records.values())
    out.sort(key=lambda r: (r["bg_live"] or r["fg_live"], r["updated_at"]), reverse=True)
    return out


def _real_path(p: str) -> str:
    try:
        return os.path.normcase(os.path.realpath(p))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(p))


def _is_within(child: str, parent: str) -> bool:
    try:
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # different drives on Windows
        return False


def cwd_relation(session_cwd: str | None, cur_cwd: str | None, *, home: pathlib.Path | None = None) -> int | None:
    """How a session's directory relates to the current one (realpaths, case-insensitive on Windows).

    ``0`` same directory, ``1`` session runs below the current directory, ``2`` the current
    directory is inside the session's directory, ``None`` unrelated. The home directory and
    filesystem roots only ever match exactly (they contain every project).
    """
    if not session_cwd or not cur_cwd:
        return None
    a, b = _real_path(session_cwd), _real_path(cur_cwd)
    if a == b:
        return 0
    try:
        broad = {_real_path(str(home or resolve_home())), _real_path(os.path.abspath(os.sep))}
    except (OSError, RuntimeError):
        broad = set()
    if os.path.dirname(a) == a or os.path.dirname(b) == b:
        return None
    if b not in broad and _is_within(a, b):
        return 1
    if a not in broad and _is_within(b, a):
        return 2
    return None


def find_recent_transcripts(
    reg: dict[str, Any],
    *,
    limit: int = 12,
    cwd_filter: str | None = None,
) -> list[dict[str, Any]]:
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])
    proj_root = shared / "projects"
    if not proj_root.is_dir():
        return []

    files: list[tuple[float, pathlib.Path]] = []
    target_names: set[str] | None = None
    target_cwds: list[str] = []
    if cwd_filter:
        target_cwds = [cwd_filter, os.path.realpath(cwd_filter)]
        target_names = {sanitize_cwd(c).lower() for c in target_cwds}
    try:
        proj_dirs = list(proj_root.iterdir())
    except OSError:
        proj_dirs = []
    for pdir in proj_dirs:
        if (
            target_names is not None
            and pdir.name.lower() not in target_names
            and not any(project_dir_matches(pdir.name, c) for c in target_cwds)  # long (hashed) names
        ):
            continue
        if not pdir.is_dir():
            continue
        for jf in pdir.glob("*.jsonl"):
            try:
                files.append((jf.stat().st_mtime, jf))
            except OSError:
                continue

    files.sort(key=lambda x: x[0], reverse=True)
    results: list[dict[str, Any]] = []
    for mtime, jf in files[:limit]:
        sid = jf.stem
        cwd = infer_cwd_from_transcript(jf) or ""
        s_cnt, l_cnt = scratchpad_counts(tmpdir, sid, cwd)
        results.append(
            new_session_record(
                sid,
                mode="TRANSCRIPT",
                cwd=cwd,
                status="idle",
                updated_at=mtime,
                tasks=task_summary(shared, sid),
                scratch_shared=s_cnt,
                scratch_legacy=l_cnt,
            )
        )
    return results


def serialize_session(s: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe copy of a session record."""
    out = dict(s)
    out["bg_accounts"] = sorted(s.get("bg_accounts") or [])
    out["fg_accounts"] = sorted(s.get("fg_accounts") or [])
    out["job_accounts"] = sorted(s.get("job_accounts") or [])
    out["proc_starts"] = {str(k): v for k, v in (s.get("proc_starts") or {}).items()}
    return out
