"""Tests for terminal UI rendering, ANSI width calculation, truncation, and layout safety."""

from __future__ import annotations

from claude_hub.ui import (
    Column,
    Theme,
    display_width,
    elide_path,
    render_table,
    should_use_color,
    strip_ansi,
    truncate_text,
)


def test_display_width_ignores_ansi():
    t = Theme(color=True)
    styled = t.green_bold("● OK")
    assert strip_ansi(styled) == "● OK"
    assert display_width(styled) == 4


def test_truncate_text_respects_word_boundary():
    txt = "weekly limit · resets Dec 11 at 11pm (Europe/Berlin)"
    out = truncate_text(txt, 36)
    assert display_width(out) <= 36
    assert out.endswith("…")
    assert "(Europe/Berl" not in out


def test_elide_path_keeps_prefix_and_repo_tail():
    p = "~/FieldOfInterest/ResearchWork/LessonGraphs"
    out = elide_path(p, 30)
    assert display_width(out) <= 30
    assert out.startswith("~/…/")
    assert out.endswith("LessonGraphs")


def test_render_table_maintains_gutters_on_long_emails_and_sublines():
    t = Theme(color=False)
    cols = [Column("ACCOUNT"), Column("EMAIL"), Column("TASKS"), Column("SCRATCH", align="right"), Column("NOTE", flex=True)]
    rows = [
        (["default", "very.long.email.address@example.com", "27/34 (6 wip · 1 open)", "58", "ready"], ["weekly limit · resets Dec 11"]),
        (["work", "a@b.io", "·", "·", "ok"], []),
    ]
    lines = render_table(t, cols, rows, width=100)
    # Every column must keep at least 2 spaces between TASKS and right-aligned SCRATCH
    assert "1 open)  " in lines[2]
    assert "  58  ready" in lines[2]
    assert lines[3].startswith("  └─ ")


def test_no_color_honored(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    assert should_use_color("auto") is False
    assert should_use_color("never") is False
    assert should_use_color("always") is True


def test_empty_no_color_does_not_disable_color(monkeypatch):
    class FakeTTY:
        def isatty(self) -> bool:
            return True

    monkeypatch.delenv("CLICOLOR_FORCE", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    # CI's Windows runners have no console to enable ANSI processing on: pretend it worked.
    monkeypatch.setattr("claude_hub.compat.enable_windows_vt_mode", lambda: True)
    monkeypatch.setenv("NO_COLOR", "")
    assert should_use_color("auto", stream=FakeTTY()) is True
    monkeypatch.setenv("NO_COLOR", "1")
    assert should_use_color("auto", stream=FakeTTY()) is False


def test_truncate_ansi_keeps_styles_and_visible_width():
    from claude_hub.ui import fit_lines, truncate_ansi

    t = Theme(color=True)
    styled = t.green("resets in 2h 30m (14:00)") + " " + t.cyan_bold("[bg:1 ⚡]")
    out = truncate_ansi(styled, 12)
    assert display_width(out) == 12
    assert strip_ansi(out) == "resets in 2…"
    assert out.endswith("\x1b[0m")  # colours never bleed into the next line
    assert truncate_ansi(styled, 200) == styled
    assert truncate_ansi("plain words here", 8) == truncate_text("plain words here", 8, word_boundary=False)
    assert display_width(truncate_ansi(t.bold("日本語テキスト"), 5)) <= 5
    assert truncate_ansi(styled, 0) == ""

    lines = fit_lines([styled, "short"], 10)
    assert all(display_width(ln) <= 10 for ln in lines) and lines[1] == "short"


def test_render_table_truncates_styled_cells_to_column_width():
    t = Theme(color=True)
    cols = [Column("A", max_width=6), Column("NOTE", flex=True)]
    rows = [([t.red("abcdefghijkl"), t.dim("x" * 200)], [t.yellow("y" * 300)])]
    lines = render_table(t, cols, rows, width=60)
    assert all(display_width(ln) <= 60 for ln in lines)
    assert strip_ansi(lines[2]).startswith("abcde…  ")
