"""Upgrade and rollback check on copied data (the v0.1.2 recipe as code).

Installs the baseline wheel, interrupts a session, installs the candidate,
resumes the old checkpoint, then rolls back on a copy of the data and resumes
a checkpoint written by the candidate. A loopback HTTP fixture serves the
model: no network, no keys, no spend.

Usage:
    python3 -I -B scripts/check-upgrade-rollback.py \
        --baseline DIR --candidate DIR --old 0.1.2 --new 0.1.3 --work DIR
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


def _scripted(old: str, new: str) -> list[object]:
    return [
        {"action": "write", "params": {"path": "original.txt", "content": f"original v{old} data\n"}},
        "ERR",
        {"action": "finish", "params": {"summary": f"Resumed the v{old} checkpoint in v{new}"}},
        {"action": "write", "params": {"path": "rollback-probe.txt", "content": f"written by v{new}\n"}},
        "ERR",
        {"action": "finish", "params": {"summary": f"Resumed the v{new} checkpoint in rolled-back v{old}"}},
    ]


class Fixture(BaseHTTPRequestHandler):
    scripted: list[object] = []
    calls: list[list[dict]] = []

    def respond(self, body: dict, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.respond({"data": [{"id": "upgrade-fixture"}]})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/classify"):
            self.respond({"results": [{"scores": {"нет": 0}}]})
            return
        assert self.headers["Authorization"] == "Bearer upgrade-fixture"
        assert body["model"] == "upgrade-fixture"
        self.calls.append(body["messages"])
        reply = self.scripted[len(self.calls) - 1]
        if reply == "ERR":
            self.respond({"error": {"message": "Deterministic offline upgrade interruption"}}, status=404)
            return
        self.respond({"choices": [{"message": {"content": json.dumps(reply)}}],
                      "usage": {"prompt_tokens": 12, "completion_tokens": 6}})

    def log_message(self, *args: object) -> None:
        return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Upgrade and rollback check on copied data")
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--old", required=True)
    parser.add_argument("--new", required=True)
    parser.add_argument("--work", required=True)
    args = parser.parse_args(argv)

    baseline, candidate = Path(args.baseline).resolve(), Path(args.candidate).resolve()
    root = Path(args.work).resolve()
    Fixture.scripted = _scripted(args.old, args.new)
    Fixture.calls = []

    config = root / "state/harness.toml"
    home = root / "state/home"
    work = root / "state/work"
    sessions = root / "state/sessions"
    for path in (home, work, sessions):
        path.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / "config"),
               XDG_STATE_HOME=str(home / "state"))
    env.pop("PYTHONPATH", None)
    key_file = root / "state/model.key"
    key_file.write_text("SQWIDIX_API_KEY=upgrade-fixture\n", encoding="utf-8")
    key_file.chmod(0o600)

    venv = root / "venv"
    if not (venv / "bin/python").exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=120)
    python = venv / "bin/python"
    cli = venv / "bin/sqwidix"

    def command(args_list, expected=0, run_env=None, cwd=None):
        proc = subprocess.run([str(cli), *args_list], env=run_env or env, cwd=cwd or work,
                              capture_output=True, text=True, timeout=60)
        assert proc.returncode == expected, (args_list, proc.returncode, proc.stdout, proc.stderr)
        return proc.stdout

    def installed_version() -> str:
        return subprocess.check_output(
            [str(python), "-I", "-c",
             "from importlib.metadata import version; print(version('sqwidix'))"], text=True).strip()

    def install(directory: Path, version: str, force: bool = False) -> None:
        cmd = [str(python), "-m", "pip", "install", "--upgrade", "-q"]
        if force:
            cmd += ["--force-reinstall", "--no-deps"]
        cmd.append(str(directory / "harness"))
        subprocess.run(cmd, env=env, check=True, timeout=300)
        assert installed_version() == version, (directory, installed_version(), version)
        print("Installed", version, flush=True)

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as srv:
        Thread(target=srv.serve_forever, daemon=True).start()
        uri = f"http://127.0.0.1:{srv.server_port}"
        cfg = (f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\ncheckpoint_every = 1\n'
               f'[model]\nbase_url = "{uri}/v1"\nmodel = "upgrade-fixture"\nkey_file = "{key_file}"\n'
               f'[jev]\nurl = "{uri}"\n[limits]\nsteps = 8\n')
        config.write_text(cfg, encoding="utf-8")
        config.chmod(0o600)
        options = ["--offline", "--config", str(config)]

        install(baseline, args.old)
        first = command(["run", *options, "--mode", "ultra", "--json", "Write original.txt once"],
                        expected=1)
        assert "model_error" in first, first
        data = work / "original.txt"
        assert data.read_text(encoding="utf-8") == f"original v{args.old} data\n"
        metadata = data.stat()
        checkpoint, = sessions.glob("*/checkpoint.json")
        session_a = checkpoint.parent.name
        snapshot = json.loads(checkpoint.read_text(encoding="utf-8"))
        assert not snapshot["finished"] and snapshot["stop_reason"] == "model_error", snapshot

        install(candidate, args.new)
        assert command(["--version"]).strip() == f"sqwidix {args.new}"
        assert "model_listed" in command(["doctor", *options, "--json"])
        assert session_a in command(["sessions", "list", *options, "--json"])
        assert "original.txt" in command(["sessions", "show", session_a, *options, "--json"])
        result = command(["sessions", "resume", session_a, *options, "--json"])
        assert f"Resumed the v{args.old} checkpoint in v{args.new}" in result, result
        assert len(Fixture.calls) == 3 and "original.txt" in json.dumps(Fixture.calls[2])
        assert data.stat().st_mtime_ns == metadata.st_mtime_ns
        assert data.read_text(encoding="utf-8") == f"original v{args.old} data\n"
        assert json.loads(checkpoint.read_text(encoding="utf-8"))["finished"]
        assert config.read_text(encoding="utf-8") == cfg and key_file.stat().st_mode & 0o777 == 0o600
        print(f"Upgrade passed: v{args.old} profile/key kept, checkpoint resumed in v{args.new}, "
              "artifact unchanged", flush=True)

        second = command(["run", *options, "--mode", "ultra", "--json", "Write rollback-probe.txt once"],
                         expected=1)
        assert "model_error" in second, second
        probe = work / "rollback-probe.txt"
        assert probe.read_text(encoding="utf-8") == f"written by v{args.new}\n"
        probe_meta = probe.stat()
        unfinished = [p.parent.name for p in sessions.glob("*/checkpoint.json")
                      if not json.loads(p.read_text(encoding="utf-8"))["finished"]]
        assert len(unfinished) == 1, unfinished
        session_b = unfinished[0]
        assert session_b != session_a

        copy = root / "state-copy"
        if copy.exists():
            shutil.rmtree(copy)
        copy.mkdir()
        for name in ("home", "work", "sessions"):
            subprocess.run(["cp", "-a", str(root / "state" / name), str(copy / name)], check=True)
        key_copy = copy / "model.key"
        subprocess.run(["cp", "-p", str(key_file), str(key_copy)], check=True)
        cfg_copy = copy / "harness.toml"
        cfg_copy.write_text(cfg.replace(str(work), str(copy / "work"))
                            .replace(str(sessions), str(copy / "sessions"))
                            .replace(str(key_file), str(key_copy)), encoding="utf-8")
        cfg_copy.chmod(0o600)
        env_copy = dict(env, HOME=str(copy / "home"), XDG_CONFIG_HOME=str(copy / "home" / "config"),
                        XDG_STATE_HOME=str(copy / "home" / "state"))

        install(baseline, args.old, force=True)
        assert command(["--version"]).strip() == f"sqwidix {args.old}"
        copy_options = ["--offline", "--config", str(cfg_copy)]
        assert "model_listed" in command(["doctor", *copy_options, "--json"], run_env=env_copy)
        listing = command(["sessions", "list", *copy_options, "--json"], run_env=env_copy)
        assert session_a in listing and session_b in listing, listing
        assert ("rollback-probe.txt"
                in command(["sessions", "show", session_b, *copy_options, "--json"], run_env=env_copy))
        rolled = command(["sessions", "resume", session_b, *copy_options, "--json"],
                         run_env=env_copy, cwd=copy / "work")
        assert f"Resumed the v{args.new} checkpoint in rolled-back v{args.old}" in rolled, rolled
        assert len(Fixture.calls) == 6
        probe_copy = copy / "work" / "rollback-probe.txt"
        assert probe_copy.read_text(encoding="utf-8") == f"written by v{args.new}\n"
        assert probe_copy.stat().st_mtime_ns == probe_meta.st_mtime_ns
        b_checkpoint = next(p for p in (copy / "sessions").glob("*/checkpoint.json")
                            if p.parent.name == session_b)
        assert json.loads(b_checkpoint.read_text(encoding="utf-8"))["finished"]
        assert cfg_copy.read_text(encoding="utf-8").startswith("[workspace]")
        assert key_copy.stat().st_mode & 0o777 == 0o600
    print(f"Rollback passed: v{args.old} opens the copied profile, lists and resumes the "
          f"v{args.new} checkpoint, artifacts unchanged", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
