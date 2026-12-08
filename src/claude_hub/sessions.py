"""Cross-account session, task, plan, and scratchpad discovery."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
from typing import Any

from claude_hub.paths import (
    decode_sanitized_cwd,
    legacy_tmp_root,
    sanitize_cwd,
    scratchpad_hash,
)

UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.I)


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Treat unreaped zombie processes ('Z' state) as exited, not alive.
    try:
        st = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "state="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).strip()
        if not st or st.startswith("Z"):
            return False
    except Exception:
        pass
    return True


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
    uid = os.getuid()
    hid = scratchpad_hash(session_id)
    shared_root = tmpdir / f"claude-{uid}"
    legacy_root = legacy_tmp_root()

    rels = [pathlib.Path("s") / hid / "scratchpad"]
    if cwd:
        rels.append(pathlib.Path(sanitize_cwd(cwd)) / session_id / "scratchpad")

    s_cnt = 0
    l_cnt = 0
    for rel in rels:
        sp = shared_root / rel
        if sp.is_dir():
            s_cnt += sum(1 for _ in sp.iterdir())
        lp = legacy_root / rel
        if lp.is_dir():
            l_cnt += sum(1 for _ in lp.iterdir())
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
                if isinstance(cwd, str) and cwd.startswith("/"):
                    return cwd
    except Exception:
        pass
    # Fallback: decode project parent directory name against the real filesystem
    return decode_sanitized_cwd(jsonl_path.parent.name)


def _infer_cwd_from_job_dir(job_dir: pathlib.Path, state: dict[str, Any]) -> str:
    for key in ("cwd", "projectPath", "workdir"):
        val = state.get(key)
        if isinstance(val, str) and val.startswith("/"):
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
                    if isinstance(cwd, str) and cwd.startswith("/"):
                        return cwd
        except Exception:
            pass
    return ""


def collect_sessions(reg: dict[str, Any]) -> list[dict[str, Any]]:
    """Aggregate live foreground, live background, and job-tracked sessions across all accounts."""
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
                    ts = (w.get("startedAt") or 0) / 1000.0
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
                    ts = (s.get("startedAt") or 0) / 1000.0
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
        if jdir.is_dir():
            for sub in jdir.iterdir():
                if not sub.is_dir():
                    continue
                sf = sub / "state.json"
                if not sf.is_file():
                    continue
                try:
                    st = json.loads(sf.read_text(encoding="utf-8"))
                except Exception:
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
                rec = ensure(sid)
                mtime = sf.stat().st_mtime
                if aname not in rec["accounts_seen"]:
                    rec["accounts_seen"].append(aname)
                if mtime >= rec["updated_at"] or rec["account"] == aname or not rec["account"]:
                    rec["account"] = rec["account"] or aname
                    rec["status"] = st.get("state") or rec["status"]
                    rec["detail"] = st.get("detail") or rec["detail"]
                    inf = st.get("inFlight") or {}
                    rec["in_flight"] = int(inf.get("tasks") or 0)
                    rec["in_flight_shells"] = [
                        str(f.get("label", ""))[:100]
                        for f in (st.get("fan") or [])
                        if f.get("kind") == "shell" and not f.get("doneAt")
                    ]
                    if st.get("respawnFlags"):
                        rec["respawn_flags"] = list(st["respawnFlags"])
                    rec["updated_at"] = max(rec["updated_at"], mtime)
                if not rec["cwd"]:
                    rec["cwd"] = _infer_cwd_from_job_dir(sub, st)

    # Enrich missing cwds from shared projects, plus task & scratchpad counts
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
    for pdir in proj_root.iterdir():
        if not pdir.is_dir():
            continue
        if target_dir_name and pdir.name != target_dir_name:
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
                "respawn_flags": [],
                "updated_at": mtime,
                "bg_live": False,
                "fg_live": False,
                "bg_account": None,
                "bg_accounts": set(),
                "fg_accounts": set(),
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
