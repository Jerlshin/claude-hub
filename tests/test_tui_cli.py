"""Comprehensive tests for the v1.0.0 6-tab TUI, visualization charts, and new CLI commands."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time

import pytest

from claude_hub.cli import main
from claude_hub.compat import IS_WINDOWS
from claude_hub.ledger import database, event, record_message, record_switch_event, upsert_window
from claude_hub.tui import TUI_TABS, TuiState, handle_key, load_tui_data, render_frame
from claude_hub.ui import Theme, display_width, horizontal_bar_chart, strip_ansi, vertical_bar_chart


def _seed_rich_activity(home):
    now = time.time()
    with database(home, write=True) as db:
        upsert_window(db, account="default", name="five_hour", generation="g1", pct=42.0, resets=now + 7200, seen=now, source="test", burn_rate=8.5)
        upsert_window(db, account="default", name="seven_day", generation="g1", pct=35.0, resets=now + 2 * 86400, seen=now, source="test", burn_rate=0.6)
        upsert_window(db, account="work", name="five_hour", generation="g1", pct=15.0, resets=now + 10000, seen=now, source="test", burn_rate=3.0)
        upsert_window(db, account="work", name="seven_day", generation="g1", pct=20.0, resets=now + 5 * 86400, seen=now, source="test")
        upsert_window(db, account="work", name="seven_day_fable", generation="g1", pct=12.0, resets=now + 5 * 86400, seen=now, source="test")
        record_message(
            db,
            message_id="msg-tui-1",
            account="default",
            model="claude-opus-5-6",
            session="11111111-2222-3333-4444-555555555555",
            project="claude-hub",
            input_tokens=1500,
            output_tokens=600,
            cache_creation_tokens=2000,
            cache_read_tokens=18000,
            cache_5m_tokens=500,
            cache_1h_tokens=1500,
            thinking_tokens=450,
            now=now - 300,
        )
        record_message(
            db,
            message_id="msg-tui-2",
            account="work",
            model="claude-fable-5-2",
            session="11111111-2222-3333-4444-555555555555",
            project="claude-hub",
            input_tokens=800,
            output_tokens=400,
            cache_creation_tokens=1000,
            cache_read_tokens=9000,
            now=now - 60,
        )
        event(
            db,
            "response",
            account="default",
            model="claude-opus-5-6",
            session="11111111-2222-3333-4444-555555555555",
            first_ms=280.0,
            total_ms=1900.0,
            output_tok_s=55.0,
            thinking_continuity="verbatim",
            now=now - 300,
        )
        record_switch_event(
            db,
            from_account="default",
            to_account="work",
            session="11111111-2222-3333-4444-555555555555",
            model="claude-opus-5-6",
            trigger="proactive",
            reason="5h approaching dynamic ceiling",
            policy="smart",
            recovery_ms=42.0,
            thinking_continuity="verbatim",
            at=now - 120,
        )


def test_charts_unicode_and_ascii():
    labels = ["12-23", "12-24", "12-25", "12-26", "12-27"]
    values = [12000.0, 45000.0, 28000.0, 91000.0, 64000.0]

    t_uni = Theme(color=True, ascii_mode=False)
    lines_u = vertical_bar_chart(t_uni, labels, values, height=6, width=54)
    assert len(lines_u) >= 7
    assert all(display_width(ln) <= 60 for ln in lines_u)

    t_asc = Theme(color=False, ascii_mode=True)
    lines_a = vertical_bar_chart(t_asc, labels, values, height=6, width=48)
    for ln in lines_a:
        assert "\x1b[" not in ln
        assert all(ord(c) < 128 for c in ln), f"non-ASCII char in {ln!r}"

    hbars = horizontal_bar_chart(
        t_asc,
        [("default", 70000.0, "70.0K"), ("work", 30000.0, "30.0K")],
        width=50,
    )
    assert len(hbars) == 2
    assert all(ord(c) < 128 for ln in hbars for c in ln)


@pytest.mark.parametrize("width,height", [(40, 14), (80, 24), (132, 36)])
@pytest.mark.parametrize("ascii_mode", [False, True])
def test_tui_renders_all_tabs_at_narrow_and_wide_sizes(isolated_env, width, height, ascii_mode):
    home = isolated_env["home"]
    _seed_rich_activity(home)
    data = load_tui_data(home, range_name="7d", group_by="account")

    for tab_idx in range(len(TUI_TABS)):
        st = TuiState(tab=tab_idx)
        frame = render_frame(st, data, width=width, height=height, color=not ascii_mode, ascii_mode=ascii_mode)
        assert len(frame) == height
        for ln in frame:
            assert display_width(ln) <= width, f"overflow on tab {tab_idx} ({width}x{height}): {strip_ansi(ln)!r}"
            if ascii_mode:
                assert "\x1b[" not in ln
                assert all(ord(c) < 128 for c in ln), f"non-ASCII in tab {tab_idx}: {ln!r}"


def test_tui_key_navigation_and_controls(isolated_env):
    home = isolated_env["home"]
    _seed_rich_activity(home)
    data = load_tui_data(home)
    st = TuiState()

    # Tab switching via numbers, Tab, Shift+Tab
    assert handle_key("2", st, data) == (False, False) and st.tab == 1
    assert handle_key("\t", st, data) == (False, False) and st.tab == 2
    assert handle_key("BTAB", st, data) == (False, False) and st.tab == 1

    # Row move + detail drawer + Esc
    assert handle_key("j", st, data) == (False, False) and st.index == 1
    assert handle_key("\n", st, data) == (False, False) and st.detail is True
    detail_frame = render_frame(st, data, width=90, height=24, color=False)
    assert any("DETAIL" in ln for ln in detail_frame)
    assert handle_key("\x1b", st, data) == (False, False) and st.detail is False

    # Analytics controls: range [, ], group g, metric m
    handle_key("4", st, data)
    assert st.tab == 3
    prev_range = st.range_name
    _, reload_needed = handle_key("]", st, data)
    assert reload_needed is True and st.range_name != prev_range
    prev_group = st.group_by
    _, reload_needed = handle_key("g", st, data)
    assert reload_needed is True and st.group_by != prev_group
    prev_metric = st.metric
    handle_key("m", st, data)
    assert st.metric != prev_metric

    # Filter typing + clear
    handle_key("/", st, data)
    assert st.filtering is True
    for ch in "work":
        handle_key(ch, st, data)
    assert st.query == "work"
    handle_key("\r", st, data)
    assert st.filtering is False
    handle_key("\x1b", st, data)
    assert st.query == ""

    # Help overlay, pause, refresh interval, quit
    handle_key("?", st, data)
    assert st.help_overlay is True
    help_frame = render_frame(st, data, width=90, height=24, color=False)
    assert any("KEYBOARD SHORTCUTS" in ln for ln in help_frame)
    handle_key("?", st, data)
    handle_key(" ", st, data)
    assert st.paused is True
    handle_key("+", st, data)
    assert st.refresh_interval == 7.0
    handle_key("-", st, data)
    assert st.refresh_interval == 5.0
    assert handle_key("q", st, data) == (True, False)


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX PTY test")
def test_tui_runs_cleanly_in_real_pty(isolated_env):
    import pty
    import select

    home = isolated_env["home"]
    _seed_rich_activity(home)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_", "ANTHROPIC_"))}
    env.update(
        HOME=str(home),
        CLAUDE_HUB_HOME=str(home),
        CLAUDE_HUB_BIN_DIR=str(isolated_env["bin_dir"]),
        CLAUDE_HUB_NO_KEYCHAIN="1",
        CLAUDE_HUB_NO_NOTIFY="1",
        CLAUDE_HUB_NO_AUTO_SYNC="1",
        TERM="xterm-256color",
    )
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "claude_hub", "tui", "--ascii", "--interval", "10"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            close_fds=True,
        )
        os.close(slave)
        chunks = b""
        deadline = time.monotonic() + 8.0
        sent_keys = False
        while time.monotonic() < deadline:
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                try:
                    data = os.read(master, 4096)
                    if not data:
                        break
                    chunks += data
                except OSError:
                    break
            if not sent_keys and b"claude-hub" in chunks:
                os.write(master, b"24q")  # visit Accounts, Analytics, then quit
                sent_keys = True
            if proc.poll() is not None:
                break
        rc = proc.wait(timeout=5)
        assert rc == 0, chunks.decode("utf-8", errors="replace")
        assert b"\x1b[?1049h" in chunks and b"\x1b[?1049l" in chunks
    finally:
        os.close(master)


def test_cli_v1_commands_stats_alias_config_run_sync(isolated_env, tmp_path, monkeypatch, capsys):
    home = isolated_env["home"]
    _seed_rich_activity(home)

    # 1. `run` alias with --model and --direct
    assert main(["run", "--model", "opus", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert "--model" in plan["command"] and "opus" in plan["command"]
    assert plan["env_overrides"]["CLAUDE_HUB_PROXY"] == "1"

    assert main(["run", "--direct", "--dry-run", "--json"]) == 0
    plan_d = json.loads(capsys.readouterr().out)
    assert "--direct" in plan_d["command"]
    assert plan_d["env_overrides"]["CLAUDE_HUB_PROXY"] == "0"

    # 2. `stats` JSON + pretty ASCII chart
    assert main(["stats", "--range", "7d", "--by", "model", "--json"]) == 0
    st_json = json.loads(capsys.readouterr().out)
    assert st_json["totals"]["responses"] == 2
    assert st_json["totals"]["thinking_tokens"] == 450
    assert st_json["switches"]["total"] == 1

    assert main(["stats", "--range", "7d", "--by", "account", "--ascii"]) == 0
    st_txt = capsys.readouterr().out
    assert "Usage Analytics" in st_txt and "API-equivalent" in st_txt

    # 3. `accounts --health --json`
    assert main(["accounts", "--health", "--json"]) == 0
    acc_json = json.loads(capsys.readouterr().out)
    assert all(a["auth_health"] is not None for a in acc_json["accounts"])

    # 4. `alias` CRUD
    assert main(["alias", "primary", "default"]) == 0
    _ = capsys.readouterr()
    assert main(["alias", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"primary": "default"}
    assert main(["alias", "--remove", "primary"]) == 0
    _ = capsys.readouterr()

    # 5. `config` show/set/get & `router dynamic-margin` / `circuits`
    assert main(["config", "set", "dynamic_margin", "off"]) == 0
    _ = capsys.readouterr()
    assert main(["config", "get", "dynamic_margin", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dynamic_margin"] is False
    assert main(["router", "dynamic-margin", "on"]) == 0
    _ = capsys.readouterr()
    assert main(["router", "circuits", "--json"]) == 0
    assert "circuits" in json.loads(capsys.readouterr().out)

    # 6. Encrypted cross-machine sync CLI (`sync init`, `sync push`, `sync status`, `sync backup`, `sync restore`)
    sync_dir = tmp_path / "sync-store"
    monkeypatch.setattr("sys.stdin", io.StringIO("my-secret-passphrase\n"))
    assert main(["sync", "init", str(sync_dir), "--backend", "folder", "--passphrase-stdin", "--json"]) == 0
    init_res = json.loads(capsys.readouterr().out)
    assert init_res["backend"] == "folder"

    assert main(["sync", "push", "--json"]) == 0
    push_res = json.loads(capsys.readouterr().out)
    assert push_res["pushed_ops"] > 0

    assert main(["sync", "status", "--json"]) == 0
    sst = json.loads(capsys.readouterr().out)
    assert sst["configured"] is True and sst["push_seq"] == 1

    bak_file = tmp_path / "backup.chbak"
    monkeypatch.setattr("sys.stdin", io.StringIO("bak-pass-123\n"))
    assert main(["sync", "backup", str(bak_file), "--passphrase-stdin", "--json"]) == 0
    _ = capsys.readouterr()
    assert bak_file.is_file()

    monkeypatch.setattr("sys.stdin", io.StringIO("bak-pass-123\n"))
    assert main(["sync", "restore", str(bak_file), "--passphrase-stdin", "--json"]) == 0
    _ = capsys.readouterr()

    # 7. Doctor v1.0.0 checks (ledger + auth + sync + router) all PASS
    assert main(["doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["failures"] == 0
    cats = {c["category"] for c in doc["checks"]}
    assert {"ledger", "auth", "sync", "router"} <= cats
