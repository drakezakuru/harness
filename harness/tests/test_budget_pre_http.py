"""CLI subprocess + actual HTTP transport, with a deterministic local endpoint."""

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread


def test_token_budget_config_is_rejected_before_any_http(tmp_path):
    """A20: [limits].tokens is a startup error; the model endpoint is never called."""
    posts = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append(body["model"])
            self.send_error(500)

    config = tmp_path / "harness.toml"
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            config.write_text(
                f'[model]\nbase_url = "http://127.0.0.1:{server.server_port}"\nmodel = "test/old-default"\n'
                f'[workspace]\nroot = "{tmp_path / "work"}"\n'
                f'[session]\ndir = "{tmp_path / "sessions"}"\n[limits]\ntokens = 30\n',
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, "-m", "sqwidix.cli", "run", "--offline", "--mode", "ultra", "--json",
                 "--config", str(config), "looping job"],
                check=False, capture_output=True, text=True, timeout=10,
            )
            output = result.stdout + result.stderr
            assert result.returncode != 0, output
            assert "A20" in output and "tokens" in output, output
            assert posts == []  # the config is rejected before any model call
            print(f"HTTP POST models={posts}; CLI rejected [limits].tokens with A20")
        finally:
            server.shutdown()
            thread.join()


def test_slow_http_job_releases_window_for_next_job(tmp_path):
    release = Event()
    posts = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append(body["model"])
            if body["model"] == "loopback/slow":
                release.wait(10)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"{\\"action\\":\\"finish\\",\\"params\\":{\\"summary\\":\\"ok\\"}}"}}],'
                             b'"usage":{"prompt_tokens":10,"completion_tokens":5}}')

    config = tmp_path / "harness.toml"
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            def run(model, seconds):
                config.write_text(
                    f'[model]\nbase_url = "http://127.0.0.1:{server.server_port}"\nmodel = "{model}"\ntimeout = 30\n'
                    f'[workspace]\nroot = "{tmp_path / "work"}"\n'
                    f'[session]\ndir = "{tmp_path / "sessions"}"\n[limits]\nseconds = {seconds}\n',
                    encoding="utf-8",
                )
                return subprocess.run(
                    [sys.executable, "-m", "sqwidix.cli", "run", "--offline", "--mode", "ultra", "--json", "--config", str(config), "job"],
                    check=False, capture_output=True, text=True, timeout=8,
                )

            slow = run("loopback/slow", 0.5)
            assert slow.returncode == 1 and "seconds_exhausted:" in slow.stdout, (slow.stdout, slow.stderr)
            fast = run("loopback/fast", 2)
            assert fast.returncode == 0, (fast.stdout, fast.stderr)
            assert posts == ["loopback/slow", "loopback/fast"]
            print(f"HTTP POST models={posts}; CLI exits={slow.returncode},{fast.returncode}; first seconds_exhausted")
        finally:
            release.set()
            server.shutdown()
            thread.join()
