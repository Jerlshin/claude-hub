"""Cross-account session, task, plan, live child shell/monitor, router, and scratchpad discovery."""

from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any

from claude_hub.compat import pid_alive as _compat_pid_alive
from claude_hub.compat import process_table
from claude_hub.paths import (
    claude_tmp_roots,
    decode_sanitized_cwd,
    legacy_tmp_root,
    looks_absolute,
    resolve_home,
    sanitize_cwd,
    scratchpad_hash,
)
from claude_hub.router import query_router_routes

UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)

# Substrings identifying MCP servers & internal helper processes (excluded from user shell/monitor counts)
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
)

_MONITOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\blogs\s+-f\b"),
    re.compile(r"\btail\s+.*-[a-zA-Z]*[fF]\b"),
    re.compile(r"\bwhile\s+true\b"),
    re.compile(r"\bwatch\b"),
    re.compile(r"--follow\b"),
    re.compile(r"\bsleep\s+\d+.*\bdone\b"),
)

_EVAL_PAYLOAD_RE = re.compile(r"\beval\s+'(.*)'\s*(?:<\s*/dev/null|&&\s*pwd\b|$)", re.S)


def pid_alive(pid: Any) -> bool:
    """True if ``pid`` is a running, non-zombie process (cross-platform)."""
    return _compat_pid_alive(pid)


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
    if (
        any(marker in low for marker in _IGNORED_CHILD_MARKERS)
        and "shell-snapshots" not in low
        and not low.startswith(("/bin/zsh -c", "/bin/bash -c", "/bin/sh -c"))
    ):
        return True
    # Skip conhost helpers on Windows and bare `npm exec` / `uvx` MCP launchers everywhere
    if "conhost.exe" in low:
        return True
    return low.startswith(("npm exec ", "/opt/homebrew/bin/uv tool uvx ", "uv tool uvx ", "npx "))


def detect_session_children(parent_pids: set[int]) -> dict[int, list[dict[str, Any]]]:
    """Inspect active user background shells and monitors spawned by live Claude Code PIDs.

    Executes a single lightweight ``ps`` call across all PIDs.
    """
    if not parent_pids:
        return {}

    result: dict[int, list[dict[str, Any]]] = {}
    for proc in process_table():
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
                obj = json.loads(line)
                cwd = obj.get("cwd")
                if isinstance(cwd, str) and looks_absolute(cwd):
                    return cwd
    except Exception:
        pass
    # Fallback: decode project parent directory name against the real filesystem
    return decode_sanitized_cwd(jsonl_path.parent.name)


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
                    obj = json.loads(line)
                    cwd = obj.get("cwd")
                    if isinstance(cwd, str) and looks_absolute(cwd):
                        return cwd
        except Exception:
            pass
    return ""


