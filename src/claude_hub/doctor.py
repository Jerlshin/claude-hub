"""Comprehensive security, symlink, tmpdir, RC hygiene, and MCP parity auditor."""

from __future__ import annotations

import json
import os
import pathlib
import platform
import re
import sys
from dataclasses import dataclass, field
from typing import Any

from claude_hub import __version__
from claude_hub.auth import ProbeResult, probe_accounts_concurrent
from claude_hub.compat import (
    IS_WINDOWS,
    current_uid,
    file_link_ok,
    is_executable_file,
    is_link,
    link_points_to,
    os_label,
    same_path,
)
from claude_hub.config import detect_hub_command
from claude_hub.paths import (
    account_wrapper_path,
    bin_dir,
    is_strict_mode,
    resolve_home,
    short_path,
    uds_max_bytes,
    worst_uds_socket_length,
)
from claude_hub.router import get_router_status, router_dir
from claude_hub.sync import powershell_profile_paths, sync_all

TOKEN_LEAK_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}")
GLOBAL_EXPORT_RE = re.compile(
    r"^\s*(export\s+|set\s+-gx\s+|\$env:|setx\s+|\[Environment\]::SetEnvironmentVariable\(\s*['\"])"
    r"CLAUDE_CODE_OAUTH_TOKEN\b",
    re.M | re.I,
)


@dataclass
class CheckResult:
    level: str  # PASS | INFO | WARN | FAIL  (INFO = optional, never counted as a problem)
    category: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"level": self.level, "category": self.category, "message": self.message}


@dataclass
class DoctorReport:
    checks: list[CheckResult] = field(default_factory=list)
    probes: dict[str, ProbeResult] = field(default_factory=dict)

    @property
    def failures(self) -> int:
        return sum(1 for c in self.checks if c.level == "FAIL")

    @property
    def warnings(self) -> int:
        return sum(1 for c in self.checks if c.level == "WARN")

    def to_dict(self) -> dict[str, Any]:
        return {
            "failures": self.failures,
            "warnings": self.warnings,
            "checks": [c.to_dict() for c in self.checks],
            "probes": {k: v.to_dict() for k, v in self.probes.items()},
        }


