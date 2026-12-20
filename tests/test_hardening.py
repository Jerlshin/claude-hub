"""Regression tests for robustness fixes: router input validation, wrappers, loaders, deletion
guards, credential discovery and cache integrity."""

from __future__ import annotations

import http.client
import json
import pathlib
import threading

import pytest

from claude_hub.cli import main
from claude_hub.compat import IS_WINDOWS
from claude_hub.config import (
    account_command,
    account_has_credentials,
    detect_hub_command,
    load_registry,
    registry_path,
    validate_account_name,
)
from claude_hub.router import (
    AuthRouterServer,
    BadRequest,
    RouterState,
    _decode_for_inspection,
    _read_request_body,
    _secret_matches,
)
from claude_hub.sync import generate_shell_loaders, install_shell_rc_hooks
from claude_hub.usage import _read_credentials_file_token, load_usage_cache, update_usage_cache
from tests.conftest import wrapper

SECRET = "0123456789abcdef0123456789abcdef"


@pytest.fixture()
def live_router(isolated_env):
    state = RouterState(
        isolated_env["home"],
        port=0,
        secret=SECRET,
        upstream="http://127.0.0.1:9",
        auto_failover=True,
    )
    server = AuthRouterServer(("127.0.0.1", 0), state)
    state.port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()


def _control(port: int, method: str, path: str, body: object | None = None, secret: str = SECRET):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    raw = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    headers = {"X-Claude-Hub-Secret": secret, "Content-Type": "application/json"}
    if body is not None:
        headers["Content-Length"] = str(len(raw))
    conn.request(method, path, body=raw if body is not None else None, headers=headers)
    resp = conn.getresponse()
    data = resp.read().decode("utf-8", errors="replace")
    conn.close()
    return resp.status, data


def test_control_plane_rejects_malformed_payloads_with_400(live_router):
    port = live_router.port
    assert _control(port, "POST", "/_hub/config", {"switch_threshold": "abc"})[0] == 400
    assert _control(port, "POST", "/_hub/config", {"policy": "yolo"})[0] == 400
    assert _control(port, "POST", "/_hub/config", [1, 2, 3])[0] == 400
    assert _control(port, "POST", "/_hub/config", b"{not json")[0] == 400
    assert _control(port, "POST", "/_hub/register", {"slot": "p1-1", "initial_account": "work", "pid": "x"})[0] == 400
    assert _control(port, "POST", "/_hub/switch", {"to_account": "work", "switch_threshold": True})[0] == 400

    # Valid updates still work and are clamped
    status, body = _control(port, "POST", "/_hub/config", {"switch_threshold": 120, "policy": "HEADROOM"})
    assert status == 200, body
    assert live_router.switch_threshold == 99.0
    assert live_router.policy == "headroom"


def test_control_plane_auth_never_crashes_on_unicode_secret(live_router):
    status, _ = _control(live_router.port, "GET", "/_hub/health", secret="ünïcödé")
    assert status == 403
    assert _secret_matches("ünïcödé", SECRET) is False
    assert _secret_matches(SECRET, SECRET) is True


def test_proxy_path_rejects_bad_secret_and_malformed_chunking(live_router):
    conn = http.client.HTTPConnection("127.0.0.1", live_router.port, timeout=5)
    conn.request("POST", "/r/wrong/work/p1-1/v1/messages", body=b"{}", headers={"Content-Length": "2"})
    assert conn.getresponse().status == 403
    conn.close()

    class _Hdrs(dict):
        def get(self, key, default=None):  # case-insensitive like http.client's message
            for k, v in self.items():
                if k.lower() == key.lower():
                    return v
            return default

    import io

    with pytest.raises(BadRequest):
        _read_request_body(io.BytesIO(b"zz\r\nabc\r\n0\r\n\r\n"), _Hdrs({"Transfer-Encoding": "chunked"}))
    with pytest.raises(BadRequest):
        _read_request_body(io.BytesIO(b""), _Hdrs({"Content-Length": "-5"}))
    with pytest.raises(BadRequest):
        _read_request_body(io.BytesIO(b"x" * 20), _Hdrs({"Content-Length": "20"}), max_bytes=10)
    ok = _read_request_body(io.BytesIO(b"3\r\nabc\r\n0\r\n\r\n"), _Hdrs({"Transfer-Encoding": "chunked"}))
    assert ok == b"abc"


def test_gzip_error_bodies_are_inspected_for_revocation():
    import gzip

    body = gzip.compress(b'{"error":{"message":"OAuth token has been revoked"}}')
    assert "revoked" in _decode_for_inspection(body, {"Content-Encoding": "gzip"})
    assert _decode_for_inspection(b"plain", {}) == "plain"
    assert _decode_for_inspection(b"\x00garbage", {"Content-Encoding": "gzip"})  # never raises


