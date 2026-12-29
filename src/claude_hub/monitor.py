"""One read model for the morning report, the interactive monitor and scripts."""

from __future__ import annotations

import json
import re
import shutil
import sys
import textwrap
import time

from .admission import decide, evaluate
from .compat import console_keys
from .config import load_registry
from .ledger import database
from .models import PRICING_SOURCE_URL, PRICING_VERSION, estimate_message_cost
from .paths import resolve_home
from .router import load_router_config
from .sessions import collect_sessions, is_full_session_id
from .ui import truncate_text

TABS = ("Sessions", "Accounts", "History", "Decisions")
PERIODS = {"daily": "%Y-%m-%d", "weekly": "%Y-%m-%d", "monthly": "%Y-%m", "yearly": "%Y"}
PRICING = PRICING_SOURCE_URL
TOKENS = ("input", "output", "creation", "reads")


def history(home, period, group):
    if group not in ("account", "session", "project", "model"):
        raise ValueError("Invalid group")
    modifier = ",'-6 days','weekday 1'" if period == "weekly" else ""
    with database(home, write=False) as db:
        coverage = list(db.execute("SELECT min(at),max(at) FROM messages").fetchone())
        raw_rows = db.execute(
            f"SELECT strftime('{PERIODS[period]}',at,'unixepoch'{modifier}) AS period, "
            f"{group} AS label, model, input, output, creation, reads, cache_5m, cache_1h, thinking "
            "FROM messages ORDER BY at DESC"
        ).fetchall()

    buckets: dict[tuple[str | None, str | None], dict] = {}
    for r in raw_rows:
        key = (r["period"], r["label"])
        b = buckets.setdefault(
            key,
            {
                "period": r["period"],
                "label": r["label"],
                "responses": 0,
                "input": 0,
                "output": 0,
                "creation": 0,
                "reads": 0,
                "thinking": 0,
                "unpriced": 0,
                "estimate_usd": 0.0,
                "_any_priced": False,
            },
        )
        b["responses"] += 1
        b["input"] += int(r["input"] or 0)
        b["output"] += int(r["output"] or 0)
        b["creation"] += int(r["creation"] or 0)
        b["reads"] += int(r["reads"] or 0)
        b["thinking"] += int(r["thinking"] or 0)
        usd, _ = estimate_message_cost(
            r["model"],
            input_tokens=r["input"],
            output_tokens=r["output"],
            cache_creation_tokens=r["creation"],
            cache_read_tokens=r["reads"],
            cache_5m_tokens=r["cache_5m"],
            cache_1h_tokens=r["cache_1h"],
        )
        if usd is None:
            b["unpriced"] += 1
        else:
            b["estimate_usd"] += usd
            b["_any_priced"] = True

    rows = []
    for k in sorted(buckets, key=lambda x: (x[0] or "", x[1] or ""), reverse=True):
        b = buckets[k]
        any_priced = b.pop("_any_priced")
        b["estimate_usd"] = b["estimate_usd"] if any_priced else None
        rows.append(b)
    return dict(
        coverage_utc_epoch=coverage,
        period=period,
        group=group,
        rows=rows,
        pricing=PRICING,
        pricing_version=PRICING_VERSION,
        estimate="API equivalent only (distinct from subscription charges); priced observations only",
    )


def stamp(t):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "unknown"


def report_lines(report):
    start, end = report["coverage_utc_epoch"]
    yield f"{report['period']} UTC by {report['group']} | local coverage {stamp(start)} - {stamp(end)}"
    yield "Input / output / cache write / read  |  API estimate USD (excludes unpriced)"
    for row in report["rows"]:
        counts = " / ".join(str(row[k]) if row[k] is not None else "?" for k in TOKENS)
        cost = row["estimate_usd"]
        price = f"${cost:.4f}" if cost is not None else "?"
        yield f"{row['period']} {row['label'] or '?'}  {counts}  {price}  {row['unpriced']} unpriced"


