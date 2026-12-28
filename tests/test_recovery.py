"""Real loopback transport faults and synthetic Claude process boundaries."""

import http.client
import http.server
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from claude_hub.ledger import database
from claude_hub.paths import claude_tmp_dirname, scratchpad_hash
from claude_hub.router import ensure_router_secret, start_router_daemon, stop_router_daemon
from tests.conftest import BASE_PYTHON
from tests.test_router import _post_via_router


def test_transport_uncertainty(isolated_env):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    calls = []

    class Mock(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            calls.append(True)
            if len(calls) == 2:
                self.close_connection = True
                return
            if len(calls) == 3:
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"4\r\ndata\r\n")
                self.wfile.flush()
                self.close_connection = True
                return
            self.send_response({4: 529, 5: 429}.get(len(calls), 200))
            self.send_header("Retry-After", "120")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock)
    worker = threading.Thread(target=srv.serve_forever, daemon=True)
    worker.start()
    try:
        st = start_router_daemon(
            home, port=0, auto_failover=True, upstream=f"http://127.0.0.1:{srv.server_port}"
        )

        def send():
            return _post_via_router(
                st["port"], ensure_router_secret(home), "default", "fixture", "synthetic", sid
            )

        def trace(n):
            for _ in range(100):
                with database(home) as db:
                    events = db.execute("SELECT * FROM events ORDER BY id").fetchall()
                if len(events) >= n:
                    return events[-1]
                time.sleep(0.03)
            pytest.fail("missing request observation")

        assert send() == (200, "ok")
        assert trace(1)["first_ms"] is not None
        assert send()[0] == 502 and len(calls) == 2
        assert trace(2)["acceptance"] == "unknown"
        with pytest.raises(http.client.IncompleteRead):
            send()
        third = trace(3)
        assert third["delivered"] == 4 and third["outcome"] == "partial stream"
        assert send()[0] == 529 and trace(4)["outcome"] == "overload"
        assert send()[0] == 429 and trace(5)["outcome"] == "throttled"
        assert len(calls) == 5
    finally:
        stop_router_daemon(home)
        srv.shutdown()
        srv.server_close()


def test_handoff_fork_leaves_real_child_and_files(isolated_env, tmp_path):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    shared = home / ".claude-shared"
    pad = (
        shared / "tmp" / claude_tmp_dirname() / "s" / scratchpad_hash(sid) / "scratchpad" / "proof"
    )
    pad.parent.mkdir(parents=True)
    pad.write_text("persist")
    transcript = shared / "projects" / "example" / (sid + ".jsonl")
    transcript.parent.mkdir()
    transcript.write_text(json.dumps({"cwd": str(tmp_path)}) + "\n")
    task = shared / "tasks" / sid / "2.json"
    before = [f.read_bytes() for f in (pad, task, transcript)]
    pid = os.getpid()
    record = home / ".claude/sessions" / f"{pid}.json"
    record.parent.mkdir(exist_ok=True)
    record.write_text(json.dumps(dict(pid=pid, sessionId=sid, cwd=str(tmp_path))))
    proc = subprocess.Popen([BASE_PYTHON, "-c", "import time;time.sleep(45)"])
    try:
        run = subprocess.run(
            [sys.executable, "-m", "claude_hub", "handoff", sid, "--to", "work", "--fork"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        launched = json.loads(run.stdout.splitlines()[-1])
        assert "--fork-session" in launched["args"] and sid in launched["args"]
        assert launched["CLAUDE_CODE_TASK_LIST_ID"] == sid
        assert launched["CLAUDE_ACCOUNT_PROFILE"] == "work"
        assert os.path.samefile(launched["cwd"], tmp_path)
        assert os.path.samefile(launched["CLAUDE_CODE_TMPDIR"], shared / "tmp")
        assert os.getpid() == pid and proc.poll() is None
        assert [f.read_bytes() for f in (pad, task, transcript)] == before
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_unconfirmed_fork_attach_is_an_error(isolated_env, monkeypatch):
    from claude_hub.handoff import _start_bg_and_attach

    monkeypatch.setattr(
        "claude_hub.handoff._run_bg", lambda cmd, env: subprocess.CompletedProcess(cmd, 0, "", "")
    )
    assert (
        _start_bg_and_attach(
            ["mock"],
            ["mock"],
            "work",
            {},
            isolated_env["home"],
            isolated_env["reg"],
            attach=True,
            expected_sid=isolated_env["session_id"],
            forked=True,
        )
        == 1
    )
