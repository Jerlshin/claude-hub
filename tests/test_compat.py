"""Tests for the cross-platform compatibility layer (processes, locks, links, deletion, paths)."""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from claude_hub.compat import (
    IS_WINDOWS,
    file_lock,
    is_executable_file,
    is_link,
    link_points_to,
    make_dir_link,
    make_file_link,
    pid_alive,
    process_command,
    process_table,
    read_link,
    remove_link,
    safe_rmtree,
    terminate_process,
    wait_for_exit,
)
from claude_hub.paths import (
    atomic_write_text,
    claude_tmp_roots,
    decode_sanitized_cwd,
    looks_absolute,
    short_path,
)
from tests.conftest import BASE_PYTHON


def test_pid_alive_handles_garbage_and_self():
    assert pid_alive(os.getpid()) is True
    for bad in (None, 0, -1, "abc", 3.7, True, 2**40):
        assert pid_alive(bad) is False


def test_terminate_process_refuses_dangerous_pids():
    for bad in (0, -1, None, "x", os.getpid()):
        with pytest.raises(ProcessLookupError):
            terminate_process(bad)  # type: ignore[arg-type]


def test_process_table_sees_children_and_terminate_works():
    child = subprocess.Popen([BASE_PYTHON, "-c", "import time; time.sleep(60)"])
    try:
        table = {p.pid: p for p in process_table(use_cache=False)}
        assert child.pid in table
        assert table[child.pid].ppid == os.getpid()
        cmd = process_command(child.pid) or ""
        assert "python" in cmd.lower() or "py" in cmd.lower()

        assert pid_alive(child.pid) is True
        terminate_process(child.pid)
        child.wait(timeout=10)
        assert wait_for_exit(child.pid, 5.0) is True
        assert pid_alive(child.pid) is False
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_file_lock_serializes_threads(tmp_path: pathlib.Path):
    lock = tmp_path / "x.lock"
    order: list[str] = []

    def worker(tag: str) -> None:
        with file_lock(lock, timeout=10):
            order.append(f"{tag}-in")
            time.sleep(0.05)
            order.append(f"{tag}-out")

    threads = [threading.Thread(target=worker, args=(str(i),)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Critical sections must never interleave
    for i in range(0, len(order), 2):
        assert order[i].endswith("-in") and order[i + 1].endswith("-out")
        assert order[i].split("-")[0] == order[i + 1].split("-")[0]


def test_file_lock_times_out_across_processes(tmp_path: pathlib.Path):
    lock = tmp_path / "held.lock"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import pathlib, sys, time\n"
            "from claude_hub.compat import file_lock\n"
            f"with file_lock(pathlib.Path({str(lock)!r})):\n"
            "    print('locked', flush=True)\n"
            "    time.sleep(30)\n",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(TimeoutError), file_lock(lock, timeout=0.3):
            pass
    finally:
        holder.kill()
        holder.wait()


def test_dir_links_and_safe_rmtree_never_touch_shared_data(tmp_path: pathlib.Path):
    shared = tmp_path / "shared"
    (shared / "keep").mkdir(parents=True)
    (shared / "keep" / "precious.txt").write_text("do not delete", encoding="utf-8")

    profile = tmp_path / "profile"
    profile.mkdir()
    kind = make_dir_link(profile / "tasks", shared)
    assert kind in ("symlink", "junction")
    assert is_link(profile / "tasks")
    assert link_points_to(profile / "tasks", shared)
    assert (profile / "tasks" / "keep" / "precious.txt").is_file()

    safe_rmtree(profile)
    assert not profile.exists()
    assert (shared / "keep" / "precious.txt").read_text(encoding="utf-8") == "do not delete"


def test_file_link_and_remove_link(tmp_path: pathlib.Path):
    target = tmp_path / "history.jsonl"
    target.write_text("a\n", encoding="utf-8")
    link = tmp_path / "p" / "history.jsonl"
    link.parent.mkdir()
    kind = make_file_link(link, target)
    assert kind in ("symlink", "hardlink")
    with link.open("a", encoding="utf-8") as fh:
        fh.write("b\n")
    assert target.read_text(encoding="utf-8") == "a\nb\n"
    remove_link(link) if is_link(link) else link.unlink()
    assert not link.exists()
    assert target.is_file()


@pytest.mark.skipif(IS_WINDOWS, reason="relative symlink semantics checked on POSIX")
def test_read_link_resolves_relative_targets(tmp_path: pathlib.Path):
    (tmp_path / "real.md").write_text("x", encoding="utf-8")
    os.symlink("real.md", tmp_path / "CLAUDE.md")
    assert read_link(tmp_path / "CLAUDE.md") == tmp_path / "real.md"
    assert read_link(tmp_path / "real.md") is None


def test_is_executable_file(tmp_path: pathlib.Path):
    assert is_executable_file(sys.executable)
    plain = tmp_path / "notes.txt"
    plain.write_text("x", encoding="utf-8")
    assert not is_executable_file(plain)
    assert not is_executable_file(tmp_path)
    assert not is_executable_file(tmp_path / "missing")


def test_atomic_write_text_replaces_existing_file(tmp_path: pathlib.Path):
    target = tmp_path / "cfg.json"
    atomic_write_text(target, "one", mode=0o600)
    atomic_write_text(target, "two", mode=0o600)
    assert target.read_text(encoding="utf-8") == "two"
    assert [p.name for p in tmp_path.iterdir()] == ["cfg.json"]


def test_path_helpers_are_platform_neutral(tmp_path: pathlib.Path):
    assert looks_absolute("/usr/local")
    assert looks_absolute("C:\\Users\\me")
    assert looks_absolute("d:/work")
    assert looks_absolute("\\\\server\\share")
    assert not looks_absolute("relative/path")
    assert not looks_absolute("")

    home = tmp_path / "home"
    assert short_path(str(home / "repo"), home).replace("\\", "/") == "~/repo"
    assert short_path(str(home), home) == "~"

    roots = claude_tmp_roots(tmp_path)
    assert roots and all(r.parent == tmp_path for r in roots)

    assert decode_sanitized_cwd("") is None
    assert decode_sanitized_cwd("not-sanitized") is None


def test_create_ssl_context_preserves_verification_without_x509_strict():
    import ssl

    from claude_hub.compat import create_ssl_context

    ctx = create_ssl_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
    if strict:
        assert not (ctx.verify_flags & strict)


def test_replace_link_is_atomic_and_refuses_real_dirs(tmp_path: pathlib.Path):
    from claude_hub.compat import link_points_to, make_dir_link, replace_link

    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    link = tmp_path / "link"
    make_dir_link(link, a)
    replace_link(link, b, directory=True)
    assert link_points_to(link, b)
    assert a.is_dir() and b.is_dir()
    real = tmp_path / "real"
    real.mkdir()
    (real / "keep").write_text("x", encoding="utf-8")
    with pytest.raises(FileExistsError):
        replace_link(real, b, directory=True)
    assert (real / "keep").read_text(encoding="utf-8") == "x"


def test_paths_overlap_detects_same_nested_and_aliased_dirs(tmp_path: pathlib.Path):
    from claude_hub.compat import make_dir_link, paths_overlap

    shared = tmp_path / "shared"
    (shared / "projects").mkdir(parents=True)
    other = tmp_path / "other"
    other.mkdir()
    assert paths_overlap(shared, shared)
    assert paths_overlap(shared / "projects", shared)
    assert paths_overlap(shared, shared / "projects")
    assert not paths_overlap(shared, other)
    alias = tmp_path / "alias"
    make_dir_link(alias, shared)
    assert paths_overlap(alias / "projects", shared / "projects")
