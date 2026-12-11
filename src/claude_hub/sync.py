"""Idempotent multi-account synchronization: shared links, tmpdir, wrappers, and shell loaders.

Works on macOS, Linux and Windows:

* Shared directories are symlinks (POSIX, or Windows with Developer Mode) and fall back to
  NTFS junctions on Windows without symlink privilege.
* The shared ``history.jsonl`` is a symlink or, on Windows, a hard link.
* Account wrappers are ``/bin/sh`` scripts on POSIX and ``.cmd`` files on Windows.
* Shell loaders are generated for fish, zsh, bash and PowerShell.
"""

from __future__ import annotations

import contextlib
import importlib.resources
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any

from claude_hub.compat import (
    IS_WINDOWS,
    file_link_ok,
    is_link,
    link_points_to,
    make_dir_link,
    make_file_link,
    read_link,
    remove_link,
    safe_rmtree,
    same_path,
    secure_chmod,
    win_long_path,
)
from claude_hub.config import detect_hub_command
from claude_hub.paths import (
    account_wrapper_path,
    atomic_write_text,
    bin_dir,
    claude_tmp_roots,
    copy_tree_cow,
    ensure_private_real_dir,
    legacy_tmp_root,
    resolve_home,
)

CONVENIENCE_WRAPPERS: tuple[tuple[str, str], ...] = (
    ("claude-pool", "pool"),
    ("claude-accounts", "status"),
    ("claude-usage", "usage"),
    ("claude-sessions", "sessions"),
    ("claude-switch", "switch"),
    ("claude-router", "router"),
    ("claude-handoff", "handoff"),
    ("claude-adopt", "adopt"),
    ("claude-stop", "stop"),
)

SUPPORTED_RC_SHELLS: tuple[str, ...] = ("fish", "zsh", "bash", "powershell")
RC_HEADER = "# Claude initializations (managed via `claude-hub sync`)"


@dataclass
class SyncReport:
    accounts_synced: int = 0
    links_created: int = 0
    files_merged: int = 0
    tmp_cloned_files: int = 0
    settings_updated: int = 0
    wrappers_written: int = 0
    shell_loaders: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    link_kinds: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accounts_synced": self.accounts_synced,
            "links_created": self.links_created,
            "files_merged": self.files_merged,
            "tmp_cloned_files": self.tmp_cloned_files,
            "settings_updated": self.settings_updated,
            "wrappers_written": self.wrappers_written,
            "shell_loaders": self.shell_loaders,
            "warnings": self.warnings,
            "link_kinds": self.link_kinds,
        }

    def _count_link(self, kind: str) -> None:
        self.links_created += 1
        self.link_kinds[kind] = self.link_kinds.get(kind, 0) + 1


# ---------------------------------------------------------------------------
# Launchers
# ---------------------------------------------------------------------------


def _read_profile_launcher_asset() -> str:
    ref = importlib.resources.files("claude_hub").joinpath("assets/claude-profile.sh")
    return ref.read_text(encoding="utf-8")


def _cmd_quote(arg: str) -> str:
    """Quote one argument for a generated ``.cmd`` file line."""
    if arg and not any(c in arg for c in ' \t"&|<>^%()'):
        return arg
    return '"' + arg.replace('"', '""').replace("%", "%%") + '"'


def _cmd_script(comment: str, argv: list[str]) -> str:
    line = " ".join(_cmd_quote(a) for a in argv)
    return (
        "@echo off\r\n"
        f"rem {comment}\r\n"
        "setlocal\r\n"
        f"{line} %*\r\n"
        "exit /b %ERRORLEVEL%\r\n"
    )


def _sh_script(comment: str, argv: list[str], exports: dict[str, str] | None = None) -> str:
    lines = ["#!/bin/sh", f"# {comment}"]
    for key, val in (exports or {}).items():
        lines.append(f"{key}={shlex.quote(val)}; export {key}")
    lines.append("exec " + " ".join(shlex.quote(a) for a in argv) + ' "$@"')
    return "\n".join(lines) + "\n"


def _hub_exports(hub_cmd: list[str]) -> dict[str, str]:
    """Env vars that let the POSIX launcher find claude-hub regardless of install method."""
    if len(hub_cmd) == 1:
        return {"CLAUDE_HUB_EXE": hub_cmd[0]}
    return {"CLAUDE_HUB_PYTHON": hub_cmd[0]}


