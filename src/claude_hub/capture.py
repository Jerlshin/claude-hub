"""Native Claude Code observations. Hooks are observational and never continue a turn."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .admission import observe
from .auth import token_fingerprint
from .config import account_map, load_registry
from .ledger import database, event, record_message, upsert_window
from .models import sanitize_model_id
from .paths import locked, machine_id, resolve_home
from .sessions import is_full_session_id
from .statusline import _read_json, _write_settings, statusline_command
from .usage import AccountUsage, record_usage_history, update_usage_cache

HOOKS = {
    "UserPromptSubmit": "started",
    "Stop": "completed",
    "StopFailure": "failed",
    "Interrupt": "cancelled",
}
FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def install(reg, home, remove):
    command = statusline_command(home).removesuffix("statusline") + "observe"
    entry = {"hooks": [{"type": "command", "command": command, "timeout": 5}]}
    for a in reg["accounts"]:
        path = Path(a["config_dir"]) / "settings.json"
        with locked(path):
            doc = _read_json(path) if path.exists() else {}
            if not isinstance(doc, dict) or not isinstance(doc.get("hooks", {}), dict):
                raise ValueError(f"Invalid hook settings for {a['name']}")
            hooks = doc.setdefault("hooks", {})
            for kind in HOOKS:
                entries = hooks.get(kind, [])
                if not isinstance(entries, list):
                    raise ValueError(f"Invalid {kind} hooks for {a['name']}")
                if remove:
                    if entry in entries:
                        entries.remove(entry)
                        if not entries:
                            del hooks[kind]
                elif entry not in entries:
                    hooks[kind] = [*entries, entry]
            if not hooks:
                doc.pop("hooks", None)
            changed = doc != _read_json(path) and (path.exists() or not remove)
            if changed:
                _write_settings(path, doc)
        print(a["name"], ("removed" if remove else "installed") if changed else "unchanged")


def failure(data):
    error = data.get("error")
    text = str(data.get("error_details", "")).lower()
    if error == "authentication_failed":
        return (
            "revoked" if "revoked" in text else "expired" if "expired" in text else "authentication"
        )
    if error == "rate_limit":
        return "rate limit (scope unconfirmed)"
    if "overload" in text or "529" in text:
        return "overload"
    if any(w in text for w in ("network", "connection", "timeout", "offline")):
        return "network"
    if error in (
        "billing_error",
        "account_on_hold",
        "invalid_request",
        "model_not_found",
        "server_error",
        "max_output_tokens",
        "oauth_org_not_allowed",
    ):
        return error
    return "unknown failure"


def model_id(value):
    return sanitize_model_id(value)


def _opt_nonneg_int(val):
    return val if type(val) is int and 0 <= val < 10**12 else None


def ingest(db, path, session, account, project, now, start, *, machine=None):
    """Read only appended complete lines inside a monitored turn. Skip inherited fork history."""
    cursor = db.execute("SELECT * FROM offsets WHERE session=?", (session,)).fetchone()
    size = path.stat().st_size if path.is_file() else 0
    if start:
        db.execute(
            "INSERT OR REPLACE INTO offsets(session, pos, at, account) VALUES(?,?,?,?)",
            (session, size, now, account),
        )
        return None
    if not cursor or cursor["account"] != account or size <= cursor["pos"]:
        return None
    model = None
    with path.open("rb") as stream:
        stream.seek(max(cursor["pos"], size - 8 * 1024 * 1024))
        if stream.tell() != cursor["pos"]:
            stream.readline(size - stream.tell())
        pos = stream.tell()
        while pos < size:
            line = stream.readline(size - pos)
            if not line.endswith(b"\n"):
                break
            pos = stream.tell()
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if (
                not isinstance(item, dict)
                or item.get("type") != "assistant"
                or item.get("sessionId") != session
            ):
                continue
            msg = item.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                continue
            key = msg.get("id") or item.get("requestId")
            if not key or not isinstance(key, str):
                continue
            model = model_id(msg.get("model"))
            usage_obj = msg["usage"]
            counts = [_opt_nonneg_int(usage_obj.get(k)) for k in FIELDS]
            cc_detail = usage_obj.get("cache_creation")
            c5 = _opt_nonneg_int(cc_detail.get("ephemeral_5m_input_tokens")) if isinstance(cc_detail, dict) else None
            c1 = _opt_nonneg_int(cc_detail.get("ephemeral_1h_input_tokens")) if isinstance(cc_detail, dict) else None
            out_detail = usage_obj.get("output_tokens_details")
            thinking_tok = _opt_nonneg_int(out_detail.get("thinking_tokens")) if isinstance(out_detail, dict) else None
            record_message(
                db,
                message_id=key,
                account=account,
                model=model,
                session=session,
                project=project,
                input_tokens=counts[0],
                output_tokens=counts[1],
                cache_creation_tokens=counts[2],
                cache_read_tokens=counts[3],
                cache_5m_tokens=c5,
                cache_1h_tokens=c1,
                thinking_tokens=thinking_tok,
                machine=machine,
                source="transcript",
                now=now,
            )
        db.execute("UPDATE offsets SET pos=? WHERE session=?", (pos, session))
    return model


def capture(payload, *, status=False):
    home = resolve_home()
    reg = load_registry(home)
    sid = payload.get("session_id")
    name = os.getenv("CLAUDE_ACCOUNT_PROFILE")
    acc = account_map(reg).get(name)
    if (
        not acc
        or not is_full_session_id(sid)
        or os.getenv("CLAUDE_HUB_PROBING")
        or os.getenv("CLAUDE_HUB_SLOT")
        or os.getenv("ANTHROPIC_BASE_URL")
    ):
        return
    path = Path(acc["config_dir"])
    if Path(os.getenv("CLAUDE_CONFIG_DIR") or home / ".claude").resolve() != path.resolve():
        return
    source = os.getenv("CLAUDE_HUB_AUTH_SOURCE")
    if source not in (None, "setup", "login"):
        return
    kind = "status" if status else HOOKS.get(payload.get("hook_event_name"))
    if not kind:
        return
    now = time.time()
    limits = payload.get("rate_limits")
    model = model_id(payload.get("model"))
    project = payload.get("cwd")
    if not isinstance(project, str):
        project = None
    transcript = Path(payload.get("transcript_path") or "").resolve()
    legacy = None
    mid = machine_id(home)
    with database(home, write=True) as db:
        generation = "" if source == "login" else token_fingerprint(path)
        current = source != "setup" or bool(
            generation and os.getenv("CLAUDE_HUB_SETUP_FP") == generation
        )
        # Keep evidence of the turn even when its credential has since changed.
        auth_source = source or ("setup" if generation else "login")
        if current and generation:
            db.execute(
                "DELETE FROM windows WHERE account=? AND generation NOT IN ('',?)",
                (name, generation),
            )
        if current and isinstance(limits, dict) and status:
            observe(db, name, generation, limits, now)
            values = {}
            for r in db.execute(
                "SELECT * FROM windows WHERE account=? AND generation=?", (name, generation)
            ):
                if r["name"] in ("five_hour", "seven_day"):
                    values[r["name"] + "_pct"] = r["pct"]
                    values[r["name"] + "_reset"] = r["resets"]
            if values:
                legacy = AccountUsage(
                    account=name,
                    status="LIMITED"
                    if any((v or 0) >= 100 for k, v in values.items() if k.endswith("_pct"))
                    else "OK",
                    source="native statusline",
                    checked_at=now,
                    token_fp=generation,
                    **values,
                )
        if transcript.name == sid + ".jsonl" and transcript.is_relative_to(
            (Path(reg["shared_dir"]) / "projects").resolve()
        ):
            model = ingest(db, transcript, sid, name, project, now, kind == "started", machine=mid) or model
        if kind != "status" or model:
            reason = failure(payload) if kind == "failed" else None
            if kind == "failed" and reason in ("expired", "revoked", "authentication") and current:
                upsert_window(
                    db,
                    account=name,
                    name="auth",
                    generation=generation,
                    pct=100,
                    resets=None,
                    seen=now,
                    source="native authentication",
                    delta=0,
                    unavailable=False,
                    status="rejected",
                    machine=mid,
                )
            if reason in ("expired", "revoked", "authentication") and not current:
                reason += " (earlier or unverified credential)"
            if kind == "completed" and current:
                db.execute(
                    "DELETE FROM windows WHERE account=? AND name='auth' AND generation=?",
                    (name, generation),
                )
            if kind in ("completed", "failed", "cancelled"):
                db.execute("DELETE FROM offsets WHERE session=?", (sid,))
            event(
                db,
                kind,
                account=name,
                session=sid,
                model=model,
                project=project,
                reason=reason,
                auth_source=auth_source,
                machine=mid,
                now=now,
            )
    if legacy:
        update_usage_cache({name: legacy.to_dict()}, home=home)
        record_usage_history([legacy], home=home)
