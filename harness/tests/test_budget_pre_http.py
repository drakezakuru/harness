"""CLI subprocess + actual HTTP transport, with a deterministic local endpoint."""

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread


def test_budget_survives_model_switch_over_http(tmp_path):
    posts = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/models" else 404)
            self.end_headers()

        def do_POST(self):
            if self.path != "/chat/completions":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append(body["model"])
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({
                "choices": [{"message": {"content": '{"action":"wait_children"}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }).encode())

    config = tmp_path / "harness.toml"
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            def run(model, tokens, *args):
                config.write_text(
                    f'[model]\nbase_url = "http://127.0.0.1:{server.server_port}"\nmodel = "{model}"\n'
                    f'[workspace]\nroot = "{tmp_path / "work"}"\n'
                    f'[session]\ndir = "{tmp_path / "sessions"}"\n[limits]\ntokens = {tokens}\n',
                    encoding="utf-8",
                )
                result = subprocess.run(
                    [sys.executable, "-m", "harness.cli", "run", "--offline", "--mode", "ultra", "--json", "--config", str(config), *args],
                    check=False, capture_output=True, text=True, timeout=10,
                )
                assert result.returncode == 1, (result.stdout, result.stderr)
                events = [json.loads(line) for line in result.stdout.splitlines()]
                assert events and events[-1]["error"]["message"].startswith("tokens_exhausted:"), (
                    result.stdout, result.stderr,
                )
                return next(e["thread_id"] for e in events if e["type"] == "thread.started")

            sid = run("test/old-default", 30, "looping job")
            assert posts == ["test/old-default"] * 2
            run("own/gpt-6.1-sol", 45, "--resume", sid)
            assert posts == ["test/old-default", "test/old-default", "own/gpt-6.1-sol"]
            print(f"HTTP POST models={posts}; both CLI runs exited 1 / tokens_exhausted")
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
                    [sys.executable, "-m", "harness.cli", "run", "--offline", "--mode", "ultra", "--json", "--config", str(config), "job"],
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