def install_profile_launcher(home: pathlib.Path | None = None) -> pathlib.Path:
    """Install ``claude-profile`` (``/bin/sh`` on POSIX, ``claude-profile.cmd`` on Windows)."""
    h = home or resolve_home()
    bdir = bin_dir(h)
    bdir.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        target = bdir / "claude-profile.cmd"
        hub_cmd = detect_hub_command(h)
        atomic_write_text(
            target,
            _cmd_script("claude-profile: managed by `claude-hub sync`", [*hub_cmd, "launch"]),
            newline="",
        )
        return target
    target = bdir / "claude-profile"
    atomic_write_text(target, _read_profile_launcher_asset(), mode=0o755)
    return target


def write_account_wrapper(
    acc: dict[str, Any],
    *,
    bdir: pathlib.Path,
    profile_launcher: pathlib.Path,
    hub_cmd: list[str],
) -> pathlib.Path:
    name = str(acc["name"])
    wp = account_wrapper_path(bdir, str(acc["wrapper"]))
    comment = f"Auto-generated by `claude-hub sync` for account '{name}'"
    if IS_WINDOWS:
        atomic_write_text(wp, _cmd_script(comment, [*hub_cmd, "launch", name]), newline="")
    else:
        src = _sh_script(comment, [str(profile_launcher), name], exports=_hub_exports(hub_cmd))
        atomic_write_text(wp, src, mode=0o755)
    return wp


def write_convenience_wrappers(bdir: pathlib.Path, hub_cmd: list[str]) -> int:
    count = 0
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        comment = "Auto-generated by `claude-hub sync`"
        if IS_WINDOWS:
            atomic_write_text(
                bdir / f"{alias_name}.cmd", _cmd_script(comment, [*hub_cmd, subcmd]), newline=""
            )
        else:
            atomic_write_text(bdir / alias_name, _sh_script(comment, [*hub_cmd, subcmd]), mode=0o755)
        count += 1
    return count


# ---------------------------------------------------------------------------
# Shared links
# ---------------------------------------------------------------------------


def _copy_entry_preserving_links(src: pathlib.Path, dst: pathlib.Path) -> bool:
    """Copy a symlink as a symlink (never its target) if ``dst`` is free. Returns True if copied."""
    if dst.exists() or is_link(dst):
        return False
    tgt = read_link(src)
    if tgt is None:
        return False
    try:
        if src.is_dir():
            make_dir_link(dst, tgt)
        else:
            os.symlink(str(tgt), str(dst))
        return True
    except OSError:
        return False


def _safe_merge_and_link_dir(link: pathlib.Path, target: pathlib.Path) -> tuple[bool, int, str | None]:
    """Merge local directory contents non-destructively into ``target``, then replace with a link.

    Returns ``(changed, merged_file_count, link_kind)``.
    """
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    if is_link(link):
        if link_points_to(link, target):
            return False, 0, None
        remove_link(link)
        return True, 0, make_dir_link(link, target)

    merged = 0
    if link.exists():
        if not link.is_dir():
            raise RuntimeError(f"Expected directory at {link}, found non-directory")
        src_walk = pathlib.Path(win_long_path(link))
        dst_walk = pathlib.Path(win_long_path(target))
        for root, dirs, files in os.walk(src_walk, followlinks=False):
            rel = pathlib.Path(root).relative_to(src_walk)
            dst_dir = dst_walk / rel
            dst_dir.mkdir(parents=True, exist_ok=True)
            for d in dirs:
                sd = pathlib.Path(root) / d
                if is_link(sd) and _copy_entry_preserving_links(sd, dst_dir / d):
                    merged += 1
            for fn in files:
                sf = pathlib.Path(root) / fn
                df = dst_dir / fn
                if is_link(sf):
                    if _copy_entry_preserving_links(sf, df):
                        merged += 1
                    continue
                if not df.exists() or sf.stat().st_mtime > df.stat().st_mtime:
                    shutil.copy2(sf, df)
                    merged += 1
        # Verify every regular file was safely copied before swapping
        for root, _, files in os.walk(src_walk, followlinks=False):
            rel = pathlib.Path(root).relative_to(src_walk)
            for fn in files:
                sf = pathlib.Path(root) / fn
                if not is_link(sf) and not (dst_walk / rel / fn).exists():
                    raise RuntimeError(f"Merge verification failed for {target / rel / fn}")
        bak = link.parent / f".{link.name}.claude-hub-bak"
        if bak.exists() or is_link(bak):
            safe_rmtree(bak)
        link.rename(bak)
        try:
            kind = make_dir_link(link, target)
        except Exception:
            bak.rename(link)
            raise
        safe_rmtree(bak)
        return True, merged, kind

    return True, 0, make_dir_link(link, target)