def snapshot(home, reg, model):
    config = load_router_config(home)
    capacity = decide(
        reg["accounts"],
        home,
        model=model,
        policy=config["policy"],
        threshold=config["switch_threshold"],
    )
    records = {s["session_id"]: s for s in collect_sessions(reg, home=home, include_children=False)}
    with database(home) as db:
        events = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM events WHERE outcome!='status' ORDER BY id DESC LIMIT 100"
            )
        ]
        recent = [
            dict(r)
            for r in db.execute("""SELECT * FROM events WHERE id IN
            (SELECT max(id) FROM events WHERE session IS NOT NULL AND outcome IN
            ('started','completed','failed','cancelled','status') GROUP BY session)
            ORDER BY id DESC LIMIT 50""")
        ]
        states = {
            r["session"]: dict(r)
            for r in db.execute("""SELECT * FROM events WHERE id IN
            (SELECT max(id) FROM events WHERE session IS NOT NULL AND outcome IN
            ('started','completed','failed','cancelled') GROUP BY session) ORDER BY id DESC LIMIT 100""")
        }
        models = {
            r["session"]: r["model"]
            for r in db.execute("""SELECT session,model FROM events WHERE id IN
            (SELECT max(id) FROM events WHERE model IS NOT NULL AND session IS NOT NULL GROUP BY session)
            ORDER BY id DESC LIMIT 100""")
        }
    for e in recent:
        records.setdefault(e["session"], {})
    sessions = []
    for sid, s in records.items():
        recent_event = next((e for e in recent if e["session"] == sid), {})
        last = states.get(sid, recent_event)
        live = bool(s.get("fg_live") or s.get("bg_live"))
        outcome = last.get("outcome") or s.get("status") or "unknown"
        if outcome == "status":
            outcome = "observed"
        if outcome == "started":
            outcome = "pending" if live else "unconfirmed"
        profile = last.get("account") or s.get("account")
        action = None
        if is_full_session_id(sid) and not live:
            action = f"claude-hub pool --resume {sid}"
        if last.get("reason") in ("authentication", "expired", "revoked"):
            entry = next((r for r in capacity["accounts"] if r["account"] == profile), {})
            action = (
                f"claude-hub token {profile}"
                if (last.get("auth_source") or entry.get("credential")) == "setup"
                else f"claude-hub launch {profile} --login auth login"
            )
        observed_model = models.get(sid)
        account = next((r for r in capacity["accounts"] if r["account"] == profile), None)
        capacity_note = None
        if account and observed_model:
            active = [
                dict(
                    w,
                    applies=w["state"] != "unavailable"
                    and (
                        w["scope"] in ("account", "shared")
                        or w["scope"] in re.split(r"[^a-z0-9]+", observed_model.lower())
                    ),
                )
                for w in account["windows"]
            ]
            assessment = evaluate(
                profile,
                active,
                threshold=account["threshold"],
                busy=account["pending"],
                now=time.time(),
                blocked=account["blocked"],
                retry=account["retry_until"],
            )
            if not assessment["eligible"]:
                capacity_note = assessment["reason"]
            elif assessment["usable_points"] is not None:
                capacity_note = f"{assessment['usable_points']:g}pp to ceiling"
            else:
                capacity_note = "quota uncertain"
        sessions.append(
            dict(
                session=sid,
                live=live,
                profile=profile,
                model=observed_model,
                capacity=capacity_note,
                evidence="native hook" if last else "process or job" if s else "unknown",
                serving_identity_verified=False,
                auth_source=last.get("auth_source"),
                process_profile=s.get("account"),
                last_response_profile=last.get("account") if outcome == "completed" else None,
                outcome=outcome,
                error=last.get("reason"),
                last_at=last.get("at") or s.get("updated_at"),
                project=s.get("cwd") or last.get("project"),
                action=action,
                tasks=s.get("tasks"),
                scratch_files=s.get("scratch_shared"),
                fg_pids=s.get("fg_pids"),
                bg_pids=s.get("bg_pids"),
            )
        )
    sessions.sort(key=lambda r: (r["live"], r["last_at"] or 0), reverse=True)
    return dict(sessions=sessions, capacity=capacity, events=events)


def clean(text):
    return "".join(c if c.isprintable() else " " for c in str(text))


def summary(tab, r):
    if tab == 0:
        return f"{'LIVE' if r['live'] else 'off '} {r['session'][:8]}  {r['profile'] or '?'}  {r['outcome']} {r['error'] or ''}  {r['model'] or '?'}  {r['capacity'] or ''}  {stamp(r['last_at'])}"
    if tab == 1:
        parts = []
        for w in r["windows"]:
            if not w["applies"] and w["state"] != "unavailable":
                continue
            key = {"five_hour": "5h", "seven_day": "7d"}.get(w["window"], w["window"])
            pct = f"{w['used']:g}%" if w["used"] is not None else ""
            parts.append(f"{key} {pct}{'' if w['state'] == 'fresh' else ' ' + w['state']}")
        return f"{'+' if r['eligible'] else '!'} {r['account']}  {'  '.join(parts)}  {r['reason']}"
    if tab == 2:
        return f"{r['period']} {r['label'] or '?'}  in {r['input']} out {r['output']}  cache {r['creation']}/{r['reads']}"
    return f"{stamp(r['at'])} {r['account'] or '?'} {r['outcome']}  {r['reason'] or ''}"


