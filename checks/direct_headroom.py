"""P022: installed sidecar keeps light reads live and gates trusted process starts.

python3 -I -B checks/direct_headroom.py /absolute/engine/bin/sqwidix /new/output
Synthetic RAM is confined to disposable installed CLI processes. The allowlist
contains a tiny executable named cargo that writes one marker, not a real build.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import runpy
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
FAULT_ENTRY = '''import sys, time
from dataclasses import replace
from sqwidix import cli, loop, verification
from sqwidix.verification import compute_allowlist_sha256
kind = sys.argv.pop(1)
if kind == "digest":
    print(compute_allowlist_sha256({"build": (sys.argv[1],)}))
    raise SystemExit(0)
from sqwidix.resource_passport import measure_resources
ram = {"low": 16, "unknown": None, "build_floor": 1024, "healthy": 8192}[kind]
def observe(workspace):
    return replace(measure_resources(workspace), observed_at=time.time(), cpu_count=8, load1=0.0,
                   ram_total_bytes=16384 * 1024 * 1024, ram_available_bytes=None if ram is None else ram * 1024 * 1024)
loop.measure_resources = verification.measure_resources = observe
raise SystemExit(cli.main(sys.argv[1:]))
'''


class Connection:
    def __init__(self, process: subprocess.Popen[str]):
        self.process = process
        self.frames = Queue()
        self.events = []
        self.replies = {}
        self.serial = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                self.frames.put(json.loads(line))
        finally:
            self.frames.put(None)

    def until(self, done):
        deadline = time.monotonic() + 15
        while not done():
            try:
                frame = self.frames.get(timeout=max(0, deadline - time.monotonic()))
            except Empty:
                raise AssertionError("Timed out waiting for sidecar") from None
            assert frame is not None, "Sidecar closed before its receipt"
            if "event" in frame:
                self.events.append(frame)
            else:
                self.replies[frame["id"]] = frame

    def event(self, name):
        self.until(lambda: any(frame.get("event") == name for frame in self.events))
        return next(frame for frame in self.events if frame.get("event") == name)

    def command(self, command, **params):
        self.serial += 1
        ident = str(self.serial)
        self.process.stdin.write(json.dumps({"v": 1, "id": ident, "cmd": command, **params}) + "\n")
        self.process.stdin.flush()
        self.until(lambda: ident in self.replies)
        reply = self.replies.pop(ident)
        assert reply["ok"], reply
        return reply["result"]


def main(cli: Path, destination: Path):
    destination.mkdir(mode=0o700)
    python = cli.with_name("python")
    installed = subprocess.run([str(python), "-I", "-B", "-c",
                               "import sqwidix,sys; assert sqwidix.__file__.startswith(sys.prefix + '/'); print(sys.version.split()[0])"],
                              check=True, capture_output=True, text=True, timeout=10)
    injection = destination / "entry.py"
    injection.write_text(FAULT_ENTRY)
    mock = runpy.run_path(str(ROOT / "harness/tests/fixtures/mock_provider.py"))
    results = []
    for kind in ("low", "unknown", "build_floor", "healthy"):
        root = destination / kind
        root.mkdir(mode=0o700)
        for leaf in ("home", "temp", "work", "bin"):
            (root / leaf).mkdir(mode=0o700)
        work = root / "work"
        (work / "input.txt").write_text("light headroom proof\n")
        marker = work / "build-marker.txt"
        build = root / "bin/cargo"
        build.write_text(f"#!{python} -I\nfrom pathlib import Path\nPath('build-marker.txt').write_text('trusted fixture started\\n')\n")
        build.chmod(0o700)
        digest = subprocess.run([str(python), "-I", "-B", str(injection), "digest", str(build)],
                                check=True, capture_output=True, text=True, timeout=10).stdout.strip()
        actions = [{"action": "read", "params": {"path": "input.txt"}},
                   {"action": "finish", "params": {"summary": "Only the observed light read is complete"}}]
        log = root / "mock.jsonl"
        state = mock["MockState"](actions, log)
        with ThreadingHTTPServer(("127.0.0.1", 0), mock["make_handler"](state)) as provider:
            thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            config = root / "sqwidix.toml"
            config.write_text(f'[model]\nbase_url = "http://127.0.0.1:{provider.server_port}/v1"\nmodel = "mock"\ntimeout = 5\n'
                              f'[workspace]\nroot = {json.dumps(str(work))}\n[session]\ndir = {json.dumps(str(root / "sessions"))}\n'
                              '[jev]\nmode = "off"\n[verification.allowlist]\n'
                              f'build = [{json.dumps(str(build))}]\n')
            env = {"HOME": str(root / "home"), "PATH": os.defpath, "LANG": "C.UTF-8", "TMPDIR": str(root / "temp"),
                   "PYTHONDONTWRITEBYTECODE": "1"}
            try:
                with (root / "sidecar.stderr").open("x") as errors, subprocess.Popen(
                    [str(python), "-I", "-B", str(injection), kind, "sidecar", "--json", "--config", str(config)],
                    cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                    text=True, encoding="utf-8", bufsize=1,
                ) as process:
                    connection = Connection(process)
                    try:
                        connection.event("ready")
                        connection.command("start", cycle=f"headroom-{kind}", session=f"headroom-{kind}", resume=False,
                                           workspace=str(work), goal="Read input.txt, then run the trusted check if admitted", role="lead",
                                           permission="full", network="denied", deadline={"kind": "minutes", "minutes": 1},
                                           plan_before_edit=False, limits={"steps": 10, "seconds": 60},
                                           verification_policy={"allowlist_sha256": digest, "review": False, "max_verify_retries": 0})
                        done = connection.event("finished")
                        connection.command("shutdown")
                        assert process.wait(timeout=10) == (0 if kind == "healthy" else 1)
                    finally:
                        if process.poll() is None:
                            process.stdin.close()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.terminate()
                                process.wait(timeout=5)
                        connection.reader.join(timeout=2)
                rows = [json.loads(line) for line in (root / "sessions" / f"headroom-{kind}" / "session.jsonl").read_text().splitlines()]
                posts = [json.loads(line) for line in log.read_text().splitlines()]
                assert len(posts) == len(actions)
                assert "light headroom proof" in posts[-1]["last"], "real read must reach the next provider observation"
                assert all(not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(row["keys"]) for row in posts)
                assert (work / "input.txt").read_text() == "light headroom proof\n"
                evidence = done["evidence"]
                assert len(evidence) == 1 and evidence[0]["check_id"] == "build"
                check = evidence[0]
                if kind == "healthy":
                    assert marker.read_text() == "trusted fixture started\n"
                    assert check["status"] == "pass" and check["exit_code"] == 0 and done["partial"] is False
                else:
                    expected = "resource_measurement_unavailable" if kind == "unknown" else "resource_ram_headroom"
                    assert not marker.exists(), "trusted build process must not start"
                    assert check["status"] == "infra" and check["error_code"] == expected and check["exit_code"] is None
                    assert done["partial"] is True and done["stop_reason"] == "verification_failed"
                result = {"case": kind, "provider_posts": len(posts), "light_read_observed": True,
                          "trusted_marker_present": marker.exists(), "finished_partial": done["partial"],
                          "stop_reason": done["stop_reason"], "verification": check,
                          "synthetic_available_mib": {"low": 16, "unknown": None, "build_floor": 1024, "healthy": 8192}[kind],
                          "events": len(connection.events)}
                results.append(result)
                (root / "receipt.json").write_text(json.dumps(done, ensure_ascii=False, indent=2) + "\n")
            finally:
                provider.shutdown()
                thread.join(timeout=2)
    profile = {"schema": 1, "card": "P022", "python": installed.stdout.strip(), "profiles": results,
               "entry": "installed cli.main sidecar; ordinary start through JSONL and loopback HTTP",
               "fault_scope": "process-local synthetic RAM/CPU; no real exhaustion or browser/build workload",
               "trusted_build_fixture_sha256": hashlib.sha256(build.read_bytes()).hexdigest()}
    (destination / "headroom.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"output": str(destination / "headroom.json"), "profiles": results}))


if __name__ == "__main__":
    if len(sys.argv) != 3 or not __debug__:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute())
