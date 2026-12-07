"""Real CLI, HTTP transport and disk persistence; only the model endpoint is scripted."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread


def test_cli_http_memory_survives_process_restart_and_is_user_scoped(tmp_path):
    seen = []
    sample = tmp_path / "sample.txt"
    sample.write_text("verified-local-file", encoding="utf-8")

    class Endpoint(BaseHTTPRequestHandler):
        def respond(self, payload):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_GET(self):
            if self.path != "/models":
                return self.send_error(404)
            self.respond({"data": [{"id": "memory-test"}]})

        def do_POST(self):
            if self.path != "/chat/completions":
                return self.send_error(404)
            messages = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
            seen.append(messages)
            action = ({"action": "read", "params": {"path": str(sample)}} if len(seen) <= 3 else
                      {"action": "finish", "params": {"summary": "Read the local file and verified its contents"}})
            self.respond({"choices": [{"message": {"content": json.dumps(action)}}],
                          "usage": {"prompt_tokens": 10, "completion_tokens": 5}})

    db = tmp_path / "memory.db"
    sessions = tmp_path / "sessions"
    with HTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for user, goal in (("one", "Profile: color=orchid. Remember that the atlas is purple."),
                               ("one", "Review the atlas"), ("two", "Review the atlas")):
                config = tmp_path / f"{user}.toml"
                config.write_text(
                    f'[model]\nbase_url = "http://127.0.0.1:{server.server_port}"\nmodel = "memory-test"\n'
                    f'[workspace]\nroot = "{tmp_path}"\n[session]\ndir = "{sessions}"\n'
                    f'[memory]\nenabled = true\nuser_id = "{user}"\ndb_path = "{db}"\n', encoding="utf-8",
                )
                run = subprocess.run([sys.executable, "-m", "sqwidix.cli", "run", "--offline", "--mode", "ultra", "--config",
                                      str(config), goal], capture_output=True, text=True, timeout=15, check=False,
                                     env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                                          "no_proxy": "127.0.0.1"})
                assert run.returncode == 0, (run.stdout, run.stderr)
        finally:
            server.shutdown()
            thread.join()

    assert len(seen) == 6
    assert all("<hidden_prompt>" in messages[0]["content"] for messages in seen)
    assert any("verified-local-file" in msg["content"] for msg in seen[3][1:])
    assert "color=orchid" in seen[4][0]["content"] and "the atlas is purple" in seen[4][0]["content"]
    assert "the atlas is purple" not in seen[5][0]["content"] and "orchid" not in seen[5][0]["content"]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT user_id, field_key, value FROM memory_profile").fetchall() == [
            ("one", "color", "orchid")]
        assert conn.execute("SELECT user_id, text FROM memory_fact").fetchall() == [
            ("one", "факт: the atlas is purple")]
        assert conn.execute("SELECT count(*) FROM skill WHERE origin = 'auto'").fetchone() == (1,)
    assert len(list(tmp_path.glob("*.base-prompt.txt"))) == 2
    checkpoints = list(sessions.glob("*/checkpoint.json"))
    assert len(checkpoints) == 3
    assert all("<hidden_prompt>" not in cp.read_text(encoding="utf-8") for cp in checkpoints)