def _safe_merge_and_link_file(link: pathlib.Path, target: pathlib.Path) -> tuple[bool, str | None]:
    if not target.exists():
        target.touch(mode=0o600)
    if file_link_ok(link, target):
        return False, None
    if is_link(link):
        remove_link(link)
        return True, make_file_link(link, target)

    if link.exists():
        if target.stat().st_size == 0:
            shutil.copy2(link, target)
        elif link.stat().st_size > 0 and link.name == "history.jsonl":
            # Append unique lines non-destructively when unifying an unlinked history.jsonl
            existing = set(target.read_text(encoding="utf-8", errors="replace").splitlines())
            extra = [
                ln
                for ln in link.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln and ln not in existing
            ]
            if extra:
                with target.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write("\n".join(extra) + "\n")
        bak = link.parent / f".{link.name}.claude-hub-bak"
        bak.unlink(missing_ok=True)
        link.rename(bak)
        try:
            kind = make_file_link(link, target)
        except Exception:
            bak.rename(link)
            raise
        bak.unlink(missing_ok=True)
        return True, kind

    return True, make_file_link(link, target)


def _link_claude_md(link: pathlib.Path, md_target: pathlib.Path) -> str | None:
    """Point a profile's CLAUDE.md at the canonical file (never overwrites a real local file)."""
    if file_link_ok(link, md_target):
        return None
    if is_link(link):
        remove_link(link)
    elif link.exists():
        return None
    return make_file_link(link, md_target)


# ---------------------------------------------------------------------------
# Shell loaders
# ---------------------------------------------------------------------------


