"""Zero-dependency, terminal-width-aware ANSI & Unicode rendering primitives."""

from __future__ import annotations

import os
import re
import shutil
import sys
import unicodedata
from dataclasses import dataclass

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def should_use_color(mode: str = "auto", stream: object | None = None) -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    if os.environ.get("NO_COLOR"):  # no-color.org: only a non-empty value disables colour
        return False
    if os.environ.get("CLICOLOR_FORCE", "0") not in ("", "0"):
        return True
    if os.environ.get("TERM", "") == "dumb":
        return False
    target = stream if stream is not None else sys.stdout
    isatty = getattr(target, "isatty", None)
    try:
        tty = bool(isatty and isatty())
    except (ValueError, OSError):  # closed/detached stream
        return False
    if tty and os.name == "nt":
        # Legacy Windows consoles need virtual-terminal processing enabled for ANSI colors.
        from claude_hub.compat import enable_windows_vt_mode

        return enable_windows_vt_mode()
    return tty


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def display_width(text: str) -> int:
    """Calculate terminal column width of a string (ignoring ANSI escape codes)."""
    plain = strip_ansi(text)
    width = 0
    for ch in plain:
        if unicodedata.combining(ch):
            continue
        ea = unicodedata.east_asian_width(ch)
        width += 2 if ea in ("W", "F") else 1
    return width


