"""Run with an installed wheel's Python in a throwaway HOME, on macOS or Linux."""

import concurrent.futures
import http.client
import http.server
import os
import pathlib
import statistics
import subprocess
import sys
import tempfile
import threading
import time


class Mock(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        parts = [
            b'event: message_start\ndata: {"type":"message_start"}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        self.send_response(200)
        self.send_header("Content-Length", str(sum(map(len, parts))))
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(parts[0])
        self.wfile.flush()
        time.sleep(0.01)
        self.wfile.write(parts[1])


def run(home, upstream):
    os.environ.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CLAUDE_HUB_HOME=str(home),
        CLAUDE_HUB_BIN_DIR=str(home / "bin"),
        CLAUDE_HUB_NO_KEYCHAIN="1",
        CLAUDE_HUB_NO_NOTIFY="1",
        CLAUDE_HUB_ROUTER_PORT="0",
        CLAUDE_HUB_API_BASE=f"http://127.0.0.1:{upstream}",
    )
    from claude_hub.router import ensure_router_secret, start_router_daemon, stop_router_daemon

    exe = pathlib.Path(sys.executable).with_name("claude-hub")
    times = []
    for _ in range(12):
        t = time.perf_counter()
        subprocess.run([exe, "--version"], check=True, stdout=subprocess.DEVNULL)
        times.append((time.perf_counter() - t) * 1000)
    print("cold ms", round(statistics.median(times), 2))
    for account in ("default", "work", "a", "b", "c", "d"):
        profile = home / (".claude" if account == "default" else ".claude-" + account)
        profile.mkdir(mode=0o700)
        (profile / "oauth_token").write_text("synthetic-" + account)
        (profile / "settings.json").write_text("{}")
    os.environ["CLAUDE_HUB_CLAUDE_BIN"] = sys.executable
    subprocess.run([exe, "init", "--no-clone-tmp"], check=True, stdout=subprocess.DEVNULL)
    for args in (["pool", "--dry-run", "--json"], ["status", "--json"]):
        times = []
        for _ in range(12):
            t = time.perf_counter()
            subprocess.run([exe, *args], check=True, stdout=subprocess.DEVNULL)
            times.append((time.perf_counter() - t) * 1000)
        print(args[0], "ms", round(statistics.median(times), 2))
    st = start_router_daemon(home, port=0, auto_failover=False)
    try:
        print(
            "idle KiB",
            subprocess.check_output(["ps", "-p", str(st["pid"]), "-o", "rss="], text=True).strip(),
        )
        secret = ensure_router_secret(home)
        for workers in (1, 6):
            for port in (upstream, st["port"]):

                def send(i, port=port, workers=workers):
                    prefix = "" if port == upstream else f"/r/{secret}/default/bench{i % workers}"
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    t = time.perf_counter()
                    conn.request(
                        "POST",
                        prefix + "/v1/messages",
                        b'{"model":"sonnet","stream":true}',
                        {"Authorization": "Bearer synthetic", "Connection": "close"},
                    )
                    resp = conn.getresponse()
                    assert resp.status == 200 and resp.read(1)
                    first = time.perf_counter()
                    assert b"message_stop" in resp.read()
                    conn.close()
                    return (first - t) * 1000, (time.perf_counter() - t) * 1000

                with concurrent.futures.ThreadPoolExecutor(workers) as executor:
                    list(executor.map(send, range(6)))
                    rows = list(executor.map(send, range(120)))
                print(
                    workers,
                    "direct" if port == upstream else "proxy",
                    [
                        (round(statistics.median(a), 2), round(sorted(a)[113], 2))
                        for a in zip(*rows, strict=True)
                    ],
                )
    finally:
        stop_router_daemon(home)


if __name__ == "__main__":
    http.server.ThreadingHTTPServer.request_queue_size = 64
    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock) as server,
        tempfile.TemporaryDirectory() as tmp,
    ):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        run(pathlib.Path(tmp), server.server_port)
        server.shutdown()