def test_wrappers_and_loaders_use_detected_hub_entrypoint(isolated_env):
    home = isolated_env["home"]
    bdir = isolated_env["bin_dir"]
    hub = detect_hub_command(home)
    assert pathlib.Path(hub[0]).parent == bdir

    for name in ("claude-work", "claude-default", "claude-pool", "claude-stop", "claude-profile"):
        assert wrapper(bdir, name).is_file(), name
    pool = wrapper(bdir, "claude-pool").read_text(encoding="utf-8")
    assert "pool" in pool and pathlib.Path(hub[0]).name in pool

    loaders = generate_shell_loaders(isolated_env["reg"], home=home)
    names = sorted(pathlib.Path(p).name for p in loaders)
    assert names == ["claude.bash", "claude.fish", "claude.ps1", "claude.zsh"]
    ps1 = (home / ".claude-shared/shell/claude.ps1").read_text(encoding="utf-8")
    assert "function global:claude-work" in ps1
    assert "function global:claude-pool" in ps1
    assert "function global:__claudeHubArgs" in ps1
    assert "__claudeHubArgs $args" in ps1
    bash = (home / ".claude-shared/shell/claude.bash").read_text(encoding="utf-8")
    assert "\r\n" not in bash

    argv = account_command({"name": "work", "wrapper": "claude-work"}, home)
    if IS_WINDOWS:
        assert argv[-2:] == ["launch", "work"]
    else:
        assert argv == [str(bdir / "claude-work")]


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX wrapper format")
def test_posix_wrapper_exports_hub_hint_and_launcher_unsets_it(isolated_env):
    src = (isolated_env["bin_dir"] / "claude-work").read_text(encoding="utf-8")
    assert src.startswith("#!/bin/sh\n")
    assert "CLAUDE_HUB_EXE=" in src
    profile = (isolated_env["bin_dir"] / "claude-profile").read_text(encoding="utf-8")
    assert "unset CLAUDE_HUB_EXE CLAUDE_HUB_PYTHON" in profile


def test_msys_path_conversion_for_git_bash():
    from claude_hub.sync import msys_path

    assert msys_path("C:\\Tools\\claude\\.local\\bin") == "/c/Tools/claude/.local/bin"
    assert msys_path("D:/work") == "/d/work"
    assert msys_path("/usr/local/bin") == "/usr/local/bin"


def test_powershell_profile_paths_stay_inside_custom_home(isolated_env, monkeypatch):
    """With CLAUDE_HUB_HOME set, the real $PROFILE must never be queried (or written)."""
    from claude_hub import sync as sync_mod

    def _boom(*_a, **_k):
        raise AssertionError("PowerShell must not be spawned for a custom home")

    monkeypatch.setattr(sync_mod.subprocess, "run", _boom)
    home = isolated_env["home"]
    paths = sync_mod.powershell_profile_paths(home)
    assert paths
    assert all(str(pp).startswith(str(home)) for pp in paths)


def test_powershell_rc_hook_is_idempotent(isolated_env, monkeypatch):
    home = isolated_env["home"]
    prof = home / "pwsh-profile.ps1"
    monkeypatch.setattr("claude_hub.sync.powershell_profile_paths", lambda h: [prof])
    first = install_shell_rc_hooks(isolated_env["reg"], home=home, shells=["pwsh"])
    second = install_shell_rc_hooks(isolated_env["reg"], home=home, shells=["powershell"])
    assert first == [str(prof)]
    assert second == []
    assert prof.read_text(encoding="utf-8").count("claude.ps1") == 1


def test_powershell_loader_preserves_comma_separated_args(isolated_env):
    """PowerShell must not split `-a work,backup` into `-a work` plus prompt `backup`."""
    import os
    import shutil
    import subprocess

    ps_exe = shutil.which("pwsh") or shutil.which("powershell")
    if not ps_exe:
        pytest.skip("PowerShell not installed")

    home = isolated_env["home"]
    generate_shell_loaders(isolated_env["reg"], home=home)
    ps1 = home / ".claude-shared/shell/claude.ps1"

    env = os.environ.copy()
    env["CLAUDE_HUB_HOME"] = str(home)
    script = f". '{ps1}'; claude-pool -a work,backup --threshold 95 --dry-run --json"
    res = subprocess.run(
        [ps_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    plan = json.loads(res.stdout)
    assert plan["pool_accounts"] == ["work", "backup"]
    chosen_acc = next(a for a in isolated_env["reg"]["accounts"] if a["name"] == plan["initial_account"])
    assert plan["command"] == account_command(chosen_acc, home)
    assert plan["switch_threshold"] == 95.0


def test_remove_delete_dir_keeps_shared_data_and_refuses_protected_dirs(isolated_env, capsys):
    home = isolated_env["home"]
    shared_task = home / ".claude-shared/tasks" / isolated_env["session_id"] / "1.json"
    assert shared_task.is_file()

    assert main(["remove", "backup", "--delete-dir"]) == 0
    assert not (home / ".claude-backup").exists()
    assert shared_task.is_file(), "deleting a profile must never follow links into shared state"

    # A corrupted registry pointing a profile at $HOME must be refused
    rp = registry_path(home)
    data = json.loads(rp.read_text(encoding="utf-8"))
    data["accounts"].append(
        {"name": "evil", "command": "claude-evil", "wrapper": "claude-evil", "config_dir": str(home)}
    )
    rp.write_text(json.dumps(data), encoding="utf-8")
    capsys.readouterr()
    assert main(["remove", "evil", "--delete-dir"]) == 1
    assert "Refusing" in capsys.readouterr().err
    assert home.is_dir() and (home / ".claude-shared").is_dir()


def test_corrupt_registry_reports_clean_error(isolated_env, capsys):
    rp = registry_path(isolated_env["home"])
    rp.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError):
        load_registry(isolated_env["home"])
    assert main(["status", "--json"]) == 1
    assert "not valid JSON" in capsys.readouterr().err


def test_reserved_names_include_launch(isolated_env):
    for bad in ("launch", "exec", "hub", "../x", "UPPER!"):
        with pytest.raises(ValueError):
            validate_account_name(bad)


def test_credentials_file_login_is_recognized(isolated_env, tmp_path):
    cdir = tmp_path / "prof"
    cdir.mkdir()
    acc = {"name": "x", "config_dir": str(cdir), "export_config_dir": True}
    assert account_has_credentials(acc, isolated_env["home"]) is False
    assert _read_credentials_file_token(acc) is None

    (cdir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "tok-123", "expiresAt": 4102444800000}}),
        encoding="utf-8",
    )
    assert account_has_credentials(acc, isolated_env["home"]) is True
    assert _read_credentials_file_token(acc) == "tok-123"

    (cdir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": 1000}}), encoding="utf-8"
    )
    assert _read_credentials_file_token(acc) is None