def _ps_quote(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def msys_path(path: str) -> str:
    """Convert ``C:\\Tools\\bin`` to Git Bash/MSYS form ``/c/Tools/bin`` (PATH entries must not contain ``:``)."""
    m = re.match(r"^([A-Za-z]):[\\/]?(.*)$", path)
    if not m:
        return path.replace("\\", "/")
    rest = m.group(2).replace("\\", "/")
    return f"/{m.group(1).lower()}/{rest}".rstrip("/") or "/"


def _account_invocation(acc: dict[str, Any], bdir: pathlib.Path, hub_cmd: list[str]) -> list[str]:
    """argv prefix a shell function uses to launch ``acc``."""
    if IS_WINDOWS:
        return [*hub_cmd, "launch", str(acc["name"])]
    return [str(account_wrapper_path(bdir, str(acc["wrapper"])))]


def generate_shell_loaders(reg: dict[str, Any], *, home: pathlib.Path | None = None) -> list[str]:
    h = home or resolve_home()
    bdir = bin_dir(h)
    shared = pathlib.Path(reg["shared_dir"])
    shell_dir = shared / "shell"
    ensure_private_real_dir(shell_dir)
    hub_cmd = detect_hub_command(h)
    bdir_s = str(bdir)
    header = [
        "# Auto-generated by `claude-hub sync` — do not edit by hand.",
        "# Zero tokens stored here; auth is decoupled per profile by the claude-hub launcher.",
    ]

    def sh_join(argv: list[str]) -> str:
        return " ".join(shlex.quote(a) for a in argv)

    # 1. Fish loader
    fish_lines = [*header, f"fish_add_path -p {shlex.quote(bdir_s)}", ""]
    for acc in reg["accounts"]:
        email = acc.get("email", "")
        fish_lines.extend(
            [
                f"# {acc['name']}" + (f" ({email})" if email else ""),
                f"function {acc['command']} --wraps='claude'",
                f"    {sh_join(_account_invocation(acc, bdir, hub_cmd))} $argv",
                "end",
                "",
            ]
        )
    fish_lines.append("# Multi-account control & handoff shortcuts")
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        fish_lines.append(f"function {alias_name}; {sh_join([*hub_cmd, subcmd])} $argv; end")
    fish_lines.append("")
    fish_path = shell_dir / "claude.fish"
    atomic_write_text(fish_path, "\n".join(fish_lines), mode=0o644, newline="\n")

    # 2. Zsh & Bash loaders (POSIX-compatible functions; also valid in Git Bash on Windows)
    posix_bdir = msys_path(bdir_s) if IS_WINDOWS else bdir_s
    lines = [
        *header,
        f'case ":$PATH:" in *":{posix_bdir}:"*) ;; *) export PATH="{posix_bdir}:$PATH" ;; esac',
        "",
    ]
    for acc in reg["accounts"]:
        email = acc.get("email", "")
        lines.extend(
            [
                f"# {acc['name']}" + (f" ({email})" if email else ""),
                f"{acc['command']}() {{",
                f'  {sh_join(_account_invocation(acc, bdir, hub_cmd))} "$@"',
                "}",
                "",
            ]
        )
    lines.append("# Multi-account control & handoff shortcuts")
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        lines.append(f'{alias_name}() {{ {sh_join([*hub_cmd, subcmd])} "$@"; }}')
    lines.append("")
    posix_src = "\n".join(lines)
    zsh_path = shell_dir / "claude.zsh"
    bash_path = shell_dir / "claude.bash"
    atomic_write_text(zsh_path, posix_src, mode=0o644, newline="\n")
    atomic_write_text(bash_path, posix_src, mode=0o644, newline="\n")

    # 3. PowerShell loader (Windows PowerShell 5.1 and PowerShell 7+ on any OS)
    # PowerShell parses unquoted comma-separated tokens passed to a function (e.g.
    # `claude-pool -a default,stockstar` or `claude --allowedTools Bash,Read`) as an
    # Object[] element in $args; splatting @args directly flattens that array into separate
    # native arguments. Rejoin array elements so comma lists stay a single argument.
    def ps_call(argv: list[str]) -> str:
        cmd = "& " + " ".join(_ps_quote(a) for a in argv) + " @__a"
        return (
            "$__a = __claudeHubArgs $args; "
            f"if ($MyInvocation.ExpectingInput) {{ $input | {cmd} }} else {{ {cmd} }}"
        )

    ps_lines = [
        *header,
        f"$__claudeHubBin = {_ps_quote(bdir_s)}",
        "$__claudeHubSep = [System.IO.Path]::PathSeparator",
        "if (-not (($env:PATH -split [regex]::Escape($__claudeHubSep)) -contains $__claudeHubBin)) {",
        "    $env:PATH = $__claudeHubBin + $__claudeHubSep + $env:PATH",
        "}",
        "",
        "function global:__claudeHubArgs([object[]]$RawArgs) {",
        "    $out = [System.Collections.Generic.List[string]]::new()",
        "    foreach ($x in $RawArgs) {",
        "        if ($x -is [array]) { [void]$out.Add(($x -join ',')) }",
        "        elseif ($null -ne $x) { [void]$out.Add([string]$x) }",
        "    }",
        "    return ,$out.ToArray()",
        "}",
        "",
    ]
    for acc in reg["accounts"]:
        email = acc.get("email", "")
        ps_lines.extend(
            [
                f"# {acc['name']}" + (f" ({email})" if email else ""),
                f"function global:{acc['command']} {{ {ps_call(_account_invocation(acc, bdir, hub_cmd))} }}",
                "",
            ]
        )
    ps_lines.append("# Multi-account control & handoff shortcuts")
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        ps_lines.append(f"function global:{alias_name} {{ {ps_call([*hub_cmd, subcmd])} }}")
    ps_lines.append("")
    ps_path = shell_dir / "claude.ps1"
    atomic_write_text(ps_path, "\n".join(ps_lines), mode=0o644, newline="\r\n" if IS_WINDOWS else "\n")

    return [str(fish_path), str(zsh_path), str(bash_path), str(ps_path)]


def _default_powershell_profiles(home: pathlib.Path) -> list[pathlib.Path]:
    if IS_WINDOWS:
        return [
            home / "Documents" / "PowerShell" / "profile.ps1",  # PowerShell 7+
            home / "Documents" / "WindowsPowerShell" / "profile.ps1",  # Windows PowerShell 5.1
        ]
    return [home / ".config" / "powershell" / "profile.ps1"]


def powershell_profile_paths(home: pathlib.Path) -> list[pathlib.Path]:
    """Best-effort CurrentUserAllHosts profile paths for installed PowerShell editions.

    PowerShell itself is asked for ``$PROFILE`` (it honors OneDrive-redirected Documents folders)
    only for the real account home. With ``CLAUDE_HUB_HOME`` or any other home, the paths are derived
    from ``home`` so custom installations and tests never touch the user's real PowerShell profile.
    """
    if os.environ.get("CLAUDE_HUB_HOME") or not same_path(home, resolve_home()):
        return _default_powershell_profiles(home)
    found: list[pathlib.Path] = []
    for exe in ("pwsh", "powershell"):
        if not shutil.which(exe):
            continue
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run(
                [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "$PROFILE.CurrentUserAllHosts"],
                capture_output=True,
                text=True,
                timeout=15,
                stdin=subprocess.DEVNULL,
            ).stdout.strip()
            if out:
                p = pathlib.Path(out.splitlines()[-1].strip())
                if p not in found:
                    found.append(p)
    return found or _default_powershell_profiles(home)


def install_shell_rc_hooks(
    reg: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    shells: list[str] | None = None,
) -> list[str]:
    """Idempotently add the loader source block to fish/zsh/bash/PowerShell startup files.

    With ``shells=None`` only existing RC files are touched (default: fish/zsh/bash on POSIX,
    PowerShell on Windows). Explicitly requested shells get their RC file created if missing.
    """
    h = home or resolve_home()
    default_shells = ["powershell", "bash"] if IS_WINDOWS else ["fish", "zsh", "bash"]
    targets = [("powershell" if s == "pwsh" else s) for s in (shells or default_shells)]
    updated: list[str] = []

    specs: dict[str, tuple[list[pathlib.Path], str, str]] = {
        "fish": (
            [h / ".config/fish/config.fish"],
            "claude.fish",
            (
                f"\n{RC_HEADER}\n"
                'if test -f "$HOME/.claude-shared/shell/claude.fish"\n'
                '    source "$HOME/.claude-shared/shell/claude.fish"\n'
                "end\n"
            ),
        ),
        "zsh": (
            [h / ".zshrc"],
            "claude.zsh",
            (
                f"\n{RC_HEADER}\n"
                'if [[ -f "$HOME/.claude-shared/shell/claude.zsh" ]]; then\n'
                '  source "$HOME/.claude-shared/shell/claude.zsh"\n'
                "fi\n"
            ),
        ),
        "bash": (
            [h / ".bashrc"],
            "claude.bash",
            (
                f"\n{RC_HEADER}\n"
                'if [ -f "$HOME/.claude-shared/shell/claude.bash" ]; then\n'
                '  . "$HOME/.claude-shared/shell/claude.bash"\n'
                "fi\n"
            ),
        ),
        "powershell": (
            [],  # resolved lazily (spawning PowerShell is slow)
            "claude.ps1",
            (
                f"\n{RC_HEADER}\n"
                "$__claudeHubLoader = Join-Path $HOME '.claude-shared/shell/claude.ps1'\n"
                "if (Test-Path $__claudeHubLoader) { . $__claudeHubLoader }\n"
            ),
        ),
    }

    for sh in targets:
        if sh not in specs:
            continue
        rc_paths, marker, snippet = specs[sh]
        if sh == "powershell":
            rc_paths = powershell_profile_paths(h)
        for rc_path in rc_paths:
            try:
                if not rc_path.exists():
                    # Only create RC file if the user explicitly requested that shell
                    if shells is None:
                        continue
                    rc_path.parent.mkdir(parents=True, exist_ok=True)
                    rc_path.write_text("", encoding="utf-8")
                cur = rc_path.read_text(encoding="utf-8", errors="replace")
                if marker in cur:
                    continue
                with rc_path.open("a", encoding="utf-8") as fh:
                    fh.write(snippet)
                updated.append(str(rc_path))
            except OSError:
                continue

    return updated


# ---------------------------------------------------------------------------
# Full sync
# ---------------------------------------------------------------------------


def _clone_legacy_tmp(tmpdir: pathlib.Path, report: SyncReport) -> None:
    """Seed the persistent tmpdir from the OS temp root (APFS copy-on-write on macOS)."""
    lroot = legacy_tmp_root()
    dst_root = claude_tmp_roots(tmpdir)[0]
    if not lroot.is_dir() or lroot == dst_root:
        return
    ensure_private_real_dir(dst_root)
    try:
        items = list(lroot.iterdir())
    except OSError as exc:
        report.warnings.append(f"Could not read {lroot}: {exc}")
        return
    for item in items:
        dst_item = dst_root / item.name
        if dst_item.exists():
            continue
        try:
            if item.is_dir() and not is_link(item):
                report.tmp_cloned_files += copy_tree_cow(item, dst_item)
            elif item.is_file() and not is_link(item):
                shutil.copy2(item, dst_item)
                report.tmp_cloned_files += 1
        except OSError as exc:
            report.warnings.append(f"Could not clone {item}: {exc}")


def sync_all(
    reg: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    update_settings_env: bool = True,
    clone_legacy_tmp: bool = False,
) -> SyncReport:
    """Idempotently enforce shared dirs, links, tmpdir, wrappers, and shell loaders."""
    h = home or resolve_home()
    bdir = bin_dir(h)
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])
    report = SyncReport()

    shared.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_private_real_dir(tmpdir)
    bdir.mkdir(parents=True, exist_ok=True)

    if clone_legacy_tmp:
        _clone_legacy_tmp(tmpdir, report)

    for sub in reg["shared_subdirs"]:
        d = shared / sub
        if not d.exists():
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            secure_chmod(d, 0o700)
    for fn in reg.get("shared_files", []):
        fp = shared / fn
        if not fp.exists():
            fp.touch(mode=0o600)

    hub_cmd = detect_hub_command(h)
    profile_launcher = install_profile_launcher(h)

    md_target_str = reg.get("claude_md_target")
    md_target = pathlib.Path(md_target_str) if md_target_str else None

    for acc in reg.get("accounts", []):
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        cdir.mkdir(mode=0o700, parents=True, exist_ok=True)

        # Shared subdirectories
        for sub in reg["shared_subdirs"]:
            try:
                changed, merged, kind = _safe_merge_and_link_dir(cdir / sub, shared / sub)
            except (OSError, RuntimeError) as exc:
                report.warnings.append(f"{name}: could not link {sub}/ ({exc})")
                continue
            if changed and kind:
                report._count_link(kind)
            report.files_merged += merged

        # Shared files
        for fn in reg.get("shared_files", []):
            try:
                changed, kind = _safe_merge_and_link_file(cdir / fn, shared / fn)
            except OSError as exc:
                report.warnings.append(f"{name}: could not link {fn} ({exc})")
                continue
            if changed and kind:
                report._count_link(kind)

        # Canonical CLAUDE.md (if configured and target exists)
        if md_target and md_target.is_file():
            try:
                kind = _link_claude_md(cdir / "CLAUDE.md", md_target)
                if kind:
                    report._count_link(kind)
            except OSError as exc:
                report.warnings.append(f"{name}: could not link CLAUDE.md ({exc})")

        # Tighten oauth_token / meta permissions if present
        for secret_name in ("oauth_token", "oauth_token.meta"):
            sf = cdir / secret_name
            if sf.is_file():
                secure_chmod(sf, 0o600)

        # Ensure settings.json env contains CLAUDE_CODE_TMPDIR
        sp = cdir / "settings.json"
        if update_settings_env and sp.is_file():
            try:
                sdata = json.loads(sp.read_text(encoding="utf-8"))
                if not isinstance(sdata, dict):
                    raise ValueError("settings.json is not a JSON object")
                env_map = sdata.setdefault("env", {})
                if not isinstance(env_map, dict):
                    raise ValueError("settings.json 'env' is not an object")
                if env_map.get("CLAUDE_CODE_TMPDIR") != str(tmpdir):
                    env_map["CLAUDE_CODE_TMPDIR"] = str(tmpdir)
                    atomic_write_text(sp, json.dumps(sdata, indent=2) + "\n")
                    report.settings_updated += 1
            except Exception as exc:
                report.warnings.append(f"Could not update {sp}: {exc}")

        write_account_wrapper(acc, bdir=bdir, profile_launcher=profile_launcher, hub_cmd=hub_cmd)
        report.wrappers_written += 1
        report.accounts_synced += 1

    report.wrappers_written += write_convenience_wrappers(bdir, hub_cmd)

    # Backward-compatible setup-1yr-token.sh shim delegating to `claude-hub token` (POSIX only)
    if not IS_WINDOWS:
        atomic_write_text(
            shared / "setup-1yr-token.sh",
            _sh_script("Managed by `claude-hub sync` — delegates to `claude-hub token`", [*hub_cmd, "token"]),
            mode=0o755,
        )

    # Tighten permissions on local router state if initialized
    rdir = shared / "router"
    if rdir.is_dir() and not is_link(rdir):
        secure_chmod(rdir, 0o700)
        for fn in ("secret", "endpoint", "config.json", "state.json", "routes.json", "router.log", "router.lock"):
            rf = rdir / fn
            if rf.is_file():
                secure_chmod(rf, 0o600)

    report.shell_loaders = generate_shell_loaders(reg, home=h)
    if IS_WINDOWS and report.link_kinds.get("hardlink"):
        report.warnings.append(
            "history.jsonl was hard-linked (symlinks need Developer Mode on Windows); "
            "re-run `claude-hub sync` if Claude Code ever replaces the file."
        )
    return report
