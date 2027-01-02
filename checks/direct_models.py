"""P024: installed main/optional-light routing through real CLI and sidecar entrypoints.

python3 -I -B checks/direct_models.py /absolute/engine/bin/sqwidix /new/output
Only loopback synthetic providers and private HOME/work/temp are used. Model
failures return to the parent as observations, never as automatic query replay.
"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]


def action(name, **params):
    return {"action": name, "params": params}


class Provider:
    def __init__(self, model, replies, *, deny=False):
        self.model, self.replies, self.deny = model, list(replies), deny
        self.posts = []
        self.problems = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def send(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.send(200, {"data": [{"id": owner.model}]})

            def do_POST(self):
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                owner.posts.append({"model": data.get("model"), "keys": sorted(data),
                                    "last": str(data.get("messages", [{}])[-1].get("content", ""))})
                if data.get("model") != owner.model or not data.get("messages") or {
                        "max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(data):
                    owner.problems.append("unexpected request shape")
                    self.send(400, {})
                elif owner.deny:
                    self.send(401, {"error": {"code": "access_denied", "message": "synthetic route refusal"}})
                elif not owner.replies:
                    owner.problems.append("unexpected additional POST")
                    self.send(400, {})
                else:
                    reply = owner.replies.pop(0)
                    self.send(200, {"choices": [{"message": {"content": json.dumps(reply)}}],
                                    "usage": {"prompt_tokens": 17, "completion_tokens": 8}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()


def main(cli, destination):
    destination.mkdir(mode=0o700)
    connection_class = runpy.run_path(str(ROOT / "checks/direct_headroom.py"))["Connection"]
    fixture = json.loads((ROOT / "checks/fixtures/direct-s.json").read_text())
    profiles = []
    for kind in ("no-mini-S", "healthy", "denied", "complex", "same-id"):
        root = destination / kind
        root.mkdir(mode=0o700)
        for leaf in ("home", "temp", "work"):
            (root / leaf).mkdir(mode=0o700)
        work = root / "work"
        (work / "input.txt").write_text("light route file proof\n")
        env = {"HOME": str(root / "home"), "PATH": os.defpath, "TMPDIR": str(root / "temp"),
               "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        light_name = "main-fixture" if kind == "same-id" else "light-fixture"
        child_goal = "Review the concurrent algorithm and architecture" if kind == "complex" else "Locate input.txt"
        scripted = [action("spawn", role="researcher", goal=child_goal), action("wait_children")]
        if kind == "no-mini-S":
            (work / "calc.py").write_text(fixture["before"])
            (work / "test_calc.py").write_text(fixture["test"])
            scripted = [action("read", path="calc.py"), action("read", path="test_calc.py"),
                        action("write", path="calc.py", content=fixture["after"]),
                        action("write", path="test_calc.py", content=fixture["test"] + fixture["boundaries"])]
        elif kind == "denied":
            scripted += [action("read", path="input.txt")]
        elif kind == "complex":
            scripted += [action("read", path="input.txt"), action("finish", summary="Main model inspected the complex fixture")]
        scripted += [action("finish", summary="Observed fixture work completed")]
        light_script = ([action("read", path="input.txt"), action("finish", summary="Light model read the fixture")]
                        if kind in ("healthy", "same-id") else [])
        with Provider("main-fixture", scripted) as primary, Provider(light_name, light_script, deny=kind == "denied") as light:
            cfg = root / "sqwidix.toml"
            body = (f'[model]\nbase_url = "{primary.url}"\nmodel = "main-fixture"\ntimeout = 5\n'
                    f'[workspace]\nroot = {json.dumps(str(work))}\n'
                    f'[session]\ndir = {json.dumps(str(root / "sessions"))}\n'
                    '[jev]\nmode = "off"\n[cycle]\nprofile = "simple"\n')
            if kind != "no-mini-S":
                body += f'[model.mini]\nbase_url = "{light.url}"\nmodel = "{light_name}"\ntimeout = 3\n'
            cfg.write_text(body)
            if kind == "no-mini-S":
                result = subprocess.run([str(cli), "run", "--config", str(cfg), "--non-interactive", "--approval", "ultra", fixture["goal"]],
                                        cwd=root, env=env, capture_output=True, text=True, timeout=25)
                (root / "cli.out").write_text(result.stdout + result.stderr)
                assert result.returncode == 0
                assert (work / "calc.py").read_text() == fixture["after"]
                check = subprocess.run([str(cli.with_name("python")), "-B", "-m", "unittest", "test_calc"], cwd=work, env=env,
                                       capture_output=True, text=True, timeout=8)
                assert check.returncode == 0 and "Ran 4 tests" in check.stderr
                subprocess.run([str(cli.with_name("python")), "-B", "-c", "from calc import price; assert price(251,17)==208 and price(1,1)==0"],
                               cwd=work, env=env, capture_output=True, check=True, timeout=5)
                journal = next((root / "sessions").glob("*/session.jsonl"))
                done = {"partial": False, "stop_reason": "finish"}
                events = []
            else:
                with (root / "sidecar.stderr").open("x") as errors, subprocess.Popen(
                    [str(cli), "sidecar", "--json", "--config", str(cfg)], cwd=root, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True, encoding="utf-8", bufsize=1,
                ) as process:
                    connection = connection_class(process)
                    try:
                        connection.event("ready")
                        connection.command("start", cycle=f"c-{kind}", session=f"s-{kind}", resume=False,
                                           workspace=str(work), goal="Inspect the fixture using the configured routes", role="lead",
                                           permission="full", network="denied", plan_before_edit=False,
                                           deadline={"kind": "minutes", "minutes": 1}, limits={"steps": 15, "seconds": 45})
                        done = connection.event("finished")
                        connection.command("shutdown")
                        assert process.wait(timeout=8) == 0
                    finally:
                        if process.poll() is None:
                            process.stdin.close()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.terminate()
                                process.wait(timeout=5)
                        connection.reader.join(timeout=2)
                    events = connection.events
                journal = root / f"sessions/s-{kind}/session.jsonl"
                assert done["partial"] is False and done["stop_reason"] == "finish"
                assert len([row for row in events if row.get("event") == "child_spawned"]) == 1
            records = [json.loads(line) for line in journal.read_text().splitlines()]
            routes = [row for row in records if row.get("kind") == "model_route"]
            assert primary.problems == [] and light.problems == []
            assert primary.replies == [] and light.replies == []
            if kind == "no-mini-S":
                assert len(primary.posts) == 5 and light.posts == []
                assert not any(row.get("agent") != "root" for row in routes)
            elif kind in ("healthy", "same-id"):
                assert len(primary.posts) == 3 and len(light.posts) == 2
                assert "light route file proof" in light.posts[-1]["last"]
                assert any(row.get("route") == "mini" and row.get("model") == light_name for row in routes)
            elif kind == "denied":
                assert len(primary.posts) == 4 and len(light.posts) == 1
                assert "return_to_main" in primary.posts[2]["last"] and light_name in primary.posts[2]["last"]
                assert "light route file proof" in primary.posts[-1]["last"]
            else:
                assert len(primary.posts) == 5 and light.posts == []
                assert any(row.get("reason") == "complexity_requires_main" and row.get("agent") == "root.1" for row in routes)
            assert (work / "input.txt").read_text() == "light route file proof\n"
            profiles.append({"case": kind, "main_posts": len(primary.posts), "light_posts": len(light.posts),
                             "partial": done["partial"], "stop_reason": done["stop_reason"],
                             "routes": [{key: row[key] for key in ("agent", "route", "model", "reason")} for row in routes],
                             "child_summaries": [row.get("summary") for row in events if row.get("event") == "child_finished"],
                             "input_sha256": hashlib.sha256((work / "input.txt").read_bytes()).hexdigest()})
    output = {"schema": 1, "card": "P024", "profiles": profiles, "entry": "installed CLI run and ordinary JSONL sidecar",
              "provider_scope": "private HOME, synthetic loopback HTTP only; no model object substituted"}
    (destination / "models.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"output": str(destination / "models.json"), "cases": [{"case": row["case"], "main_posts": row["main_posts"], "light_posts": row["light_posts"]} for row in profiles]}))


if __name__ == "__main__":
    if len(sys.argv) != 3 or not __debug__:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute())
