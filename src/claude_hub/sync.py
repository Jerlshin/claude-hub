"""Idempotent multi-account synchronization: symlinks, tmpdir, wrappers, and shell loaders."""

from __future__ import annotations

import importlib.resources
import json
import os
import pathlib
import shlex
import shutil
from dataclasses import dataclass, field
from typing import Any

from claude_hub.paths import (
    atomic_write_text,
    bin_dir,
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
        }


def _read_profile_launcher_asset() -> str:
    ref = importlib.resources.files("claude_hub").joinpath("assets/claude-profile.sh")
    return ref.read_text(encoding="utf-8")


def install_profile_launcher(home: pathlib.Path | None = None) -> pathlib.Path:
    h = home or resolve_home()
    bdir = bin_dir(h)
    bdir.mkdir(parents=True, exist_ok=True)
    target = bdir / "claude-profile"
    atomic_write_text(target, _read_profile_launcher_asset(), mode=0o755)
    return target


def _safe_merge_and_link_dir(link: pathlib.Path, target: pathlib.Path) -> tuple[bool, int]:
    """Merge local directory contents non-destructively into ``target``, then replace with symlink.

    Returns ``(changed, merged_file_count)``.
    """
    if link.is_symlink():
        if pathlib.Path(os.readlink(link)) == target:
            return False, 0
        link.unlink()
        os.symlink(str(target), str(link))
        return True, 0

    merged = 0
    if link.exists():
        if not link.is_dir():
            raise RuntimeError(f"Expected directory at {link}, found non-directory")
        for root, _, files in os.walk(link):
            rel = pathlib.Path(root).relative_to(link)
            dst_dir = target / rel
            dst_dir.mkdir(parents=True, exist_ok=True)
            for fn in files:
                sf = pathlib.Path(root) / fn
                df = dst_dir / fn
                if sf.is_symlink():
                    continue
                if not df.exists() or sf.stat().st_mtime > df.stat().st_mtime:
                    shutil.copy2(sf, df)
                    merged += 1
        # Verify every regular file was safely copied before swapping
        for root, _, files in os.walk(link):
            rel = pathlib.Path(root).relative_to(link)
            for fn in files:
                sf = pathlib.Path(root) / fn
                if not sf.is_symlink() and not (target / rel / fn).exists():
                    raise RuntimeError(f"Merge verification failed for {target / rel / fn}")
        bak = link.parent / f".{link.name}.claude-hub-bak"
        if bak.exists():
            shutil.rmtree(bak)
        link.rename(bak)
        try:
            os.symlink(str(target), str(link))
        except Exception:
            bak.rename(link)
            raise
        shutil.rmtree(bak)
        return True, merged

    os.symlink(str(target), str(link))
    return True, 0


def _safe_merge_and_link_file(link: pathlib.Path, target: pathlib.Path) -> bool:
    if link.is_symlink():
        if pathlib.Path(os.readlink(link)) == target:
            return False
        link.unlink()
        os.symlink(str(target), str(link))
        return True

    if link.exists():
        if not target.exists() or target.stat().st_size == 0:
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
                with target.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(extra) + "\n")
        bak = link.parent / f".{link.name}.claude-hub-bak"
        link.rename(bak)
        try:
            os.symlink(str(target), str(link))
        except Exception:
            bak.rename(link)
            raise
        bak.unlink(missing_ok=True)
        return True

    os.symlink(str(target), str(link))
    return True