def test_usage_cache_updates_merge_instead_of_clobbering(isolated_env):
    home = isolated_env["home"]
    update_usage_cache({"work": {"account": "work", "status": "OK"}}, home=home)
    update_usage_cache({"backup": {"account": "backup", "status": "LIMITED"}}, home=home)
    cache = load_usage_cache(home)
    assert set(cache) >= {"work", "backup"}
    update_usage_cache(remove=["work"], home=home)
    assert "work" not in load_usage_cache(home)


# ---------------------------------------------------------------------------
# v0.4.0 review fixes: launcher parsing & router liveness, protected wrapper names
# ---------------------------------------------------------------------------


def _run_profile(isolated_env, args, extra_env=None):
    import os
    import subprocess

    env = dict(os.environ)
    env.update(extra_env or {})
    res = subprocess.run(
        ["/bin/sh", str(isolated_env["bin_dir"] / "claude-profile"), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX launcher")
def test_launcher_decodes_escaped_registry_paths(isolated_env, tmp_path):
    rp = registry_path(isolated_env["home"])
    data = json.loads(rp.read_text(encoding="utf-8"))
    tmpdir = tmp_path / "José" / "tmp"
    data["tmpdir"] = str(tmpdir)
    rp.write_text(json.dumps(data, indent=2), encoding="utf-8")  # ensure_ascii=True -> \u00e9
    assert "\\u00e9" in rp.read_text(encoding="utf-8")

    out = _run_profile(isolated_env, ["work", "hello"])
    assert out["CLAUDE_CODE_TMPDIR"] == str(tmpdir)
    assert tmpdir.is_dir()


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX launcher")
def test_launcher_trusts_router_endpoint_only_for_claude_hub_processes(isolated_env, tmp_path):
    import os
    import subprocess
    import sys

    home = isolated_env["home"]
    noop = tmp_path / "noop-hub"
    noop.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(noop, 0o755)
    rdir = home / ".claude-shared/router"
    rdir.mkdir(mode=0o700, exist_ok=True)
    env = {"CLAUDE_HUB_PROXY": "1", "CLAUDE_HUB_EXE": str(noop)}

    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "unrelated-process"])
    hub_like = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "claude_hub.router"])
    try:
        (rdir / "endpoint").write_text(f"{stranger.pid}:1:{'ab' * 16}\n", encoding="utf-8")
        out = _run_profile(isolated_env, ["work", "hello"], env)
        assert out["ANTHROPIC_BASE_URL"] is None, "a reused PID must not be trusted as the router"

        (rdir / "endpoint").write_text(f"{hub_like.pid}:1:{'ab' * 16}\n", encoding="utf-8")
        out = _run_profile(isolated_env, ["work", "hello"], env)
        assert out["ANTHROPIC_BASE_URL"].startswith(f"http://127.0.0.1:1/r/{'ab' * 16}/work/")
    finally:
        for proc in (stranger, hub_like):
            proc.kill()
            proc.wait()


def test_account_wrappers_refuse_protected_names(isolated_env):
    from claude_hub.sync import write_account_wrapper

    bdir = isolated_env["bin_dir"]
    for bad in ("claude-hub", "claude-profile", "claude-pool", "claude", "../escape"):
        with pytest.raises(ValueError):
            write_account_wrapper(
                {"name": "x", "wrapper": bad},
                bdir=bdir,
                profile_launcher=bdir / "claude-profile",
                hub_cmd=["claude-hub"],
            )
