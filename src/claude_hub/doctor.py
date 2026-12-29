"""Comprehensive security, symlink, tmpdir, RC hygiene, and MCP parity auditor."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import platform
import re
import sys
from dataclasses import dataclass, field
from typing import Any

from claude_hub import __version__
from claude_hub.auth import ProbeResult, audit_all_accounts_auth, probe_accounts_concurrent
from claude_hub.cloud_sync import (
    cloud_health_check,
    fetch_cloud_metrics,
    get_sync_daemon_status,
    list_cloud_devices_remote,
    load_cloud_config,
)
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
from claude_hub.identity import inspect_identity_diagnostics
from claude_hub.ledger import SCHEMA_VERSION, db_integrity_check
from claude_hub.machine_sync import sync_status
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
from claude_hub.sync import (
    MERGE_BACKUPS_DIR,
    STAMP_RE,
    fix_safe,
    launcher_asset_sha256,
    powershell_profile_paths,
    rc_hook_present,
)

TOKEN_LEAK_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}")
GLOBAL_EXPORT_RE = re.compile(
    r"^\s*(?:"
    r"export\s+"
    r"|set\s+(?:-{1,2}[A-Za-z-]+\s+)*"  # fish: set -gx / -Ux / -x -g / --export --global ...
    r"|SETUVAR\s+(?:--export\s+)?"  # fish universal variables file (fish_variables)
    r"|\$env:"
    r"|setx\s+"
    r"|launchctl\s+setenv\s+"
    r"|\[Environment\]::SetEnvironmentVariable\(\s*['\"]"
    r")CLAUDE_CODE_OAUTH_TOKEN\b",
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


def _rc_files(h: pathlib.Path, shared: pathlib.Path) -> list[pathlib.Path]:
    files = [
        h / ".config/fish/config.fish",
        h / ".config/fish/fish_variables",
        h / ".zshrc",
        h / ".zshenv",
        h / ".zprofile",
        h / ".zlogin",
        h / ".bashrc",
        h / ".bash_profile",
        h / ".bash_login",
        h / ".profile",
        shared / "shell/claude.fish",
        shared / "shell/claude.zsh",
        shared / "shell/claude.bash",
        shared / "shell/claude.ps1",
    ]
    conf_d = h / ".config/fish/conf.d"
    if conf_d.is_dir():
        files += sorted(conf_d.glob("*.fish"))
    if IS_WINDOWS:
        files += [
            h / "Documents/PowerShell/profile.ps1",
            h / "Documents/PowerShell/Microsoft.PowerShell_profile.ps1",
            h / "Documents/WindowsPowerShell/profile.ps1",
            h / "Documents/WindowsPowerShell/Microsoft.PowerShell_profile.ps1",
        ]
    else:
        files += [h / ".config/powershell/profile.ps1", h / ".config/powershell/Microsoft.PowerShell_profile.ps1"]
    return files


def _stamp_of(path: pathlib.Path) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            m = STAMP_RE.search(fh.read(4096))
    except OSError:
        return None
    return m.group(1) if m else None


def _linked_elsewhere_same(link: pathlib.Path, target: pathlib.Path) -> bool:
    """A link whose text differs but that resolves to the shared directory itself."""
    if not is_link(link):
        return False
    try:
        return os.path.samefile(link, target)
    except OSError:
        return False


def _installed_metadata_version() -> str | None:
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("claude-hub")
        except PackageNotFoundError:
            return None
    except Exception:  # noqa: BLE001 - metadata is purely informational
        return None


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

    def add(level: str, category: str, message: str) -> None:
        report.checks.append(CheckResult(level=level, category=category, message=message))

    if fix:
        # Safe repairs only (permissions, missing/dangling links, generated files) — never merges.
        try:
            fix_report = fix_safe(reg, home=h)
            for warning in fix_report.warnings:
                add("WARN", "fix", warning)
        except Exception as exc:  # noqa: BLE001 - the audit must still run
            add("WARN", "fix", f"Automatic repair failed: {exc}")

    # 0. Platform summary & install metadata
    add(
        "PASS",
        "platform",
        f"claude-hub {__version__} on {os_label()} ({platform.machine() or 'unknown'}), "
        f"Python {platform.python_version()} ({short_path(sys.executable, h)})",
    )
    meta_ver = _installed_metadata_version()
    if meta_ver and meta_ver != __version__:
        add(
            "INFO",
            "platform",
            f"Installed package metadata says {meta_ver} but the code is {__version__} (stale editable install?); "
            "refresh with `uv tool install --force --editable <repo> --reinstall`",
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

    # 3. Shared-state permissions (prompts, file snapshots and transcripts live here)
    fix_hint = "(run `claude-hub doctor --fix`)"
    if shared.is_dir() and not is_link(shared):
        strict, mode = is_strict_mode(shared)
        if strict:
            add("PASS", "perms", f"Shared state {short_path(str(shared), h)} is owner-only")
        else:
            add("FAIL", "perms", f"Loose permissions {oct(mode)} on {short_path(str(shared), h)} (requires 0o700) {fix_hint}")
    for fn in reg.get("shared_files", []):
        fp = shared / fn
        if fp.is_file() and not is_link(fp):
            strict, mode = is_strict_mode(fp)
            if not strict:
                add("FAIL", "perms", f"Loose permissions {oct(mode)} on {short_path(str(fp), h)} (requires 0o600) {fix_hint}")
    loose: list[str] = []
    for sub in reg["shared_subdirs"]:
        sp = shared / sub
        if sp.is_dir() and not is_link(sp) and not is_strict_mode(sp)[0]:
            loose.append(f"{sub}/ {oct(is_strict_mode(sp)[1])}")
    for acc in reg.get("accounts", []):
        cdir = pathlib.Path(acc["config_dir"])
        if cdir.is_dir() and not is_link(cdir) and not is_strict_mode(cdir)[0]:
            loose.append(f"{short_path(str(cdir), h)} {oct(is_strict_mode(cdir)[1])}")
        for secret_name in ("oauth_token.meta", ".credentials.json"):
            sf = cdir / secret_name
            if sf.is_file() and not is_link(sf) and not is_strict_mode(sf)[0]:
                loose.append(f"{short_path(str(sf), h)} {oct(is_strict_mode(sf)[1])}")
    reg_file = shared / "accounts.json"
    if reg_file.is_file() and not is_link(reg_file) and not is_strict_mode(reg_file)[0]:
        loose.append(f"{short_path(str(reg_file), h)} {oct(is_strict_mode(reg_file)[1])}")
    if loose:
        add("WARN", "perms", f"Loose permissions on: {', '.join(loose)} {fix_hint}")

    # 4. Shell RC secret & global lock-in hygiene
    for rc in _rc_files(h, shared):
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

    # 5. Launcher, entry point & PATH
    launcher = bdir / ("claude-profile.cmd" if IS_WINDOWS else "claude-profile")
    if not is_executable_file(launcher):
        add("FAIL", "launcher", f"Missing core launcher {short_path(str(launcher), h)} (run `claude-hub sync`)")
    else:
        current = True
        if IS_WINDOWS:
            current = _stamp_of(launcher) == __version__
        else:
            try:
                current = hashlib.sha256(launcher.read_bytes()).hexdigest() == launcher_asset_sha256()
            except OSError:
                current = False
        if current:
            add("PASS", "launcher", f"Core launcher up to date at {short_path(str(launcher), h)}")
        else:
            add("WARN", "launcher", f"Stale launcher {short_path(str(launcher), h)} (run `claude-hub sync`)")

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

    # 6. Per-profile shared links, wrappers, permissions, MCP parity
    mcp_sets: dict[str, list[str]] = {}
    stale_wrappers: list[str] = []
    expected_total = len(reg["shared_subdirs"]) + len(reg.get("shared_files", []))
    for acc in reg.get("accounts", []):
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        bad: list[str] = []
        dangling: list[str] = []
        for sub in reg["shared_subdirs"]:
            if not (link_points_to(cdir / sub, shared / sub) or _linked_elsewhere_same(cdir / sub, shared / sub)):
                bad.append(sub)
            elif not (shared / sub).is_dir():
                dangling.append(sub)
        for fn in reg.get("shared_files", []):
            if not file_link_ok(cdir / fn, shared / fn):
                bad.append(fn)
            elif not (shared / fn).is_file():
                dangling.append(fn)
        if bad:
            add("FAIL", "symlinks", f"{name}: unlinked/broken entries ({', '.join(bad)}) — run `claude-hub sync`")
        if dangling:
            add(
                "FAIL",
                "symlinks",
                f"{name}: links point at missing shared data ({', '.join(dangling)}) — run `claude-hub doctor --fix`",
            )
        if not bad and not dangling:
            add("PASS", "symlinks", f"{name}: all {expected_total}/{expected_total} shared links intact")

        wp = account_wrapper_path(bdir, acc["wrapper"])
        if not is_executable_file(wp):
            add("FAIL", "wrappers", f"{name}: wrapper missing or not executable ({short_path(str(wp), h)})")
        elif _stamp_of(wp) != __version__:
            stale_wrappers.append(wp.name)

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

    if stale_wrappers:
        add(
            "WARN",
            "wrappers",
            f"Wrappers generated by another claude-hub version: {', '.join(stale_wrappers)} (run `claude-hub sync`)",
        )

    if mcp_sets:
        uniq = {tuple(v) for v in mcp_sets.values()}
        if len(uniq) == 1:
            sample = next(iter(uniq))
            label = ", ".join(sample) if sample else "none"
            add("PASS", "mcp", f"MCP parity across {len(mcp_sets)} profiles ({len(sample)} servers: {label})")
        else:
            add("WARN", "mcp", f"MCP servers differ across profiles: {mcp_sets}")

    # 7. Local live-switching router permissions & status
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
    try:
        rst = get_router_status(h)
    except Exception as exc:  # noqa: BLE001 - a broken router must not abort the audit
        rst = {"running": False, "error": str(exc)}
    unresponsive = rst.get("unresponsive_pid")
    if unresponsive:
        add(
            "FAIL",
            "router",
            f"Router process {unresponsive} is alive but not answering health checks; new sessions would hang "
            "(finish legacy sessions and stop it when idle)",
        )
    elif rst.get("running"):
        fo = "on" if rst.get("auto_failover") else "off"
        add(
            "PASS",
            "router",
            f"Live router active on 127.0.0.1:{rst.get('port')} "
            f"(pid {rst.get('pid')}, v{rst.get('version') or '?'}, auto-failover {fo}, "
            f"{rst.get('active_slots', 0)} live slot(s))",
        )
        if rst.get("stale"):
            add(
                "WARN",
                "router",
                f"Running router is v{rst.get('version') or '?'} but claude-hub is v{__version__} "
                "(run `claude-router upgrade` or stop it when idle)",
            )
    else:
        add(
            "PASS",
            "router",
            "Live router in standby (starts automatically on routed launches; use `--direct` to bypass).",
        )

    # 7b. SQLite durable ledger integrity
    try:
        ok_db, db_msg = db_integrity_check(h)
        if ok_db:
            add("PASS", "ledger", f"SQLite ledger v{SCHEMA_VERSION} integrity OK (WAL mode)")
        else:
            add("FAIL", "ledger", f"SQLite ledger integrity error: {db_msg}")
    except Exception as exc:  # noqa: BLE001
        add("WARN", "ledger", f"Could not inspect SQLite ledger: {exc}")

    # 7c. Authentication lifecycle & cross-account credential contamination audit
    try:
        audits, contamination = audit_all_accounts_auth(reg, home=h)
        dup_contam = [c for c in contamination if c.get("kind") == "duplicate_token"]
        expiring = [a for a in audits if a.state == "EXPIRING_SOON"]
        expired = [a for a in audits if a.state == "EXPIRED"]
        if dup_contam:
            names = ", ".join(c["message"] for c in dup_contam)
            add("FAIL", "auth", f"Cross-account credential contamination detected: {names}")
        elif expired:
            names = ", ".join(a.account for a in expired)
            add("WARN", "auth", f"Expired setup-token(s): {names} (run `claude-hub token <account>`)")
        elif expiring:
            names = ", ".join(f"{a.account} ({a.days_remaining}d)" for a in expiring)
            add("WARN", "auth", f"Setup-token expiring soon: {names}")
        else:
            add("PASS", "auth", f"Credential isolation verified across {len(audits)} account(s)")
    except Exception as exc:  # noqa: BLE001
        add("WARN", "auth", f"Auth lifecycle check failed: {exc}")

    # 7d. Cross-machine sync & global account identity status
    try:
        cst = get_sync_daemon_status(h, query_ipc=False)
        if cst.get("configured"):
            outbox_n = int((cst.get("outbox") or {}).get("pending_total", 0))
            if cst.get("connected"):
                rtt = f", RTT {cst['rtt_ms']:.0f}ms" if cst.get("rtt_ms") is not None else ""
                add(
                    "PASS",
                    "cloud",
                    f"Cloud sync connected ({cst.get('url')}, workspace '{cst.get('workspace_id')}', "
                    f"{cst.get('devices_connected', 0)}/{cst.get('devices_total', 0)} online{rtt}, "
                    f"{outbox_n} queued)",
                )
            elif cst.get("state") == "revoked":
                add("FAIL", "cloud", f"Cloud sync device revoked on {cst.get('url')}; re-enroll with `claude-hub sync join`")
            else:
                add(
                    "WARN",
                    "cloud",
                    f"Cloud sync configured ({cst.get('url')}) but state={cst.get('state')} "
                    f"({outbox_n} pending outbox events; local-first operation active)",
                )
        else:
            add("INFO", "cloud", "Real-time cloud sync not configured (optional: `claude-hub sync init https://...`)")
    except Exception as exc:  # noqa: BLE001
        add("WARN", "cloud", f"Cloud sync status check failed: {exc}")

    try:
        diag = inspect_identity_diagnostics(reg, home=h)
        for col in diag.get("collisions") or []:
            add("WARN", "identity", str(col["message"]))
        unver = [i for i in diag.get("local_identities") or [] if i.get("verification_level") == "unverified"]
        sugg = diag.get("suggestions") or []
        if sugg:
            add(
                "INFO",
                "identity",
                f"{len(sugg)} unverified profile link suggestion(s); run `claude-hub accounts identity` to review",
            )
        elif unver:
            add(
                "INFO",
                "identity",
                f"{len(unver)} setup-token-only profile(s) use local identity until linked (`claude-hub accounts identity`)",
            )
        else:
            add(
                "PASS",
                "identity",
                f"Global account identity verified/confirmed for all {len(diag.get('local_identities') or [])} profile(s)",
            )
    except Exception as exc:  # noqa: BLE001
        add("WARN", "identity", f"Identity diagnostics failed: {exc}")

    try:
        sst = sync_status(h)
        if sst.get("configured"):
            tpath = pathlib.Path(str(sst.get("target") or ""))
            if not tpath.is_dir():
                add("WARN", "sync", f"Folder/Git backup store missing: {short_path(str(tpath), h)}")
            else:
                peers_n = len(sst.get("peers") or [])
                add(
                    "PASS",
                    "sync",
                    f"Encrypted {sst.get('backend')} sync configured ({peers_n} peer(s), key {sst.get('key_id')})",
                )
        else:
            add("INFO", "sync", "Encrypted folder/Git backup sync not configured (optional: `claude-hub sync init <dir>`)")
    except Exception as exc:  # noqa: BLE001
        add("WARN", "sync", f"Sync status check failed: {exc}")

    # 8. Shell integration
    if IS_WINDOWS:
        loader = shared / "shell/claude.ps1"
        hooked = False
        for prof in powershell_profile_paths(h):
            try:
                if prof.is_file() and rc_hook_present(prof.read_text(encoding="utf-8", errors="replace"), "claude.ps1"):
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
    else:
        hooks = {
            h / ".config/fish/config.fish": "claude.fish",
            h / ".zshrc": "claude.zsh",
            h / ".bashrc": "claude.bash",
            h / ".bash_profile": "claude.bash",
        }
        conf_d = h / ".config/fish/conf.d"
        if conf_d.is_dir():
            hooks.update({p: "claude.fish" for p in conf_d.glob("*.fish")})
        hooked_in: list[str] = []
        for rc, loader_name in hooks.items():
            try:
                if rc.is_file() and rc_hook_present(rc.read_text(encoding="utf-8", errors="replace"), loader_name):
                    hooked_in.append(short_path(str(rc), h))
            except OSError:
                continue
        if hooked_in:
            add("PASS", "shell", f"Shell functions loaded from {', '.join(hooked_in)}")
        else:
            add(
                "INFO",
                "shell",
                "Shell functions not installed (optional: `claude-hub init --install-shell`); without them a bare "
                "`claude` runs Claude Code directly, bypassing the hub launcher",
            )

    # 9. Merge backups kept by `claude-hub sync`
    backups = shared / MERGE_BACKUPS_DIR
    if backups.is_dir() and not is_link(backups):
        runs = sorted(p.name for p in backups.iterdir() if p.is_dir())
        if runs:
            add(
                "INFO",
                "backups",
                f"{len(runs)} merge backup(s) kept in {short_path(str(backups), h)} (latest {runs[-1]}); "
                "delete them once you have verified the merged data",
            )

    if probe:
        report.probes = probe_accounts_concurrent(reg.get("accounts", []), home=h)

    return report


def run_sync_doctor(reg: dict[str, Any], *, home: pathlib.Path | None = None) -> DoctorReport:
    """Deep end-to-end diagnostics for real-time Cloudflare cloud sync, daemon, outbox & identity."""
    h = home or resolve_home()
    report = DoctorReport()

    def add(level: str, category: str, message: str) -> None:
        report.checks.append(CheckResult(level=level, category=category, message=message))

    cfg = load_cloud_config(h)
    if not cfg or not cfg.get("url") or not cfg.get("device_token"):
        add(
            "INFO",
            "cloud",
            "Cloud sync is not configured. Run `claude-hub sync init https://<your-worker>.workers.dev` "
            "or `claude-hub sync join https://<your-worker>.workers.dev --code <chi_...>`.",
        )
    else:
        url = str(cfg["url"])
        add("PASS", "config", f"Coordinator URL: {url} (workspace '{cfg.get('workspace_id', 'default')}', device {cfg.get('device_id')})")
        # 1. Reachability (/health)
        try:
            hlth = cloud_health_check(url, timeout=8.0)
            add("PASS", "network", f"Coordinator /health OK (service={hlth.get('service')} v{hlth.get('version')})")
        except Exception as exc:  # noqa: BLE001
            add("FAIL", "network", f"Coordinator /health unreachable: {exc}")

        # 2. Device auth & enrollment (/v1/devices)
        try:
            devs = list_cloud_devices_remote(home=h)
            dlist = devs.get("devices") or []
            online = sum(1 for d in dlist if d.get("connected") and not d.get("revoked_at"))
            add("PASS", "auth", f"Device token authenticated ({online}/{len(dlist)} device(s) currently connected)")
        except Exception as exc:  # noqa: BLE001
            add("FAIL", "auth", f"Device authentication check failed: {exc}")

        # 3. Free-tier resource usage (/v1/metrics)
        try:
            m = fetch_cloud_metrics(home=h, timeout=8.0)
            req_pct = (float(m.get("today_billable_reqs_est", 0)) / max(1, float(m.get("free_tier_daily_req_limit", 100_000)))) * 100.0
            wr_pct = (float(m.get("today_sql_writes_est", 0)) / max(1, float(m.get("free_tier_daily_sql_write_limit", 100_000)))) * 100.0
            mb = float(m.get("sqlite_bytes", 0)) / (1024 * 1024)
            lvl = "WARN" if max(req_pct, wr_pct) >= 80.0 else "PASS"
            add(
                lvl,
                "quota",
                f"Cloudflare Free tier: {m.get('today_billable_reqs_est', 0)}/{m.get('free_tier_daily_req_limit', 100_000)} "
                f"reqs ({req_pct:.1f}%), {m.get('today_sql_writes_est', 0)}/{m.get('free_tier_daily_sql_write_limit', 100_000)} "
                f"SQL writes ({wr_pct:.1f}%), {mb:.2f} MB / 5120 MB storage",
            )
        except Exception as exc:  # noqa: BLE001
            add("WARN", "quota", f"Could not fetch coordinator metrics: {exc}")

        # 4. Local sync daemon & outbox health
        st = get_sync_daemon_status(h, query_ipc=True)
        outbox = st.get("outbox") or {}
        if st.get("daemon_running") and st.get("connected"):
            rtt = f" (RTT {st['rtt_ms']:.1f}ms)" if st.get("rtt_ms") is not None else ""
            add("PASS", "daemon", f"Sync daemon running (pid {st['daemon_pid']}, connected{rtt}, head seq #{st.get('head_seq', 0)})")
        elif st.get("daemon_running"):
            add("WARN", "daemon", f"Sync daemon running (pid {st['daemon_pid']}) but state={st.get('state')}: {st.get('last_error') or 'connecting'}")
        else:
            add("WARN", "daemon", "Sync daemon is not running (`claude-hub sync daemon start` or auto-starts on next run)")
        pend = int(outbox.get("pending_total", 0))
        failed = int(outbox.get("failed", 0))
        if failed > 0:
            add("WARN", "outbox", f"{pend} pending outbox event(s), {failed} retrying after error")
        else:
            add("PASS", "outbox", f"{pend} pending outbox event(s) ({outbox.get('acked', 0)} acknowledged)")

    # 5. Global account identity mapping check
    try:
        diag = inspect_identity_diagnostics(reg, home=h)
        ver_n = sum(1 for i in diag["local_identities"] if i["verification_level"] == "verified")
        conf_n = sum(1 for i in diag["local_identities"] if i["verification_level"] == "confirmed")
        unv_n = sum(1 for i in diag["local_identities"] if i["verification_level"] == "unverified")
        add("PASS", "identity", f"Local profiles: {ver_n} verified, {conf_n} confirmed, {unv_n} local-only")
        for col in diag["collisions"]:
            add("WARN", "identity", col["message"])
        for s in diag["suggestions"]:
            add("INFO", "identity", f"Suggested link: `{s['command']}` ({s['reason']})")
    except Exception as exc:  # noqa: BLE001
        add("WARN", "identity", f"Identity check failed: {exc}")

    # 6. Optional encrypted folder/git backup sync
    sst = sync_status(h)
    if sst.get("configured"):
        add("PASS", "backup", f"Optional encrypted {sst.get('backend')} sync active at {short_path(str(sst.get('target') or ''), h)}")

    return report