def generate_shell_loaders(reg: dict[str, Any], *, home: pathlib.Path | None = None) -> list[str]:
    h = home or resolve_home()
    bdir = bin_dir(h)
    shared = pathlib.Path(reg["shared_dir"])
    shell_dir = shared / "shell"
    ensure_private_real_dir(shell_dir)

    bdir_s = str(bdir)
    hub_bin = str(bdir / "claude-hub")

    # 1. Fish loader
    fish_lines = [
        "# Auto-generated by `claude-hub sync` — do not edit by hand.",
        "# Zero tokens stored here; auth is decoupled per profile in `claude-profile`.",
        f"fish_add_path -p {shlex.quote(bdir_s)}",
        "",
    ]
    for acc in reg["accounts"]:
        cmd = acc["command"]
        wrapper = str(bdir / acc["wrapper"])
        email = acc.get("email", "")
        fish_lines.extend(
            [
                f"# {acc['name']}" + (f" ({email})" if email else ""),
                f"function {cmd} --wraps='claude'",
                f"    {shlex.quote(wrapper)} $argv",
                "end",
                "",
            ]
        )
    fish_lines.append("# Multi-account control & handoff shortcuts")
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        fish_lines.append(f"function {alias_name}; {shlex.quote(hub_bin)} {subcmd} $argv; end")
    fish_lines.append("")
    fish_path = shell_dir / "claude.fish"
    atomic_write_text(fish_path, "\n".join(fish_lines), mode=0o644)

    # 2. Zsh & Bash loaders (POSIX-compatible functions)
    def _posix_loader() -> str:
        lines = [
            "# Auto-generated by `claude-hub sync` — do not edit by hand.",
            "# Zero tokens stored here; auth is decoupled per profile in `claude-profile`.",
            f'case ":$PATH:" in *":{bdir_s}:"*) ;; *) export PATH="{bdir_s}:$PATH" ;; esac',
            "",
        ]
        for acc in reg["accounts"]:
            cmd = acc["command"]
            wrapper = str(bdir / acc["wrapper"])
            email = acc.get("email", "")
            lines.extend(
                [
                    f"# {acc['name']}" + (f" ({email})" if email else ""),
                    f"{cmd}() {{",
                    f'  {shlex.quote(wrapper)} "$@"',
                    "}",
                    "",
                ]
            )
        lines.append("# Multi-account control & handoff shortcuts")
        for alias_name, subcmd in CONVENIENCE_WRAPPERS:
            lines.append(f'{alias_name}() {{ {shlex.quote(hub_bin)} {subcmd} "$@"; }}')
        lines.append("")
        return "\n".join(lines)

    zsh_path = shell_dir / "claude.zsh"
    bash_path = shell_dir / "claude.bash"
    posix_src = _posix_loader()
    atomic_write_text(zsh_path, posix_src, mode=0o644)
    atomic_write_text(bash_path, posix_src, mode=0o644)

    return [str(fish_path), str(zsh_path), str(bash_path)]


def install_shell_rc_hooks(
    reg: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    shells: list[str] | None = None,
) -> list[str]:
    """Idempotently add the loader source block to Fish/Zsh/Bash RC files."""
    h = home or resolve_home()
    shared = pathlib.Path(reg["shared_dir"])
    targets = shells or ["fish", "zsh", "bash"]
    updated: list[str] = []

    specs = {
        "fish": (
            h / ".config/fish/config.fish",
            f'{shared}/shell/claude.fish',
            (
                "\n# Claude initializations (managed via `claude-hub sync`)\n"
                'if test -f "$HOME/.claude-shared/shell/claude.fish"\n'
                '    source "$HOME/.claude-shared/shell/claude.fish"\n'
                "end\n"
            ),
        ),
        "zsh": (
            h / ".zshrc",
            "claude-shared/shell/claude.zsh",
            (
                "\n# Claude initializations (managed via `claude-hub sync`)\n"
                'if [[ -f "$HOME/.claude-shared/shell/claude.zsh" ]]; then\n'
                '  source "$HOME/.claude-shared/shell/claude.zsh"\n'
                "fi\n"
            ),
        ),
        "bash": (
            h / ".bashrc",
            "claude-shared/shell/claude.bash",
            (
                "\n# Claude initializations (managed via `claude-hub sync`)\n"
                'if [ -f "$HOME/.claude-shared/shell/claude.bash" ]; then\n'
                '  . "$HOME/.claude-shared/shell/claude.bash"\n'
                "fi\n"
            ),
        ),
    }

    for sh in targets:
        if sh not in specs:
            continue
        rc_path, marker, snippet = specs[sh]
        if not rc_path.exists():
            # Only create RC file if the user explicitly requested that shell
            if shells is None:
                continue
            rc_path.parent.mkdir(parents=True, exist_ok=True)
            rc_path.write_text("", encoding="utf-8")
        cur = rc_path.read_text(encoding="utf-8", errors="replace")
        if marker in cur or f"claude.{sh}" in cur:
            continue
        with rc_path.open("a", encoding="utf-8") as fh:
            fh.write(snippet)
        updated.append(str(rc_path))

    return updated


