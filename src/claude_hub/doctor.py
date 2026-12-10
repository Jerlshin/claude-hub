"""Comprehensive security, symlink, tmpdir, RC hygiene, and MCP parity auditor."""

from __future__ import annotations

import json
import os
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any

from claude_hub.auth import ProbeResult, probe_accounts_concurrent
from claude_hub.paths import (
    MACOS_UDS_MAX_BYTES,
    bin_dir,
    is_strict_mode,
    resolve_home,
    short_path,
    worst_uds_socket_length,
)
from claude_hub.router import get_router_status, router_dir
from claude_hub.sync import sync_all

TOKEN_LEAK_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}")
GLOBAL_EXPORT_RE = re.compile(r"^\s*(export\s+|set\s+-gx\s+)CLAUDE_CODE_OAUTH_TOKEN\b", re.M)


@dataclass
class CheckResult:
    level: str  # PASS | WARN | FAIL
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
        sync_all(reg, home=h)

    def add(level: str, category: str, message: str) -> None:
        report.checks.append(CheckResult(level=level, category=category, message=message))

    # 1. Claude binary check
    cbin = pathlib.Path(reg.get("claude_bin", ""))
    if cbin.is_file() and os.access(cbin, os.X_OK):
        add("PASS", "binary", f"Claude binary executable at {cbin}")
    else:
        add("FAIL", "binary", f"Claude binary not executable: {cbin}")

    # 2. Persistent CLAUDE_CODE_TMPDIR check
    if not tmpdir.exists() or tmpdir.is_symlink() or not tmpdir.is_dir():
        add("FAIL", "tmpdir", f"Persistent tmpdir missing or symlink: {tmpdir}")
    else:
        strict, mode = is_strict_mode(tmpdir)
        st = os.lstat(tmpdir)
        if st.st_uid != os.getuid() or not strict or mode != 0o700:
            add("FAIL", "tmpdir", f"{tmpdir} has uid={st.st_uid} mode={oct(mode)} (requires owner 0o700)")
        else:
            uds_len = worst_uds_socket_length(tmpdir)
            if uds_len >= MACOS_UDS_MAX_BYTES:
                add(
                    "FAIL",
                    "tmpdir",
                    f"Socket path length {uds_len} >= {MACOS_UDS_MAX_BYTES} bytes; set a shorter tmpdir (e.g. ~/.claude-tmp)",
                )
            else:
                add(
                    "PASS",
                    "tmpdir",
                    f"Persistent tmpdir {short_path(str(tmpdir), h)} (real dir, 0o700, max UDS {uds_len}/{MACOS_UDS_MAX_BYTES}B)",
                )

    # 3. Shell RC secret & global lock-in hygiene
    rc_files = [
        h / ".config/fish/config.fish",
        h / ".zshrc",
        h / ".bashrc",
        shared / "shell/claude.fish",
        shared / "shell/claude.zsh",
        shared / "shell/claude.bash",
    ]
    for rc in rc_files:
        if not rc.is_file():
            continue
        txt = rc.read_text(encoding="utf-8", errors="replace")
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

    launcher = bdir / "claude-profile"
    if launcher.is_file() and os.access(launcher, os.X_OK):
        add("PASS", "launcher", f"Core launcher ready at {short_path(str(launcher), h)}")
    else:
        add("FAIL", "launcher", f"Missing core launcher {short_path(str(launcher), h)} (run `claude-hub sync`)")

    # 5. Per-profile shared symlinks, wrappers, permissions, MCP parity
    mcp_sets: dict[str, list[str]] = {}
    expected_total = len(reg["shared_subdirs"]) + len(reg.get("shared_files", []))
    for acc in reg.get("accounts", []):
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        bad: list[str] = []
        for sub in reg["shared_subdirs"]:
            lp = cdir / sub
            if not lp.is_symlink() or pathlib.Path(os.readlink(lp)) != shared / sub:
                bad.append(sub)
        for fn in reg.get("shared_files", []):
            lp = cdir / fn
            if not lp.is_symlink() or pathlib.Path(os.readlink(lp)) != shared / fn:
                bad.append(fn)
        if bad:
            add("FAIL", "symlinks", f"{name}: unlinked/broken entries ({', '.join(bad)})")
        else:
            add("PASS", "symlinks", f"{name}: all {expected_total}/{expected_total} shared links intact")

        wp = bdir / acc["wrapper"]
        if not (wp.is_file() and os.access(wp, os.X_OK)):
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
        if rdir.is_symlink() or not rdir.is_dir():
            add("FAIL", "router", f"Router dir must be a real 0o700 directory: {short_path(str(rdir), h)}")
        else:
            strict, mode = is_strict_mode(rdir)
            if not strict or mode != 0o700:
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

    if probe:
        report.probes = probe_accounts_concurrent(reg.get("accounts", []), home=h)

    return report
