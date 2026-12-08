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