def sync_all(
    reg: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    update_settings_env: bool = True,
    clone_legacy_tmp: bool = False,
) -> SyncReport:
    """Idempotently enforce shared dirs, symlinks, tmpdir, wrappers, and shell loaders."""
    h = home or resolve_home()
    bdir = bin_dir(h)
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])
    report = SyncReport()

    shared.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_private_real_dir(tmpdir)

    # Optionally seed persistent tmpdir from /private/tmp/claude-<uid> (APFS CoW on macOS)
    if clone_legacy_tmp:
        lroot = legacy_tmp_root()
        if lroot.is_dir():
            dst_root = tmpdir / f"claude-{os.getuid()}"
            ensure_private_real_dir(dst_root)
            for item in lroot.iterdir():
                dst_item = dst_root / item.name
                if dst_item.exists():
                    continue
                if item.is_dir():
                    report.tmp_cloned_files += copy_tree_cow(item, dst_item)
                elif item.is_file() and not item.is_symlink():
                    try:
                        shutil.copy2(item, dst_item)
                        report.tmp_cloned_files += 1
                    except OSError:
                        pass

    for sub in reg["shared_subdirs"]:
        d = shared / sub
        if not d.exists():
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(d, 0o700)
    for fn in reg.get("shared_files", []):
        fp = shared / fn
        if not fp.exists():
            fp.touch(mode=0o600)

    profile_launcher = install_profile_launcher(h)
    hub_bin = bdir / "claude-hub"

    md_target_str = reg.get("claude_md_target")
    md_target = pathlib.Path(md_target_str) if md_target_str else None

    for acc in reg.get("accounts", []):
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        cdir.mkdir(mode=0o700, parents=True, exist_ok=True)

        # Shared subdirectories
        for sub in reg["shared_subdirs"]:
            changed, merged = _safe_merge_and_link_dir(cdir / sub, shared / sub)
            if changed:
                report.links_created += 1
            report.files_merged += merged

        # Shared files
        for fn in reg.get("shared_files", []):
            if _safe_merge_and_link_file(cdir / fn, shared / fn):
                report.links_created += 1

        # Canonical CLAUDE.md (if configured and target exists)
        if md_target and md_target.exists():
            cmd_link = cdir / "CLAUDE.md"
            if not (cmd_link.is_symlink() and pathlib.Path(os.readlink(cmd_link)) == md_target):
                if cmd_link.is_symlink():
                    cmd_link.unlink()
                    os.symlink(str(md_target), str(cmd_link))
                    report.links_created += 1
                elif not cmd_link.exists():
                    os.symlink(str(md_target), str(cmd_link))
                    report.links_created += 1

        # Tighten oauth_token / meta permissions if present
        for secret_name in ("oauth_token", "oauth_token.meta"):
            sf = cdir / secret_name
            if sf.is_file():
                os.chmod(sf, 0o600)

        # Ensure settings.json env contains CLAUDE_CODE_TMPDIR
        sp = cdir / "settings.json"
        if update_settings_env and sp.is_file():
            try:
                sdata = json.loads(sp.read_text(encoding="utf-8"))
                env_map = sdata.setdefault("env", {})
                if env_map.get("CLAUDE_CODE_TMPDIR") != str(tmpdir):
                    env_map["CLAUDE_CODE_TMPDIR"] = str(tmpdir)
                    atomic_write_text(sp, json.dumps(sdata, indent=2) + "\n")
                    report.settings_updated += 1
            except Exception as exc:
                report.warnings.append(f"Could not update {sp}: {exc}")

        # Write thin executable wrapper
        wp = bdir / acc["wrapper"]
        wrapper_src = (
            "#!/bin/sh\n"
            f"# Auto-generated by `claude-hub sync` for account '{name}'\n"
            f'exec {shlex.quote(str(profile_launcher))} {shlex.quote(name)} "$@"\n'
        )
        atomic_write_text(wp, wrapper_src, mode=0o755)
        report.wrappers_written += 1
        report.accounts_synced += 1

    # Write convenience subcommand wrappers in bin_dir
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        ap = bdir / alias_name
        src = (
            "#!/bin/sh\n"
            "# Auto-generated by `claude-hub sync`\n"
            f'exec {shlex.quote(str(hub_bin))} {shlex.quote(subcmd)} "$@"\n'
        )
        atomic_write_text(ap, src, mode=0o755)
        report.wrappers_written += 1

    # Backward-compatible setup-1yr-token.sh shim delegating to `claude-hub token`
    token_shim = shared / "setup-1yr-token.sh"
    shim_src = (
        "#!/bin/sh\n"
        "# Managed by `claude-hub sync` — delegates to `claude-hub token`\n"
        f'exec {shlex.quote(str(hub_bin))} token "$@"\n'
    )
    atomic_write_text(token_shim, shim_src, mode=0o755)

    # Tighten permissions on local router state if initialized
    rdir = shared / "router"
    if rdir.is_dir() and not rdir.is_symlink():
        os.chmod(rdir, 0o700)
        for fn in ("secret", "endpoint", "config.json", "state.json", "routes.json", "router.log", "router.lock"):
            rf = rdir / fn
            if rf.is_file():
                os.chmod(rf, 0o600)

    report.shell_loaders = generate_shell_loaders(reg, home=h)
    return report