def _ms_to_s(val: Any) -> float:
    try:
        return float(val or 0) / 1000.0
    except (TypeError, ValueError):
        return 0.0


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

    def ensure(sid: str) -> dict[str, Any]:
        if sid not in records:
            records[sid] = {
                "session_id": sid,
                "short_id": sid[:8],
                "account": None,
                "accounts_seen": [],
                "mode": "RECENT",
                "pid": None,
                "cwd": "",
                "status": "",
                "detail": "",
                "in_flight": 0,
                "in_flight_shells": [],
                "live_children": [],
                "live_shells": 0,
                "live_monitors": 0,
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
                "bg_pids": {},
                "fg_pids": {},
                "tasks": None,
                "scratch_shared": 0,
                "scratch_legacy": 0,
            }
        return records[sid]

    for acc in reg.get("accounts", []):
        aname = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])

        # 1. Background daemon roster
        roster_p = cdir / "daemon/roster.json"
        if roster_p.is_file():
            try:
                roster = json.loads(roster_p.read_text(encoding="utf-8"))
                for short, w in (roster.get("workers") or {}).items():
                    sid = w.get("sessionId") or short
                    rec = ensure(sid)
                    wpid = w.get("pid")
                    alive = pid_alive(wpid)
                    if aname not in rec["accounts_seen"]:
                        rec["accounts_seen"].append(aname)
                    rec["cwd"] = w.get("cwd") or rec["cwd"]
                    ts = _ms_to_s(w.get("startedAt"))
                    if alive:
                        rec["bg_live"] = True
                        rec["bg_account"] = aname
                        rec["bg_accounts"].add(aname)
                        if isinstance(wpid, int):
                            rec["bg_pids"][aname] = wpid
                        rec["account"] = aname
                        rec["mode"] = "BG-LIVE"
                        rec["pid"] = wpid
                        rec["updated_at"] = max(rec["updated_at"], ts)
                    elif rec["mode"] == "RECENT":
                        rec["mode"] = "BG-STOPPED"
                        rec["account"] = rec["account"] or aname
                        rec["updated_at"] = max(rec["updated_at"], ts)
            except Exception:
                pass

        # 2. Active sessions/*.json
        sdir = cdir / "sessions"
        if sdir.is_dir():
            for jf in sdir.glob("*.json"):
                try:
                    s = json.loads(jf.read_text(encoding="utf-8"))
                    sid = s.get("sessionId")
                    if not sid:
                        continue
                    rec = ensure(sid)
                    spid = s.get("pid")
                    alive = pid_alive(spid)
                    if aname not in rec["accounts_seen"]:
                        rec["accounts_seen"].append(aname)
                    rec["cwd"] = s.get("cwd") or rec["cwd"]
                    ts = _ms_to_s(s.get("startedAt"))
                    if alive:
                        if aname not in rec["bg_accounts"]:
                            rec["fg_live"] = True
                            rec["fg_accounts"].add(aname)
                            if isinstance(spid, int):
                                rec["fg_pids"].setdefault(aname, [])
                                if spid not in rec["fg_pids"][aname]:
                                    rec["fg_pids"][aname].append(spid)
                            if not rec["bg_live"]:
                                rec["mode"] = "FG-LIVE"
                                rec["account"] = aname
                                rec["pid"] = spid
                        rec["updated_at"] = max(rec["updated_at"], ts)
                except Exception:
                    pass

        # 3. jobs/<short>/state.json
        jdir = cdir / "jobs"
        try:
            job_dirs = list(jdir.iterdir()) if jdir.is_dir() else []
        except OSError:
            job_dirs = []
        if job_dirs:
            for sub in job_dirs:
                if not sub.is_dir():
                    continue
                sf = sub / "state.json"
                if not sf.is_file():
                    continue
                try:
                    st = json.loads(sf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(st, dict):
                    continue
                short = sub.name
                matched_sid = next((k for k in records if k.startswith(short)), None)
                if not matched_sid:
                    lp = st.get("linkScanPath") or ""
                    m = UUID_RE.search(lp)
                    if m:
                        matched_sid = m.group(1)
                if not matched_sid and (shared / "projects").is_dir():
                    for jf in (shared / "projects").glob(f"*/{short}*.jsonl"):
                        matched_sid = jf.stem
                        break
                sid = matched_sid or short
                try:
                    mtime = sf.stat().st_mtime
                except OSError:
                    continue
                rec = ensure(sid)
                if aname not in rec["accounts_seen"]:
                    rec["accounts_seen"].append(aname)
                if mtime >= rec["updated_at"] or rec["account"] == aname or not rec["account"]:
                    rec["account"] = rec["account"] or aname
                    rec["status"] = st.get("state") or rec["status"]
                    rec["detail"] = st.get("detail") or rec["detail"]
                    inf = st.get("inFlight") or {}
                    try:
                        rec["in_flight"] = int((inf.get("tasks") if isinstance(inf, dict) else 0) or 0)
                    except (TypeError, ValueError):
                        rec["in_flight"] = 0
                    rec["in_flight_shells"] = [
                        str(f.get("label", ""))[:100]
                        for f in (st.get("fan") or [])
                        if isinstance(f, dict) and f.get("kind") == "shell" and not f.get("doneAt")
                    ]
                    if st.get("respawnFlags"):
                        rec["respawn_flags"] = list(st["respawnFlags"])
                    rec["updated_at"] = max(rec["updated_at"], mtime)
                if not rec["cwd"]:
                    rec["cwd"] = _infer_cwd_from_job_dir(sub, st)

    # 4. Inspect active child shells/monitors on all live Claude PIDs in one `ps` call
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
        children_by_pid = detect_session_children(live_pids)
        for rec in records.values():
            if not (rec["bg_live"] or rec["fg_live"]):
                continue
            sess_pids: list[int] = list(rec["bg_pids"].values())
            for plist in rec["fg_pids"].values():
                sess_pids.extend(plist)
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

    # 5. Merge live local auth-router slot & session routing state (non-failing)
    router_snap = query_router_routes(h)
    if router_snap:
        s_routes = router_snap.get("session_routes") or {}
        slots = router_snap.get("slots") or {}
        alive_slots = [sl for sl in slots.values() if isinstance(sl, dict) and sl.get("alive")]

        # Index alive slots by session_id and by PID
        slot_by_sid: dict[str, dict[str, Any]] = {}
        slot_by_pid: dict[int, dict[str, Any]] = {}
        for sl in alive_slots:
            if sl.get("pid"):
                slot_by_pid[int(sl["pid"])] = sl
            for sl_sid in sl.get("session_ids") or []:
                slot_by_sid[sl_sid] = sl
            if sl.get("session_id"):
                slot_by_sid[sl["session_id"]] = sl

        for sid, rec in records.items():
            matched_slot = slot_by_sid.get(sid)
            if not matched_slot and (rec["bg_live"] or rec["fg_live"]):
                cand_pids: list[int] = list(rec["bg_pids"].values())
                for plist in rec["fg_pids"].values():
                    cand_pids.extend(plist)
                for p in cand_pids:
                    if p in slot_by_pid:
                        matched_slot = slot_by_pid[p]
                        break
            if matched_slot:
                rec["routed"] = True
                rec["route_slot"] = matched_slot.get("slot")
                rec["initial_account"] = matched_slot.get("initial_account") or rec["account"]
                rec["routed_account"] = s_routes.get(sid) or matched_slot.get("active_account") or rec["initial_account"]
                rec["route_requests"] = int(matched_slot.get("requests") or 0)
                rec["route_swaps"] = list(matched_slot.get("swaps") or [])
                rec["pooled"] = bool(matched_slot.get("pooled"))
                rec["pool_accounts"] = matched_slot.get("pool_accounts")
            elif sid in s_routes and (rec["bg_live"] or rec["fg_live"]):
                rec["routed"] = True
                rec["initial_account"] = rec["account"]
                rec["routed_account"] = s_routes[sid]

    # 6. Enrich missing cwds from shared projects, plus task & scratchpad counts
    proj_root = shared / "projects"
    for sid, rec in records.items():
        if not rec["cwd"] and len(sid) >= 8 and proj_root.is_dir():
            for jf in proj_root.glob(f"*/{sid[:8]}*.jsonl"):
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
    target_dir_name = sanitize_cwd(cwd_filter) if cwd_filter else None
    try:
        proj_dirs = list(proj_root.iterdir())
    except OSError:
        proj_dirs = []
    for pdir in proj_dirs:
        if not pdir.is_dir():
            continue
        if target_dir_name and pdir.name.lower() != target_dir_name.lower():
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
            {
                "session_id": sid,
                "short_id": sid[:8],
                "account": None,
                "accounts_seen": [],
                "mode": "TRANSCRIPT",
                "pid": None,
                "cwd": cwd,
                "status": "idle",
                "detail": "",
                "in_flight": 0,
                "in_flight_shells": [],
                "live_children": [],
                "live_shells": 0,
                "live_monitors": 0,
                "routed": False,
                "route_slot": None,
                "initial_account": None,
                "routed_account": None,
                "route_requests": 0,
                "route_swaps": [],
                "pooled": False,
                "pool_accounts": None,
                "respawn_flags": [],
                "updated_at": mtime,
                "bg_live": False,
                "fg_live": False,
                "bg_account": None,
                "bg_accounts": set(),
                "fg_accounts": set(),
                "bg_pids": {},
                "fg_pids": {},
                "tasks": task_summary(shared, sid),
                "scratch_shared": s_cnt,
                "scratch_legacy": l_cnt,
            }
        )
    return results


def serialize_session(s: dict[str, Any]) -> dict[str, Any]:
    """Return a JSON-safe copy of a session record."""
    out = dict(s)
    out["bg_accounts"] = sorted(s.get("bg_accounts") or [])
    out["fg_accounts"] = sorted(s.get("fg_accounts") or [])
    return out