def run_doctor(
    reg: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    probe: bool = False,
    fix: bool = False,
) -> DoctorReport:
    h = home or resolve_home()
    bdir = bin_dir(h)
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])
    report = DoctorReport()

    if fix:
        fix_report = sync_all(reg, home=h)
        for warning in fix_report.warnings:
            report.checks.append(CheckResult(level="WARN", category="sync", message=warning))

    def add(level: str, category: str, message: str) -> None:
        report.checks.append(CheckResult(level=level, category=category, message=message))

    # 0. Platform summary
    add(
        "PASS",
        "platform",
        f"claude-hub {__version__} on {os_label()} ({platform.machine() or 'unknown'}), "
        f"Python {platform.python_version()} ({short_path(sys.executable, h)})",
    )

    # 1. Claude binary check
    cbin_raw = str(reg.get("claude_bin") or "")
    if cbin_raw and is_executable_file(cbin_raw):
        add("PASS", "binary", f"Claude binary executable at {cbin_raw}")
    else:
        add(
            "FAIL",
            "binary",
            f"Claude binary not executable: {cbin_raw or '(unset)'} "
            "(install Claude Code, then `claude-hub init --force` or set CLAUDE_HUB_CLAUDE_BIN)",
        )

    # 2. Persistent CLAUDE_CODE_TMPDIR check
    if not tmpdir.exists() or is_link(tmpdir) or not tmpdir.is_dir():
        add("FAIL", "tmpdir", f"Persistent tmpdir missing or a link: {tmpdir}")
    elif IS_WINDOWS:
        add("PASS", "tmpdir", f"Persistent tmpdir {short_path(str(tmpdir), h)} (real directory, user-profile ACL)")
    else:
        strict, mode = is_strict_mode(tmpdir)
        st = os.lstat(tmpdir)
        uds_cap = uds_max_bytes() or 0
        if st.st_uid != current_uid() or not strict or mode != 0o700:
            add("FAIL", "tmpdir", f"{tmpdir} has uid={st.st_uid} mode={oct(mode)} (requires owner 0o700)")
        else:
            uds_len = worst_uds_socket_length(tmpdir)
            if uds_cap and uds_len >= uds_cap:
                add(
                    "FAIL",
                    "tmpdir",
                    f"Socket path length {uds_len} >= {uds_cap} bytes; set a shorter tmpdir (e.g. ~/.claude-tmp)",
                )
            else:
                add(
                    "PASS",
                    "tmpdir",
                    f"Persistent tmpdir {short_path(str(tmpdir), h)} (real dir, 0o700, max UDS {uds_len}/{uds_cap}B)",
                )

    # 3. Shell RC secret & global lock-in hygiene
    rc_files = [
        h / ".config/fish/config.fish",
        h / ".zshrc",
        h / ".bashrc",
        h / ".bash_profile",
        h / ".profile",
        shared / "shell/claude.fish",
        shared / "shell/claude.zsh",
        shared / "shell/claude.bash",
        shared / "shell/claude.ps1",
    ]
    if IS_WINDOWS:
        rc_files += [
            h / "Documents/PowerShell/profile.ps1",
            h / "Documents/PowerShell/Microsoft.PowerShell_profile.ps1",
            h / "Documents/WindowsPowerShell/profile.ps1",
            h / "Documents/WindowsPowerShell/Microsoft.PowerShell_profile.ps1",
        ]
    else:
        rc_files += [h / ".config/powershell/profile.ps1", h / ".config/powershell/Microsoft.PowerShell_profile.ps1"]
    for rc in rc_files:
        if not rc.is_file():
            continue
        try:
            txt = rc.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        sp = short_path(str(rc), h)
        if TOKEN_LEAK_RE.search(txt):
            add("FAIL", "secrets", f"Hardcoded Anthropic token detected in {sp}")
        elif GLOBAL_EXPORT_RE.search(txt):
            add("FAIL", "secrets", f"Global CLAUDE_CODE_OAUTH_TOKEN export detected in {sp}")
        else:
            add("PASS", "secrets", f"Clean shell file {sp} (no hardcoded tokens or global lock-in)")

    # 4. Registry & launcher checks
    reg_file = shared / "accounts.json"
    if reg_file.is_file():
        strict, mode = is_strict_mode(reg_file)
        if not strict:
            add("WARN", "perms", f"Loose permissions {oct(mode)} on {short_path(str(reg_file), h)} (run `claude-hub doctor --fix`)")

    launcher = bdir / ("claude-profile.cmd" if IS_WINDOWS else "claude-profile")
    if is_executable_file(launcher):
        add("PASS", "launcher", f"Core launcher ready at {short_path(str(launcher), h)}")
    else:
        add("FAIL", "launcher", f"Missing core launcher {short_path(str(launcher), h)} (run `claude-hub sync`)")

    hub_cmd = detect_hub_command(h)
    add("PASS", "launcher", f"claude-hub entry point: {' '.join(short_path(a, h) for a in hub_cmd)}")

    path_entries = [e.strip('"') for e in os.environ.get("PATH", "").split(os.pathsep) if e]
    if any(same_path(e, bdir) for e in path_entries):
        add("PASS", "path", f"{short_path(str(bdir), h)} is on PATH")
    else:
        hint = (
            "re-open the terminal or add it to your user PATH"
            if IS_WINDOWS
            else "source the generated loader or add it to PATH in your shell RC"
        )
        add("WARN", "path", f"{short_path(str(bdir), h)} is not on PATH ({hint})")

    # 5. Per-profile shared symlinks, wrappers, permissions, MCP parity
    mcp_sets: dict[str, list[str]] = {}
    expected_total = len(reg["shared_subdirs"]) + len(reg.get("shared_files", []))
    for acc in reg.get("accounts", []):
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        bad: list[str] = []
        for sub in reg["shared_subdirs"]:
            if not link_points_to(cdir / sub, shared / sub):
                bad.append(sub)
        for fn in reg.get("shared_files", []):
            if not file_link_ok(cdir / fn, shared / fn):
                bad.append(fn)
        if bad:
            add("FAIL", "symlinks", f"{name}: unlinked/broken entries ({', '.join(bad)}) — run `claude-hub sync`")
        else:
            add("PASS", "symlinks", f"{name}: all {expected_total}/{expected_total} shared links intact")

        wp = account_wrapper_path(bdir, acc["wrapper"])
        if not is_executable_file(wp):
            add("FAIL", "wrappers", f"{name}: wrapper missing or not executable ({short_path(str(wp), h)})")

        tf = cdir / "oauth_token"
        if tf.is_file():
            strict, mode = is_strict_mode(tf)
            if not strict:
                add("FAIL", "perms", f"{name}: loose permissions {oct(mode)} on oauth_token (must be 0o600)")

        cfg_json = (h / ".claude.json") if not acc.get("export_config_dir") else (cdir / ".claude.json")
        if cfg_json.is_file():
            try:
                mcps = sorted((json.loads(cfg_json.read_text(encoding="utf-8")).get("mcpServers") or {}).keys())
                mcp_sets[name] = mcps
            except Exception:
                add("WARN", "mcp", f"{name}: could not parse {short_path(str(cfg_json), h)}")

    if mcp_sets:
        uniq = {tuple(v) for v in mcp_sets.values()}
        if len(uniq) == 1:
            sample = next(iter(uniq))
            label = ", ".join(sample) if sample else "none"
            add("PASS", "mcp", f"MCP parity across {len(mcp_sets)} profiles ({len(sample)} servers: {label})")
        else:
            add("WARN", "mcp", f"MCP servers differ across profiles: {mcp_sets}")

    # 6. Local live-switching router permissions & status
    rdir = router_dir(h)
    if rdir.exists():
        if is_link(rdir) or not rdir.is_dir():
            add("FAIL", "router", f"Router dir must be a real 0o700 directory: {short_path(str(rdir), h)}")
        else:
            strict, mode = is_strict_mode(rdir)
            if not strict or (not IS_WINDOWS and mode != 0o700):
                add("FAIL", "router", f"Loose permissions {oct(mode)} on {short_path(str(rdir), h)} (requires 0o700)")
            for fn in ("secret", "endpoint", "routes.json", "config.json", "state.json"):
                rf = rdir / fn
                if rf.is_file():
                    fstrict, fmode = is_strict_mode(rf)
                    if not fstrict:
                        add(
                            "FAIL",
                            "router",
                            f"Loose permissions {oct(fmode)} on {short_path(str(rf), h)} (requires 0o600)",
                        )
    rst = get_router_status(h)
    if rst.get("running"):
        fo = "on" if rst.get("auto_failover") else "off"
        add(
            "PASS",
            "router",
            f"Live router active on 127.0.0.1:{rst['port']} "
            f"(pid {rst['pid']}, auto-failover {fo}, {rst.get('active_slots', 0)} live slot(s))",
        )
    else:
        add(
            "PASS",
            "router",
            "Live router standby (auto-starts on next `claude` launch, or run `claude-hub router start`)",
        )

    if IS_WINDOWS:
        loader = shared / "shell/claude.ps1"
        hooked = False
        for prof in powershell_profile_paths(h):
            try:
                if prof.is_file() and "claude.ps1" in prof.read_text(encoding="utf-8", errors="replace"):
                    hooked = True
            except OSError:
                continue
        if loader.is_file() and hooked:
            add("PASS", "shell", "PowerShell profile loads the claude-hub functions")
        elif loader.is_file():
            add(
                "INFO",
                "shell",
                "PowerShell functions not installed (optional: `claude-hub init --install-shell --shell powershell`; "
                "the .cmd wrappers work without them)",
            )

    if probe:
        report.probes = probe_accounts_concurrent(reg.get("accounts", []), home=h)

    return report