def dashboard(data):
    cap = data["capacity"]
    yield f"Claude Hub   /   {cap['model'] or 'model unspecified'}    Next profile  {cap['selected'] or 'none'}"
    yield "Sessions   /   profile and last observed model"
    for r in data["sessions"][:20]:
        yield summary(0, r)
        if r["action"]:
            yield "  " + r["action"]
    if not data["sessions"]:
        yield "No session observations. Enable with claude-hub observe --install"
    yield "Accounts   /   used, admission and reserve"
    for r in cap["accounts"]:
        yield summary(1, r)
    if not cap["selected"]:
        yield "Earliest known recovery  " + stamp(cap["ready_at"])
    yield "Recent activity"
    for r in data["events"][:5]:
        yield summary(3, r)


def tui(load):
    tab = index = scroll = 0
    detail = filtering = False
    query = ""
    tabs = load()
    with console_keys() as read:
        try:
            sys.stdout.write("\033[?1049h\033[?25l")
            while True:
                width, height = shutil.get_terminal_size()
                width = max(1, width - 1)
                rows = [r for r in tabs[tab] if query.lower() in str(r).lower()]
                index = max(0, min(index, len(rows) - 1))
                visible = max(1, height - 5)
                title = (
                    f"{tab + 1}/4 {TABS[tab]}   {index + 1 if rows else 0}/{len(rows)}   /{query}"
                )
                hints = ["Tab views  j/k move  Enter inspect", "/ filter  r refresh  q exit"]
                if filtering:
                    hints = ["Type to filter  Backspace deletes", "Enter apply  Esc clear"]
                if detail and rows:
                    body = []
                    for key, value in rows[index].items():
                        if value is not None:
                            body.extend(textwrap.wrap(clean(f"{key}  {value}"), width))
                    scroll = max(0, min(scroll, len(body) - visible))
                    body = body[scroll : scroll + visible]
                    hints = ["j/k scroll  Enter back", "r refresh  q exit"]
                else:
                    first = max(0, index - visible + 1)
                    body = [
                        ("> " if i == index else "  ") + summary(tab, r)
                        for i, r in enumerate(rows[first : first + visible], first)
                    ]
                    if not body:
                        body = ["No matching observations"]
                lines = [title, "-" * width, *body, *hints]
                sys.stdout.write(
                    "\033[H\033[2J"
                    + "\n".join(
                        truncate_text(clean(line), width, word_boundary=False) for line in lines
                    )
                )
                sys.stdout.flush()
                key = read()
                if filtering:
                    if key in ("\n", "\r", "\x1b"):
                        filtering = False
                        if key == "\x1b":
                            query = ""
                    elif key in ("\b", "\x7f"):
                        query = query[:-1]
                    elif key.isprintable():
                        query += key
                elif key in ("q", "\x03", ""):
                    break
                elif key in ("\n", "\r"):
                    detail = not detail and bool(rows)
                    scroll = 0
                elif key in ("j", "k"):
                    step = 1 if key == "j" else -1
                    if detail:
                        scroll += step
                    else:
                        index += step
                elif key == "r":
                    tabs = load()
                elif key == "\t" or key in "1234":
                    tab = (tab + 1) % 4 if key == "\t" else int(key) - 1
                    index, query, detail = 0, "", False
                elif key == "/":
                    filtering, query, index, detail = True, "", 0, False
        finally:
            sys.stdout.write("\033[?25h\033[?1049l")
            sys.stdout.flush()


def command(args):
    home = resolve_home()
    if args.cmd == "history":
        data = history(home, args.period, args.group)
        lines = report_lines(data)
    else:
        if args.cmd == "tui" and sys.stdout.isatty() and sys.stdin.isatty() and not args.json:
            from .tui import TUI_TABS, run_tui

            tab_arg = str(getattr(args, "tab", "overview") or "overview").lower()
            tab_idx = next((i for i, t in enumerate(TUI_TABS) if t.lower().startswith(tab_arg)), 0)
            return run_tui(
                home,
                initial_tab=tab_idx,
                initial_range=str(getattr(args, "range", "7d") or "7d"),
                refresh_interval=float(getattr(args, "interval", 5.0) or 5.0),
                model=str(getattr(args, "model", "") or ""),
                color_mode=str(getattr(args, "color", "auto") or "auto"),
                ascii_mode=True if getattr(args, "ascii", False) else None,
            )
        data = snapshot(home, load_registry(home), args.model)
        lines = dashboard(data)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        width = max(15, shutil.get_terminal_size().columns - 1)
        for line in lines:
            print(textwrap.fill(clean(line), width, subsequent_indent="  "))
    return 0
