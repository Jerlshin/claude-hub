"""Idempotent multi-account synchronization: shared links, tmpdir, wrappers, and shell loaders.

Works on macOS, Linux and Windows:

* Shared directories are symlinks (POSIX, or Windows with Developer Mode) and fall back to
  NTFS junctions on Windows without symlink privilege.
* The shared ``history.jsonl`` is a symlink or, on Windows, a hard link.
* Account wrappers are ``/bin/sh`` scripts on POSIX and ``.cmd`` files on Windows.
* Shell loaders are generated for fish, zsh, bash and PowerShell.

Merging existing profile data into the shared store never deletes anything: files whose name
already exists in the shared store with different content are kept beside it as
``<name>.conflict-<account>[-N]``, and whatever is left of the original profile directory is
moved to ``~/.claude-shared/.merge-backups/<UTC-timestamp>/<account>/<entry>``.
"""

from __future__ import annotations

import contextlib
import filecmp
import hashlib
import importlib.resources
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

from claude_hub import __version__
from claude_hub.compat import (
    IS_MACOS,
    IS_WINDOWS,
    file_link_ok,
    is_link,
    link_points_to,
    make_dir_link,
    make_file_link,
    paths_overlap,
    read_link,
    replace_link,
    same_path,
    secure_chmod,
    win_long_path,
)
from claude_hub.config import (
    RESERVED_BIN_NAMES,
    detect_hub_command,
    load_registry,
    registry_path,
)
from claude_hub.paths import (
    account_wrapper_path,
    atomic_write_text,
    bin_dir,
    claude_tmp_roots,
    copy_tree_cow,
    ensure_private_real_dir,
    legacy_tmp_root,
    resolve_home,
    shared_dir,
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

# Executable names in the bin dir that an account wrapper must never overwrite.
PROTECTED_BIN_NAMES: frozenset[str] = frozenset(RESERVED_BIN_NAMES | {n for n, _ in CONVENIENCE_WRAPPERS})

SUPPORTED_RC_SHELLS: tuple[str, ...] = ("fish", "zsh", "bash", "powershell")
RC_HEADER = "# Claude initializations (managed via `claude-hub sync`)"

# Version stamp written into every generated wrapper/loader (checked by `claude-hub doctor`).
STAMP_PREFIX = "claude-hub-version:"
STAMP_RE = re.compile(r"claude-hub-version:\s*(\S+)")
# Small file recording which claude-hub version + launcher asset generated the current files.
ASSET_STAMP_FILE = ".hub-version"
MERGE_BACKUPS_DIR = ".merge-backups"
LEGACY_TOKEN_SHIM = "setup-1yr-token.sh"
_MANAGED_MARKERS = ("claude-hub", "claude_hub")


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
    # Content conflicts resolved during merges ("<shared path>: <what was kept where>").
    conflicts: list[str] = field(default_factory=list)
    # Original profile entries moved to ~/.claude-shared/.merge-backups/... instead of deleting them.
    backups: list[str] = field(default_factory=list)
    # Accounts skipped entirely (unsafe config_dir etc.).
    skipped_accounts: list[str] = field(default_factory=list)
    # Generated files refreshed (launcher, wrappers, loaders).
    refreshed: list[str] = field(default_factory=list)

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
            "conflicts": self.conflicts,
            "backups": self.backups,
            "skipped_accounts": self.skipped_accounts,
            "refreshed": self.refreshed,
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


def launcher_asset_sha256() -> str:
    """SHA-256 of the packaged POSIX ``claude-profile`` launcher (as installed on disk)."""
    return hashlib.sha256(_read_profile_launcher_asset().encode("utf-8")).hexdigest()


def _is_managed_or_absent(path: pathlib.Path) -> bool:
    """True if ``path`` does not exist or is a small regular file generated by claude-hub."""
    if not os.path.lexists(path):
        return True
    if is_link(path) or not path.is_file():
        return False
    try:
        if path.stat().st_size > 65536:
            return False
        with open(path, encoding="utf-8", errors="ignore") as fh:
            head = fh.read(2048)
    except OSError:
        return False
    return any(m in head for m in _MANAGED_MARKERS)


def _write_managed(path: pathlib.Path, content: str, *, mode: int | None = None, newline: str | None = None) -> None:
    """Atomically (re)write a generated file, refusing to clobber anything claude-hub did not create."""
    if not _is_managed_or_absent(path):
        raise FileExistsError(f"Refusing to overwrite {path}: it was not generated by claude-hub")
    atomic_write_text(path, content, mode=mode, newline=newline)


def _cmd_quote(arg: str) -> str:
    """Quote one argument for a generated ``.cmd`` file line."""
    if arg and not any(c in arg for c in ' \t"&|<>^%()'):
        return arg
    return '"' + arg.replace('"', '""').replace("%", "%%") + '"'


def _cmd_script(comment: str, argv: list[str]) -> str:
    line = " ".join(_cmd_quote(a) for a in argv)
    return (
        "@echo off\r\n"
        f"rem {_one_line(comment)}\r\n"
        f"rem {STAMP_PREFIX} {__version__}\r\n"
        "setlocal\r\n"
        f"{line} %*\r\n"
        "exit /b %ERRORLEVEL%\r\n"
    )


def _one_line(text: str) -> str:
    """Collapse control characters so untrusted text can never break out of a comment line."""
    return re.sub(r"[\x00-\x1f\x7f]", " ", str(text))


def _sh_script(comment: str, argv: list[str], exports: dict[str, str] | None = None) -> str:
    lines = ["#!/bin/sh", f"# {_one_line(comment)}", f"# {STAMP_PREFIX} {__version__}"]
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
        _write_managed(
            target,
            _cmd_script("claude-profile: managed by `claude-hub sync`", [*hub_cmd, "launch"]),
            newline="",
        )
        return target
    target = bdir / "claude-profile"
    _write_managed(target, _read_profile_launcher_asset(), mode=0o755)
    return target


def write_account_wrapper(
    acc: dict[str, Any],
    *,
    bdir: pathlib.Path,
    profile_launcher: pathlib.Path,
    hub_cmd: list[str],
) -> pathlib.Path:
    name = str(acc["name"])
    wrapper_name = str(acc["wrapper"])
    if wrapper_name in PROTECTED_BIN_NAMES or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", wrapper_name):
        raise ValueError(f"Refusing to write wrapper {wrapper_name!r} for account {name!r} (reserved or unsafe name)")
    wp = account_wrapper_path(bdir, wrapper_name)
    comment = f"Auto-generated by `claude-hub sync` for account '{name}'"
    if IS_WINDOWS:
        _write_managed(wp, _cmd_script(comment, [*hub_cmd, "launch", name]), newline="")
    else:
        src = _sh_script(comment, [str(profile_launcher), name], exports=_hub_exports(hub_cmd))
        _write_managed(wp, src, mode=0o755)
    return wp


def write_convenience_wrappers(
    bdir: pathlib.Path, hub_cmd: list[str], report: SyncReport | None = None
) -> int:
    count = 0
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        comment = "Auto-generated by `claude-hub sync`"
        try:
            if IS_WINDOWS:
                _write_managed(bdir / f"{alias_name}.cmd", _cmd_script(comment, [*hub_cmd, subcmd]), newline="")
            else:
                _write_managed(bdir / alias_name, _sh_script(comment, [*hub_cmd, subcmd]), mode=0o755)
        except (OSError, ValueError) as exc:
            if report is None:
                raise
            report.warnings.append(str(exc))
            continue
        count += 1
    return count


# ---------------------------------------------------------------------------
# Non-destructive merging
# ---------------------------------------------------------------------------


def _utc_stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


@dataclass
class _MergeCtx:
    account: str
    report: SyncReport
    backup_root: pathlib.Path  # ~/.claude-shared/.merge-backups/<UTC-ts>
    merged: int = 0


def _default_ctx(target: pathlib.Path) -> _MergeCtx:
    return _MergeCtx(
        account="profile",
        report=SyncReport(),
        backup_root=target.parent / MERGE_BACKUPS_DIR / _utc_stamp(),
    )


def _same_device(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def _unique_path(path: pathlib.Path) -> pathlib.Path:
    if not os.path.lexists(path):
        return path
    n = 2
    while True:
        cand = path.with_name(f"{path.name}-{n}")
        if not os.path.lexists(cand):
            return cand
        n += 1


def _conflict_path(dst: pathlib.Path, label: str) -> pathlib.Path:
    return _unique_path(dst.with_name(f"{dst.name}.conflict-{label}"))


def _files_equal(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return filecmp.cmp(a, b, shallow=False)
    except OSError:
        return False


def _is_prefix_of(short: pathlib.Path, long: pathlib.Path) -> bool:
    """True if the bytes of ``short`` are a (non-strict) prefix of the bytes of ``long``."""
    try:
        remaining = os.path.getsize(short)
        if remaining > os.path.getsize(long):
            return False
        with open(short, "rb") as f1, open(long, "rb") as f2:
            while remaining > 0:
                n = min(1 << 20, remaining)
                c1, c2 = f1.read(n), f2.read(n)
                if not c1 or c1 != c2:
                    return False
                remaining -= len(c1)
        return True
    except OSError:
        return False


def _append_tail(src: pathlib.Path, dst: pathlib.Path) -> bool:
    """Append the bytes of ``src`` beyond ``len(dst)`` to ``dst`` (``dst`` must be a prefix of ``src``)."""
    start = os.path.getsize(dst)
    with open(src, "rb") as fin:
        fin.seek(start)
        tail = fin.read()
    if not tail:
        return False
    with open(dst, "ab") as fout:
        fout.write(tail)
    return True


def _count_files(path: pathlib.Path) -> int:
    total = 0
    for _root, _dirs, files in os.walk(path, followlinks=False):
        total += len(files)
    return max(total, 1)


def _move_or_copy(src: pathlib.Path, dst: pathlib.Path, move_ok: bool) -> None:
    """Rename ``src`` to the (absent) ``dst`` on the same device, else copy it (never following links)."""
    if os.path.lexists(dst):
        raise FileExistsError(f"{dst} already exists")
    if move_ok:
        try:
            os.rename(src, dst)
            return
        except OSError:
            pass
    if src.is_dir() and not is_link(src):
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _copy_link(src: pathlib.Path, dst: pathlib.Path) -> None:
    tgt = read_link(src)
    if tgt is None:
        raise OSError(f"could not read link {src}")
    if os.path.isdir(tgt):
        make_dir_link(dst, tgt)
    else:
        os.symlink(str(tgt), str(dst))


def _record_conflict(ctx: _MergeCtx, shared_path: pathlib.Path, kept_as: pathlib.Path) -> None:
    ctx.report.conflicts.append(
        f"{shared_path}: kept the shared copy; {ctx.account}'s differing version saved as {kept_as.name}"
    )


def _merge_file(s: pathlib.Path, d: pathlib.Path, ctx: _MergeCtx, move_ok: bool) -> None:
    if not os.path.lexists(d):
        _move_or_copy(s, d, move_ok)
        ctx.merged += 1
        return
    if is_link(d) or not d.is_file():
        c = _conflict_path(d, ctx.account)
        _move_or_copy(s, c, move_ok)
        _record_conflict(ctx, d, c)
        ctx.merged += 1
        return
    if _files_equal(s, d) or _is_prefix_of(s, d):
        return  # the shared copy already contains everything (the original goes to the backup)
    if _is_prefix_of(d, s):
        # The profile copy extends the shared one (e.g. an appended transcript): append only the tail
        if _append_tail(s, d):
            ctx.merged += 1
        return
    c = _conflict_path(d, ctx.account)
    _move_or_copy(s, c, move_ok)
    _record_conflict(ctx, d, c)
    ctx.merged += 1


def _merge_tree(src: pathlib.Path, dst: pathlib.Path, ctx: _MergeCtx, move_ok: bool) -> None:
    """Merge the real directory ``src`` into the real directory ``dst`` without deleting anything.

    Never descends into (or writes through) symlinks/junctions on either side.
    """
    try:
        entries = sorted(os.scandir(src), key=lambda e: e.name)
    except OSError as exc:
        ctx.report.warnings.append(f"{ctx.account}: could not read {src} ({exc})")
        return
    for ent in entries:
        s = pathlib.Path(ent.path)
        d = dst / ent.name
        try:
            if is_link(s):
                if not os.path.lexists(d):
                    _copy_link(s, d)
                    ctx.merged += 1
                elif not (is_link(d) and same_path(read_link(d) or "", read_link(s) or "")):
                    c = _conflict_path(d, ctx.account)
                    _copy_link(s, c)
                    _record_conflict(ctx, d, c)
            elif ent.is_dir(follow_symlinks=False):
                if not os.path.lexists(d):
                    n = _count_files(s)
                    _move_or_copy(s, d, move_ok)
                    ctx.merged += n
                elif d.is_dir() and not is_link(d):
                    _merge_tree(s, d, ctx, move_ok)
                else:
                    c = _conflict_path(d, ctx.account)
                    n = _count_files(s)
                    _move_or_copy(s, c, move_ok)
                    _record_conflict(ctx, d, c)
                    ctx.merged += n
            elif ent.is_file(follow_symlinks=False):
                _merge_file(s, d, ctx, move_ok)
            # sockets/FIFOs stay where they are and end up in the backup
        except OSError as exc:
            ctx.report.warnings.append(f"{ctx.account}: could not merge {s} ({exc})")


def _reconcile_tree(bak: pathlib.Path, target: pathlib.Path, ctx: _MergeCtx, move_ok: bool) -> None:
    """After the link swap, pick up writes that landed in the old directory during the merge."""
    for root, dirs, files in os.walk(bak, followlinks=False):
        rel = pathlib.Path(root).relative_to(bak)
        dst_dir = target / rel
        # Never write through links inside the shared tree
        if any(is_link(target.joinpath(*rel.parts[: i + 1])) for i in range(len(rel.parts))):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not is_link(pathlib.Path(root) / d)]
        for fn in files:
            f = pathlib.Path(root) / fn
            if is_link(f):
                continue
            t = dst_dir / fn
            try:
                if not os.path.lexists(t):
                    if not dst_dir.is_dir():
                        dst_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                    _move_or_copy(f, t, move_ok)
                    ctx.merged += 1
                elif t.is_file() and not is_link(t) and _is_prefix_of(t, f) and _append_tail(f, t):
                    ctx.merged += 1
            except OSError as exc:
                ctx.report.warnings.append(f"{ctx.account}: could not reconcile {f} ({exc})")


def _tree_has_data(path: pathlib.Path) -> bool:
    if not path.is_dir() or is_link(path):
        return os.path.lexists(path)
    return any(files or any(is_link(pathlib.Path(r) / d) for d in dirs) for r, dirs, files in os.walk(path))


def _remove_empty_tree(path: pathlib.Path) -> None:
    for root, _dirs, _files in os.walk(path, topdown=False):
        with contextlib.suppress(OSError):
            os.rmdir(root)


def _stash_backup(path: pathlib.Path, ctx: _MergeCtx, entry: str) -> pathlib.Path | None:
    """Move a leftover profile entry into the merge-backup area (never deletes data)."""
    if not os.path.lexists(path):
        return None
    lp = pathlib.Path(win_long_path(path))
    if lp.is_dir() and not is_link(lp) and not _tree_has_data(lp):
        _remove_empty_tree(lp)
        if not os.path.lexists(lp):
            return None
    root = ctx.backup_root.parent
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_chmod(root, 0o700)
        dest_dir = ctx.backup_root / ctx.account
        dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        dest = _unique_path(dest_dir / entry)
        os.rename(path, dest)
    except OSError as exc:
        ctx.report.warnings.append(f"{ctx.account}: original data kept at {path} (could not move it to backups: {exc})")
        ctx.report.backups.append(str(path))
        return path
    ctx.report.backups.append(str(dest))
    return dest


def _safe_merge_and_link_dir(
    link: pathlib.Path, target: pathlib.Path, ctx: _MergeCtx | None = None
) -> tuple[bool, int, str | None]:
    """Merge a profile directory non-destructively into ``target``, then replace it with a link.

    Returns ``(changed, merged_file_count, link_kind)``. Raises ``RuntimeError`` when the
    profile entry and the shared target are the same directory or nested inside each other.
    """
    ctx = ctx or _default_ctx(target)
    before = ctx.merged
    if os.path.lexists(link) and not is_link(link) and paths_overlap(link, target):
        raise RuntimeError(f"refusing to merge {link} into {target}: they are the same or nested directories")
    target.mkdir(mode=0o700, parents=True, exist_ok=True)

    if is_link(link):
        if link_points_to(link, target):
            return False, 0, None
        old = read_link(link)
        if old is not None and old.is_dir() and not paths_overlap(old, target):
            # Previously linked elsewhere (dotfiles, an older shared store): copy its contents in,
            # leaving the old location untouched, so nothing silently disappears from the profile.
            _merge_tree(pathlib.Path(win_long_path(old)), pathlib.Path(win_long_path(target)), ctx, move_ok=False)
            if ctx.merged > before:
                ctx.report.warnings.append(
                    f"{ctx.account}: {link.name}/ was linked to {old}; its contents were copied into "
                    f"{target} and the old location was left untouched"
                )
        return True, ctx.merged - before, replace_link(link, target, directory=True)

    if os.path.lexists(link):
        if not link.is_dir():
            raise RuntimeError(f"Expected directory at {link}, found non-directory")
        src_walk = pathlib.Path(win_long_path(link))
        dst_walk = pathlib.Path(win_long_path(target))
        move_ok = _same_device(src_walk, dst_walk)
        _merge_tree(src_walk, dst_walk, ctx, move_ok)

        stale = link.parent / f".{link.name}.claude-hub-bak"
        if os.path.lexists(stale):  # leftover from an interrupted older run: keep it, out of the way
            _stash_backup(stale, ctx, f"{link.name}.previous-bak")
        bak = _unique_path(stale)
        link.rename(bak)
        try:
            kind = make_dir_link(link, target)
        except Exception:
            bak.rename(link)
            raise
        bak_walk = pathlib.Path(win_long_path(bak))
        _reconcile_tree(bak_walk, dst_walk, ctx, move_ok)
        _stash_backup(bak, ctx, link.name)
        return True, ctx.merged - before, kind

    return True, 0, make_dir_link(link, target)


def _append_unique_lines(target: pathlib.Path, data: bytes) -> bool:
    cur = target.read_bytes()
    existing = set(cur.splitlines())
    extra: list[bytes] = []
    for ln in data.splitlines():
        if ln.strip() and ln not in existing:
            existing.add(ln)
            extra.append(ln)
    if not extra:
        return False
    with open(target, "ab") as fh:
        if cur and not cur.endswith(b"\n"):
            fh.write(b"\n")
        fh.write(b"\n".join(extra) + b"\n")
    return True


def _absorb_file(src: pathlib.Path, target: pathlib.Path, ctx: _MergeCtx) -> int:
    """Fold the content of a profile's copy of a shared file into ``target``. Returns bytes consumed."""
    data = src.read_bytes()
    if not data:
        return 0
    tdata = target.read_bytes() if target.is_file() else b""
    changed = False
    if not tdata:
        with open(target, "ab") as fh:  # keeps the target's own (0600) mode, unlike copy2
            fh.write(data)
        changed = True
    elif target.suffix == ".jsonl":
        changed = _append_unique_lines(target, data)
    elif data == tdata or tdata.startswith(data):
        pass
    elif data.startswith(tdata):
        with open(target, "ab") as fh:
            fh.write(data[len(tdata) :])
        changed = True
    else:
        c = _conflict_path(target, ctx.account)
        fd = os.open(c, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _record_conflict(ctx, target, c)
        changed = True
    if changed:
        ctx.merged += 1
    return len(data)


def _safe_merge_and_link_file(
    link: pathlib.Path, target: pathlib.Path, ctx: _MergeCtx | None = None
) -> tuple[bool, str | None]:
    ctx = ctx or _default_ctx(target)
    if not os.path.lexists(target):
        target.touch(mode=0o600)
    if file_link_ok(link, target):
        return False, None
    if is_link(link):
        old = read_link(link)
        if old is not None and old.is_file() and not paths_overlap(old, target):
            _absorb_file(old, target, ctx)  # read-only on the old location
        return True, replace_link(link, target, directory=False)

    if os.path.lexists(link):
        if not link.is_file():
            raise RuntimeError(f"Expected file at {link}, found non-file")
        if same_path(os.path.realpath(link), os.path.realpath(target)):
            raise RuntimeError(f"refusing to merge {link} into itself")
        consumed = _absorb_file(link, target, ctx)
        stale = link.parent / f".{link.name}.claude-hub-bak"
        if os.path.lexists(stale):
            _stash_backup(stale, ctx, f"{link.name}.previous-bak")
        bak = _unique_path(stale)
        link.rename(bak)
        try:
            kind = make_file_link(link, target)
        except Exception:
            bak.rename(link)
            raise
        # Pick up lines appended to the old file while we were merging it
        with contextlib.suppress(OSError):
            data = bak.read_bytes()
            if len(data) > consumed and target.suffix == ".jsonl":
                _append_unique_lines(target, data[consumed:])
        _stash_backup(bak, ctx, link.name)
        return True, kind

    return True, make_file_link(link, target)


def _link_claude_md(link: pathlib.Path, md_target: pathlib.Path) -> str | None:
    """Point a profile's CLAUDE.md at the canonical file.

    Never overwrites a real local file, and keeps per-account symlinks that point at another
    existing file; only missing or dangling links are (re)created.
    """
    if file_link_ok(link, md_target):
        return None
    if is_link(link):
        if os.path.exists(link):
            return None  # deliberate per-account CLAUDE.md
        return replace_link(link, md_target, directory=False)
    if os.path.lexists(link):
        return None
    return make_file_link(link, md_target)


# ---------------------------------------------------------------------------
# Shell loaders
# ---------------------------------------------------------------------------


def _ps_quote(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _fish_quote(val: str) -> str:
    """Quote for fish, where ``\\\\`` and ``\\'`` are escapes even inside single quotes."""
    return "'" + val.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _dq(val: str) -> str:
    """Escape for use inside a POSIX double-quoted string."""
    return re.sub(r'([\\"$`])', r"\\\1", val)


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
        f"# {STAMP_PREFIX} {__version__}",
        "# Zero tokens stored here; auth is decoupled per profile by the claude-hub launcher.",
    ]

    def sh_join(argv: list[str]) -> str:
        return " ".join(shlex.quote(a) for a in argv)

    def fish_join(argv: list[str]) -> str:
        return " ".join(_fish_quote(a) for a in argv)

    def comment(acc: dict[str, Any]) -> str:
        email = acc.get("email", "")
        return _one_line(f"# {acc['name']}" + (f" ({email})" if email else ""))

    # 1. Fish loader (`-g`: never persist PATH changes into fish's universal variables)
    fish_lines = [*header, f"fish_add_path -g -p {_fish_quote(bdir_s)}", ""]
    for acc in reg["accounts"]:
        fish_lines.extend(
            [
                comment(acc),
                f"function {acc['command']} --wraps='claude'",
                f"    {fish_join(_account_invocation(acc, bdir, hub_cmd))} $argv",
                "end",
                "",
            ]
        )
    fish_lines.append("# Multi-account control & handoff shortcuts")
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        fish_lines.append(f"function {alias_name}; {fish_join([*hub_cmd, subcmd])} $argv; end")
    fish_lines.append("")
    fish_path = shell_dir / "claude.fish"
    atomic_write_text(fish_path, "\n".join(fish_lines), mode=0o644, newline="\n")

    # 2. Zsh & Bash loaders (also valid in Git Bash on Windows). The `function name {` form is
    #    used because `name() {` is a parse error when the user has an alias of the same name.
    posix_bdir = _dq(msys_path(bdir_s) if IS_WINDOWS else bdir_s)
    lines = [
        *header,
        f'case ":$PATH:" in *":{posix_bdir}:"*) ;; *) export PATH="{posix_bdir}:$PATH" ;; esac',
        "",
    ]
    for acc in reg["accounts"]:
        lines.extend(
            [
                comment(acc),
                f"function {acc['command']} {{",
                f'  {sh_join(_account_invocation(acc, bdir, hub_cmd))} "$@"',
                "}",
                "",
            ]
        )
    lines.append("# Multi-account control & handoff shortcuts")
    for alias_name, subcmd in CONVENIENCE_WRAPPERS:
        lines.append(f'function {alias_name} {{ {sh_join([*hub_cmd, subcmd])} "$@"; }}')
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
        ps_lines.extend(
            [
                comment(acc),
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


def rc_hook_present(text: str, loader: str) -> bool:
    """True if an RC file's ``text`` already sources the claude-hub ``loader`` (e.g. ``claude.zsh``)."""
    if RC_HEADER in text:
        return True
    return re.search(r"\.claude-shared[/\\]+shell[/\\]+" + re.escape(loader), text) is not None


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

    shell_dir = pathlib.Path(reg.get("shared_dir") or shared_dir(h)) / "shell"
    default_location = same_path(shell_dir.parent, h / ".claude-shared")

    def posix_loader(name: str) -> str:
        return f'"$HOME/.claude-shared/shell/{name}"' if default_location else shlex.quote(str(shell_dir / name))

    fish_loader = '"$HOME/.claude-shared/shell/claude.fish"' if default_location else _fish_quote(str(shell_dir / "claude.fish"))
    ps_loader = (
        "Join-Path $HOME '.claude-shared/shell/claude.ps1'" if default_location else _ps_quote(str(shell_dir / "claude.ps1"))
    )

    bash_rcs = [h / ".bashrc"]
    if IS_MACOS and (h / ".bash_profile").is_file():
        # Terminal.app starts bash as a login shell, which reads ~/.bash_profile (not ~/.bashrc)
        bash_rcs.append(h / ".bash_profile")

    specs: dict[str, tuple[list[pathlib.Path], str, str]] = {
        "fish": (
            [h / ".config/fish/config.fish"],
            "claude.fish",
            (f"\n{RC_HEADER}\nif test -f {fish_loader}\n    source {fish_loader}\nend\n"),
        ),
        "zsh": (
            [h / ".zshrc"],
            "claude.zsh",
            (
                f"\n{RC_HEADER}\n"
                f"if [[ -f {posix_loader('claude.zsh')} ]]; then\n"
                f"  source {posix_loader('claude.zsh')}\n"
                "fi\n"
            ),
        ),
        "bash": (
            bash_rcs,
            "claude.bash",
            (
                f"\n{RC_HEADER}\n"
                f"if [ -f {posix_loader('claude.bash')} ]; then\n"
                f"  . {posix_loader('claude.bash')}\n"
                "fi\n"
            ),
        ),
        "powershell": (
            [],  # resolved lazily (spawning PowerShell is slow)
            "claude.ps1",
            (
                f"\n{RC_HEADER}\n"
                f"$__claudeHubLoader = {ps_loader}\n"
                "if (Test-Path $__claudeHubLoader) { . $__claudeHubLoader }\n"
            ),
        ),
    }

    for sh in targets:
        if sh not in specs:
            continue
        rc_paths, loader, snippet = specs[sh]
        if sh == "powershell":
            rc_paths = powershell_profile_paths(h)
        for rc_path in rc_paths:
            try:
                if not rc_path.exists():
                    # Only create RC file if the user explicitly requested that shell
                    if shells is None or rc_path.name == ".bash_profile":
                        continue
                    rc_path.parent.mkdir(parents=True, exist_ok=True)
                    rc_path.write_text("", encoding="utf-8")
                cur = rc_path.read_text(encoding="utf-8", errors="replace")
                if rc_hook_present(cur, loader):
                    continue
                with rc_path.open("a", encoding="utf-8") as fh:
                    fh.write(snippet)
                updated.append(str(rc_path))
            except OSError:
                continue

    return updated


# ---------------------------------------------------------------------------
# Permissions, generated assets & safe repairs
# ---------------------------------------------------------------------------


def tighten_permissions(reg: dict[str, Any], home: pathlib.Path | None = None) -> list[str]:
    """Enforce owner-only modes on shared state (no-op on Windows). Returns warnings."""
    if IS_WINDOWS:
        return []
    h = home or resolve_home()
    shared = pathlib.Path(reg["shared_dir"])
    warnings: list[str] = []

    def chmod(p: pathlib.Path, mode: int, want_dir: bool) -> None:
        try:
            if is_link(p) or not (p.is_dir() if want_dir else p.is_file()):
                return
            os.chmod(p, mode)
        except OSError as exc:
            warnings.append(f"Could not chmod {oct(mode)} {p}: {exc}")

    chmod(shared, 0o700, True)
    for sub in reg.get("shared_subdirs", []):
        chmod(shared / sub, 0o700, True)
    for fn in reg.get("shared_files", []):
        chmod(shared / fn, 0o600, False)
    chmod(registry_path(h), 0o600, False)
    chmod(shared / MERGE_BACKUPS_DIR, 0o700, True)
    for acc in reg.get("accounts", []):
        cdir = pathlib.Path(acc["config_dir"])
        chmod(cdir, 0o700, True)
        for secret_name in ("oauth_token", "oauth_token.meta", ".credentials.json"):
            chmod(cdir / secret_name, 0o600, False)
    rdir = shared / "router"
    chmod(rdir, 0o700, True)
    if rdir.is_dir() and not is_link(rdir):
        for fn in ("secret", "endpoint", "config.json", "state.json", "routes.json", "router.log", "router.lock"):
            chmod(rdir / fn, 0o600, False)
    return warnings


def _asset_stamp_text() -> str:
    return f"{__version__}\n{launcher_asset_sha256()}\n"


def _write_asset_stamp(shared: pathlib.Path) -> None:
    atomic_write_text(shared / ASSET_STAMP_FILE, _asset_stamp_text(), mode=0o600)


def refresh_generated_assets(reg: dict[str, Any], *, home: pathlib.Path | None = None, report: SyncReport | None = None) -> list[str]:
    """(Re)write the launcher, account & convenience wrappers and shell loaders.

    No merging, settings or RC edits. Each item is attempted independently; failures are
    recorded as warnings on ``report``. Returns the names of the files refreshed.
    """
    h = home or resolve_home()
    rep = report or SyncReport()
    bdir = bin_dir(h)
    shared = pathlib.Path(reg["shared_dir"])
    refreshed: list[str] = []
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        hub_cmd = detect_hub_command(h)
    except OSError as exc:
        rep.warnings.append(f"Could not prepare {bdir}: {exc}")
        return refreshed

    try:
        profile_launcher = install_profile_launcher(h)
        refreshed.append(profile_launcher.name)
    except (OSError, ValueError) as exc:
        rep.warnings.append(f"Could not install claude-profile launcher: {exc}")
        profile_launcher = bdir / ("claude-profile.cmd" if IS_WINDOWS else "claude-profile")

    for acc in reg.get("accounts", []):
        try:
            wp = write_account_wrapper(acc, bdir=bdir, profile_launcher=profile_launcher, hub_cmd=hub_cmd)
            refreshed.append(wp.name)
            rep.wrappers_written += 1
        except (OSError, ValueError, KeyError) as exc:
            rep.warnings.append(f"{acc.get('name', '?')}: could not write wrapper ({exc})")

    written = write_convenience_wrappers(bdir, hub_cmd, rep)
    rep.wrappers_written += written
    if written:
        refreshed.append(f"{written} shortcut wrappers")

    if not IS_WINDOWS:
        # Backward-compatible shim delegating to `claude-hub token`: only refreshed if it already exists
        shim = shared / LEGACY_TOKEN_SHIM
        if os.path.lexists(shim):
            try:
                _write_managed(
                    shim,
                    _sh_script("Managed by `claude-hub sync` — delegates to `claude-hub token`", [*hub_cmd, "token"]),
                    mode=0o700,
                )
            except (OSError, ValueError) as exc:
                rep.warnings.append(f"Could not refresh {shim}: {exc}")

    try:
        rep.shell_loaders = generate_shell_loaders(reg, home=h)
        refreshed.append("shell loaders")
    except (OSError, ValueError) as exc:
        rep.warnings.append(f"Could not write shell loaders: {exc}")

    with contextlib.suppress(OSError):
        _write_asset_stamp(shared)
    rep.refreshed.extend(refreshed)
    return refreshed


def ensure_generated_assets_current(home: pathlib.Path | None = None) -> list[str]:
    """Cheaply refresh generated files after a claude-hub upgrade. Never raises.

    Reads ``~/.claude-shared/.hub-version`` (version + launcher asset sha256). When it does not
    match this installation and a registry exists, rewrites the launcher, wrappers and shell
    loaders only, updates the stamp and returns the refreshed item names (``[]`` otherwise).
    """
    try:
        h = home or resolve_home()
        shared = shared_dir(h)
        expected = _asset_stamp_text()
        try:
            current = (shared / ASSET_STAMP_FILE).read_text(encoding="utf-8")
        except OSError:
            current = ""
        if current == expected:
            return []
        if not registry_path(h).is_file():
            return []
        reg = load_registry(h)
        rep = SyncReport()
        return refresh_generated_assets(reg, home=h, report=rep)
    except Exception:
        return []


def _ensure_shared_entries(reg: dict[str, Any], shared: pathlib.Path) -> None:
    for sub in reg["shared_subdirs"]:
        d = shared / sub
        if not os.path.lexists(d):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
    for fn in reg.get("shared_files", []):
        fp = shared / fn
        if not os.path.lexists(fp):
            fp.touch(mode=0o600)


def _same_entry(a: pathlib.Path, b: pathlib.Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _account_dir_problem(cdir: pathlib.Path, shared: pathlib.Path, tmpdir: pathlib.Path, home: pathlib.Path) -> str | None:
    if not cdir.is_absolute():
        return "config_dir is not an absolute path"
    if paths_overlap(cdir, shared):
        return f"config_dir overlaps the shared store {shared}"
    if paths_overlap(cdir, tmpdir):
        return f"config_dir overlaps the persistent tmpdir {tmpdir}"
    if os.path.lexists(cdir) and same_path(os.path.realpath(cdir), os.path.realpath(home)):
        return "config_dir is the home directory"
    return None


def fix_safe(reg: dict[str, Any], *, home: pathlib.Path | None = None) -> SyncReport:
    """Repairs that can never lose data (used by ``claude-hub doctor --fix``).

    Tightens permissions, recreates missing shared entries and missing/dangling links, and
    rewrites the launcher, wrappers and loaders. Real profile directories that still need a
    merge are only reported (run ``claude-hub sync``). Every step is isolated.
    """
    h = home or resolve_home()
    report = SyncReport()
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])

    def step(label: str, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - every repair step is best-effort
            report.warnings.append(f"{label}: {exc}")

    step("shared dir", lambda: shared.mkdir(mode=0o700, parents=True, exist_ok=True))
    step("tmpdir", lambda: ensure_private_real_dir(tmpdir))
    step("shared entries", lambda: _ensure_shared_entries(reg, shared))

    md_target_str = reg.get("claude_md_target")
    md_target = pathlib.Path(md_target_str) if md_target_str else None

    for acc in reg.get("accounts", []):
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        problem = _account_dir_problem(cdir, shared, tmpdir, h)
        if problem:
            report.warnings.append(f"{name}: skipped ({problem})")
            report.skipped_accounts.append(name)
            continue
        if not cdir.is_dir():
            continue
        entries = [(sub, True) for sub in reg["shared_subdirs"]] + [(fn, False) for fn in reg.get("shared_files", [])]
        for entry, is_dir in entries:
            link, target = cdir / entry, shared / entry

            def relink(
                link: pathlib.Path = link, target: pathlib.Path = target, is_dir: bool = is_dir, name: str = name
            ) -> None:
                ok = link_points_to(link, target) if is_dir else file_link_ok(link, target)
                if ok:
                    return
                if not os.path.lexists(link):
                    kind = make_dir_link(link, target) if is_dir else make_file_link(link, target)
                    report._count_link(kind)
                elif is_link(link) and (not os.path.exists(link) or _same_entry(link, target)):
                    # dangling, or the same target spelled differently: relinking is lossless
                    report._count_link(replace_link(link, target, directory=is_dir))
                else:
                    report.warnings.append(
                        f"{name}: {link} is not linked to {target} and may hold data; "
                        "run `claude-hub sync` to merge it safely"
                    )

            step(f"{name}: link {entry}", relink)
        if md_target and md_target.is_file():

            def md(cdir: pathlib.Path = cdir) -> None:
                kind = _link_claude_md(cdir / "CLAUDE.md", md_target)
                if kind:
                    report._count_link(kind)

            step(f"{name}: CLAUDE.md", md)

    step("permissions", lambda: report.warnings.extend(tighten_permissions(reg, h)))
    step("generated files", lambda: refresh_generated_assets(reg, home=h, report=report))
    return report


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
    """Idempotently enforce shared dirs, links, tmpdir, wrappers, and shell loaders.

    Existing profile data is merged without ever deleting anything (see module docstring).
    """
    h = home or resolve_home()
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])
    report = SyncReport()

    shared.mkdir(mode=0o700, parents=True, exist_ok=True)
    ensure_private_real_dir(tmpdir)
    bin_dir(h).mkdir(parents=True, exist_ok=True)

    if clone_legacy_tmp:
        _clone_legacy_tmp(tmpdir, report)

    _ensure_shared_entries(reg, shared)
    backup_root = shared / MERGE_BACKUPS_DIR / _utc_stamp()

    md_target_str = reg.get("claude_md_target")
    md_target = pathlib.Path(md_target_str) if md_target_str else None

    for acc in reg.get("accounts", []):
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        problem = _account_dir_problem(cdir, shared, tmpdir, h)
        if problem:
            report.warnings.append(f"{name}: skipped ({problem})")
            report.skipped_accounts.append(name)
            continue
        try:
            cdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            report.warnings.append(f"{name}: could not create {cdir} ({exc})")
            report.skipped_accounts.append(name)
            continue
        ctx = _MergeCtx(account=name, report=report, backup_root=backup_root)

        # Shared subdirectories
        for sub in reg["shared_subdirs"]:
            try:
                changed, merged, kind = _safe_merge_and_link_dir(cdir / sub, shared / sub, ctx)
            except (OSError, RuntimeError) as exc:
                report.warnings.append(f"{name}: could not link {sub}/ ({exc})")
                continue
            if changed and kind:
                report._count_link(kind)
            report.files_merged += merged

        # Shared files
        for fn in reg.get("shared_files", []):
            before = ctx.merged
            try:
                changed, kind = _safe_merge_and_link_file(cdir / fn, shared / fn, ctx)
            except (OSError, RuntimeError) as exc:
                report.warnings.append(f"{name}: could not link {fn} ({exc})")
                continue
            if changed and kind:
                report._count_link(kind)
            report.files_merged += ctx.merged - before

        # Canonical CLAUDE.md (if configured and target exists)
        if md_target and md_target.is_file():
            try:
                kind = _link_claude_md(cdir / "CLAUDE.md", md_target)
                if kind:
                    report._count_link(kind)
            except OSError as exc:
                report.warnings.append(f"{name}: could not link CLAUDE.md ({exc})")

        # Ensure settings.json env contains CLAUDE_CODE_TMPDIR (a symlinked settings.json stays a link)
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
                    atomic_write_text(sp, json.dumps(sdata, indent=2) + "\n", follow_symlinks=True)
                    report.settings_updated += 1
            except Exception as exc:
                report.warnings.append(f"Could not update {sp}: {exc}")

        report.accounts_synced += 1

    report.warnings.extend(tighten_permissions(reg, h))
    refresh_generated_assets(reg, home=h, report=report)

    # Surface merge outcomes through the warning channel every caller already prints
    if report.conflicts:
        report.warnings.append(
            f"{len(report.conflicts)} merge conflict(s): the shared copy was kept and each differing "
            "profile version saved beside it as <name>.conflict-<account> (see `claude-hub sync --json`)"
        )
    if report.backups:
        report.warnings.append(
            f"Original profile data moved (not deleted) to {backup_root}; remove it once the merged data looks right"
        )

    if IS_WINDOWS and report.link_kinds.get("hardlink"):
        report.warnings.append(
            "history.jsonl was hard-linked (symlinks need Developer Mode on Windows); "
            "re-run `claude-hub sync` if Claude Code ever replaces the file."
        )
    return report
