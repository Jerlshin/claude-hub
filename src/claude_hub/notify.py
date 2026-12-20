"""Desktop notifications for routing events (macOS Notification Center, Linux ``notify-send``).

The router calls :func:`notify_event` when something happens that a person juggling several
accounts wants to know about without watching logs:

``failover``   an account hit its quota cap (or its token was revoked) and a session was moved
``exhausted``  no account in a session's pool could serve the request
``switch``     a proactive pre-limit switch (only at level ``all``: these are routine)

Levels (``claude-router notify off|important|all``, default ``important``). Notifications are
fire-and-forget (never block a request), rate limited per event, and disabled entirely with
``CLAUDE_HUB_NO_NOTIFY=1``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time

VALID_LEVELS: tuple[str, ...] = ("off", "important", "all")
DEFAULT_LEVEL = "important"
EVENT_LEVELS: dict[str, str] = {
    "failover": "important",
    "exhausted": "important",
    "revoked": "important",
    "switch": "all",
}
RATE_LIMIT_SECONDS = 600.0

_lock = threading.Lock()
_last_sent: dict[str, float] = {}


def _applescript_str(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def desktop_notification_argv(title: str, message: str) -> list[str] | None:
    """Command that shows a notification on this platform, or None if unsupported."""
    title = title.replace("\n", " ")[:120]
    message = message.replace("\n", " ")[:240]
    if sys.platform == "darwin":
        script = (
            f"display notification {_applescript_str(message)} "
            f'with title "claude-hub" subtitle {_applescript_str(title)}'
        )
        return ["osascript", "-e", script]
    if sys.platform.startswith("linux") and shutil.which("notify-send"):
        return ["notify-send", "--app-name=claude-hub", f"claude-hub: {title}", message]
    return None


def send_desktop_notification(title: str, message: str) -> bool:
    """Show a notification without waiting for it (returns False if unsupported or disabled)."""
    if os.environ.get("CLAUDE_HUB_NO_NOTIFY", "").strip() not in ("", "0"):
        return False
    argv = desktop_notification_argv(title, message)
    if argv is None:
        return False
    try:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    return True


def should_notify(level: str, kind: str) -> bool:
    level = level if level in VALID_LEVELS else DEFAULT_LEVEL
    if level == "off":
        return False
    needed = EVENT_LEVELS.get(kind, "important")
    return level == "all" or needed == "important"


def notify_event(kind: str, title: str, message: str, *, level: str = DEFAULT_LEVEL) -> bool:
    """Notify about a routing event if ``level`` allows it and it was not just shown."""
    if not should_notify(level, kind):
        return False
    key = f"{kind}\x00{title}"
    now = time.monotonic()
    with _lock:
        last = _last_sent.get(key)
        if last is not None and now - last < RATE_LIMIT_SECONDS:
            return False
        _last_sent[key] = now
    return send_desktop_notification(title, message)