def truncate_text(text: str, max_width: int, *, word_boundary: bool = True) -> str:
    """Truncate plain text cleanly to ``max_width`` columns with a single ``…`` ellipsis."""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width == 1:
        return "…"

    limit = max_width - 1
    out: list[str] = []
    cur = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if cur + w > limit:
            break
        out.append(ch)
        cur += w
    candidate = "".join(out).rstrip()

    if word_boundary and " " in candidate:
        trimmed = candidate.rsplit(" ", 1)[0].rstrip(" ·-,;:")
        if display_width(trimmed) >= max(4, limit // 2):
            candidate = trimmed

    return candidate.rstrip(" ·-,;:") + "…"


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def truncate_ansi(text: str, max_width: int, *, ellipsis: str = "…") -> str:
    """Cut a possibly ANSI-styled string to ``max_width`` visible columns.

    Escape sequences are copied through untouched (they take no width); when anything is cut an
    ``ellipsis`` is appended and, if the text was styled, a final reset so colours never bleed.
    """
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if "\x1b[" not in text:
        return truncate_text(text, max_width, word_boundary=False)
    limit = max(0, max_width - display_width(ellipsis))
    out: list[str] = []
    cur = 0
    pos = 0
    while pos < len(text):
        m = ANSI_RE.match(text, pos)
        if m:
            out.append(m.group(0))
            pos = m.end()
            continue
        w = _char_width(text[pos])
        if cur + w > limit:
            break
        out.append(text[pos])
        cur += w
        pos += 1
    return "".join(out) + ellipsis + "\x1b[0m"


def fit_lines(lines: list[str], max_width: int) -> list[str]:
    """Truncate every (possibly styled) line to ``max_width`` visible columns."""
    return [truncate_ansi(ln, max_width) if display_width(ln) > max_width else ln for ln in lines]


def elide_path(path_str: str, max_width: int) -> str:
    """Shorten a filesystem path from the middle so ~/... and the repo tail stay visible."""
    if not path_str or display_width(path_str) <= max_width:
        return path_str
    if max_width < 8:
        return truncate_text(path_str, max_width, word_boundary=False)

    # Windows paths use backslashes (``C:\\Users\\me\\repo``); keep the native separator.
    sep = "\\" if ("\\" in path_str and "/" not in path_str) else "/"
    parts = path_str.split(sep)
    if len(parts) <= 2:
        return truncate_text(path_str, max_width, word_boundary=False)

    prefix = parts[0] if parts[0] else ""
    tail_parts: list[str] = []
    for seg in reversed(parts[1:]):
        trial = f"{prefix}{sep}…{sep}{sep.join(reversed([*tail_parts, seg]))}"
        if display_width(trial) <= max_width:
            tail_parts.append(seg)
        else:
            break
    if tail_parts:
        return f"{prefix}{sep}…{sep}{sep.join(reversed(tail_parts))}"
    return truncate_text(f"{prefix}{sep}…{sep}{parts[-1]}", max_width, word_boundary=False)


def pad_cell(text: str, width: int, align: str = "left") -> str:
    vis = display_width(text)
    pad = max(0, width - vis)
    if align == "right":
        return (" " * pad) + text
    return text + (" " * pad)


def term_width(default: int = 112) -> int:
    cols = shutil.get_terminal_size((default, 24)).columns
    return max(60, cols)


class Theme:
    """Minimal, crisp ANSI palette modeled after modern developer CLIs (gh / uv / cargo)."""

    def __init__(self, color: bool = True) -> None:
        self.color = color

    def _s(self, code: str, text: str) -> str:
        if not self.color or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def bold(self, text: str) -> str:
        return self._s("1", text)

    def dim(self, text: str) -> str:
        return self._s("2", text)

    def cyan(self, text: str) -> str:
        return self._s("36", text)

    def cyan_bold(self, text: str) -> str:
        return self._s("1;36", text)

    def green(self, text: str) -> str:
        return self._s("32", text)

    def green_bold(self, text: str) -> str:
        return self._s("1;32", text)

    def yellow(self, text: str) -> str:
        return self._s("33", text)

    def yellow_bold(self, text: str) -> str:
        return self._s("1;33", text)

    def red(self, text: str) -> str:
        return self._s("31", text)

    def red_bold(self, text: str) -> str:
        return self._s("1;31", text)

    def blue(self, text: str) -> str:
        return self._s("34", text)

    def magenta(self, text: str) -> str:
        return self._s("35", text)

    def badge_ok(self, label: str = "OK") -> str:
        return self.green_bold(f"● {label}")

    def badge_warn(self, label: str = "LIMITED") -> str:
        return self.yellow_bold(f"◐ {label}")

    def badge_err(self, label: str = "REVOKED") -> str:
        return self.red_bold(f"✕ {label}")

    def badge_info(self, label: str) -> str:
        return self.cyan_bold(f"● {label}")

    def badge_muted(self, label: str) -> str:
        return self.dim(f"○ {label}")

    def progress_bar(
        self,
        pct: float | None,
        *,
        width: int = 10,
        rejected: bool = False,
    ) -> str:
        """Render a crisp, color-coded Unicode utilization bar like ``█████░░░░░  45%``."""
        if pct is None:
            return self.dim("·")
        clamped = max(0.0, min(100.0, float(pct)))
        filled = round((clamped / 100.0) * width)
        empty = max(0, width - filled)
        bar_filled = "█" * filled
        bar_empty = "░" * empty
        pct_str = f"{int(round(clamped)):3d}%"
        if rejected or clamped >= 90.0:
            return f"{self.red_bold(bar_filled)}{self.dim(bar_empty)} {self.red_bold(pct_str)}"
        if clamped >= 70.0:
            return f"{self.yellow_bold(bar_filled)}{self.dim(bar_empty)} {self.yellow_bold(pct_str)}"
        return f"{self.green(bar_filled)}{self.dim(bar_empty)} {self.green(pct_str)}"

    def meter_bar(
        self,
        pct: float | None,
        *,
        width: int = 32,
        rejected: bool = False,
        warning: bool = False,
        tone: str = "green",
        track: str = "·",
        framed: bool = True,
    ) -> str:
        """Render a high-precision horizontal bar graph using Unicode 1/8-block glyphs."""
        blocks = ("", "▏", "▎", "▍", "▌", "▋", "▊", "▉")
        if pct is None:
            inner = self.dim(track * width)
            return f"{self.dim('│')}{inner}{self.dim('│')}" if framed else inner

        clamped = max(0.0, min(100.0, float(pct)))
        total_eighths = int(round((clamped / 100.0) * width * 8))
        if clamped > 0.0 and total_eighths == 0:
            total_eighths = 1
        full, rem = divmod(min(total_eighths, width * 8), 8)
        fill_str = ("█" * full) + (blocks[rem] if rem else "")
        empty_len = max(0, width - len(fill_str))
        empty_str = track * empty_len

        if rejected or clamped >= 90.0:
            styled_fill = self.red_bold(fill_str)
        elif warning or clamped >= 70.0:
            styled_fill = self.yellow_bold(fill_str)
        elif tone == "cyan":
            styled_fill = self.cyan(fill_str)
        else:
            styled_fill = self.green(fill_str)

        inner = f"{styled_fill}{self.dim(empty_str)}"
        if framed:
            return f"{self.dim('│')}{inner}{self.dim('│')}"
        return inner

    def stacked_bar(
        self,
        segments: list[tuple[str, float, str]],
        *,
        total: float,
        width: int = 36,
        framed: bool = True,
    ) -> str:
        """Render a proportional multi-segment bar (segments = [(label, value, color_name), ...])."""
        color_fns = {
            "green": self.green,
            "cyan": self.cyan,
            "blue": self.blue,
            "magenta": self.magenta,
            "yellow": self.yellow,
            "red": self.red,
        }
        if total <= 0:
            inner = self.dim("░" * width)
            return f"{self.dim('│')}{inner}{self.dim('│')}" if framed else inner

        parts: list[str] = []
        used_cols = 0
        for _, val, cname in segments:
            if val <= 0 or used_cols >= width:
                continue
            cols = int(round((val / total) * width))
            if cols == 0 and val > 0 and used_cols < width:
                cols = 1
            cols = min(cols, width - used_cols)
            if cols > 0:
                fn = color_fns.get(cname, self.green)
                parts.append(fn("█" * cols))
                used_cols += cols

        rem = max(0, width - used_cols)
        if rem:
            parts.append(self.dim("░" * rem))
        inner = "".join(parts)
        return f"{self.dim('│')}{inner}{self.dim('│')}" if framed else inner

    def sparkline(self, values: list[float], *, max_points: int = 12) -> str:
        """Render a 0-100% normalized Unicode sparkline (▁▂▃▄▅▆▇█)."""
        if not values:
            return ""
        glyphs = "▁▂▃▄▅▆▇█"
        pts = values[-max_points:]
        chars: list[str] = []
        for v in pts:
            clamped = max(0.0, min(100.0, float(v)))
            idx = min(len(glyphs) - 1, int(round((clamped / 100.0) * (len(glyphs) - 1))))
            ch = glyphs[idx]
            if clamped >= 90.0:
                chars.append(self.red_bold(ch))
            elif clamped >= 70.0:
                chars.append(self.yellow_bold(ch))
            else:
                chars.append(self.cyan(ch))
        return "".join(chars)


def render_scale_ruler(width: int, *, framed: bool = True) -> str:
    """Return an aligned 0%..100% axis ruler matching ``meter_bar(width=width, framed=framed)``."""
    total_w = width + (2 if framed else 0)
    buf = [" "] * total_w
    offset = 1 if framed else 0

    marks = [(0.0, "0%"), (0.5, "50%"), (1.0, "100%")]
    if width >= 28:
        marks = [(0.0, "0%"), (0.25, "25%"), (0.5, "50%"), (0.75, "75%"), (1.0, "100%")]

    for frac, lbl in marks:
        if frac == 0.0:
            pos = offset
        elif frac == 1.0:
            pos = offset + width - len(lbl)
        else:
            pos = offset + int(round(frac * width)) - (len(lbl) // 2)
        pos = max(0, min(total_w - len(lbl), pos))
        for i, ch in enumerate(lbl):
            buf[pos + i] = ch
    return "".join(buf)


@dataclass(frozen=True)
class Column:
    header: str
    align: str = "left"
    min_width: int = 0
    max_width: int | None = None
    flex: bool = False


def render_header(
    theme: Theme,
    title: str,
    subtitle: str | None = None,
    meta: list[tuple[str, str]] | None = None,
    width: int | None = None,
) -> list[str]:
    lines: list[str] = []
    heading = theme.bold(title)
    if subtitle:
        heading += "  " + theme.dim(subtitle)
    lines.append(heading)
    if meta:
        k_width = max(len(k) for k, _ in meta)
        for k, v in meta:
            lines.append(f"  {theme.dim(k.ljust(k_width))}  {v}")
    lines.append("")
    return lines


def render_table(
    theme: Theme,
    columns: list[Column],
    rows: list[tuple[list[str], list[str]]],
    *,
    gutter: int = 2,
    width: int | None = None,
) -> list[str]:
    """Render an auto-sized, gutter-guaranteed table with optional indented detail sub-lines.

    Each row is ``(cells, sublines)`` where ``cells`` has one string per column (may contain
    ANSI codes) and ``sublines`` are printed cleanly underneath with tree connectors ``└`` / ``├``.
    """
    tw = width or term_width()
    ncols = len(columns)
    sep = " " * gutter

    # 1. Measure natural width of each column across header + cells
    widths = [max(col.min_width, display_width(col.header)) for col in columns]
    for cells, _ in rows:
        for i, cell in enumerate(cells):
            widths[i] = max(widths[i], display_width(cell))

    # Apply explicit max_width caps to non-flex columns
    for i, col in enumerate(columns):
        if col.max_width is not None:
            widths[i] = min(widths[i], col.max_width)

    # 2. Fit flexible column (typically last) to remaining terminal width
    flex_idxs = [i for i, c in enumerate(columns) if c.flex]
    fixed_total = sum(widths[i] for i in range(ncols) if i not in flex_idxs) + gutter * max(0, ncols - 1)
    if flex_idxs:
        avail = max(16, tw - fixed_total)
        per_flex = max(16, avail // len(flex_idxs))
        for fi in flex_idxs:
            cap = columns[fi].max_width
            widths[fi] = min(widths[fi], cap) if cap is not None else widths[fi]
            widths[fi] = min(widths[fi], per_flex)

    total_w = min(tw, sum(widths) + gutter * max(0, ncols - 1))

    # 3. Header + rule
    out: list[str] = []
    hdr_cells = [
        theme.dim(pad_cell(col.header, widths[i], col.align))
        for i, col in enumerate(columns)
    ]
    out.append(sep.join(hdr_cells).rstrip())
    out.append(theme.dim("─" * total_w))

    # 4. Rows + indented tree sublines
    for cells, sublines in rows:
        rendered: list[str] = []
        for i, raw in enumerate(cells):
            cell = raw
            if display_width(cell) > widths[i]:
                # Plain cells get a word-aware cut; styled cells an ANSI-aware one (never misaligned)
                cell = truncate_text(cell, widths[i]) if "\x1b[" not in cell else truncate_ansi(cell, widths[i])
            if i == ncols - 1 and columns[i].align == "left":
                rendered.append(cell)
            else:
                rendered.append(pad_cell(cell, widths[i], columns[i].align))
        out.append(sep.join(rendered).rstrip())

        for si, sub in enumerate(sublines):
            branch = "└─" if si == len(sublines) - 1 else "├─"
            prefix = f"  {theme.dim(branch)} "
            max_sub = max(24, tw - 6)
            if display_width(sub) > max_sub:
                sub = truncate_text(sub, max_sub) if "\x1b[" not in sub else truncate_ansi(sub, max_sub)
            out.append(prefix + sub)

    return out


def render_kv_panel(theme: Theme, title: str, items: list[tuple[str, str]]) -> list[str]:
    k_w = max((len(k) for k, _ in items), default=8)
    w = min(term_width(), 96)
    lines = [theme.bold(title), theme.dim("─" * min(w, 64))]
    for k, v in items:
        lines.append(f"  {theme.dim(k.ljust(k_w))}  {v}")
    return lines
