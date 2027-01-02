"""P023: installed sidecar retains a child through pressure and explicit Resume.

python3 -I -B checks/direct_recovery.py /absolute/engine/bin/sqwidix /new/output
Only synthetic process-local metrics and a loopback HTTP model are used.
No memory exhaustion, heavy build, or delayed side effect is replayed.
"""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
ENTRY = '''import json, sys, time
from pathlib import Path
from dataclasses import replace
from sqwidix import cli, loop
from sqwidix.resource_passport import measure_resources
metrics = Path(sys.argv.pop(1))
def metric():
    return json.loads(metrics.read_text())
class Clock:
    def time(self):
        return metric()["at"]
    def __getattr__(self, name):
        return getattr(time, name)
def observe(workspace):
    row = metric()
    return replace(measure_resources(workspace), observed_at=row["at"], cpu_count=8, load1=0.0,
                   ram_total_bytes=16384*1024*1024, ram_available_bytes=row["ram"]*1024*1024)
loop.time = Clock()
loop.measure_resources = observe
raise SystemExit(cli.main(sys.argv[1:]))
'''


def main(cli: Path, destination: Path):
    destination.mkdir(mode=0o700)
    for leaf in ("home", "temp", "work"):
        (destination / leaf).mkdir(mode=0o700)
    work = destination / "work"
    (work / "input.txt").write_text("light recovery proof\n")
    metrics = destination / "metrics.json"
    epoch = time.time()
    metrics.write_text(json.dumps({"at": epoch, "ram": 8192}))
    entry = destination / "entry.py"
    entry.write_text(ENTRY)
    mock = runpy.run_path(str(ROOT / "harness/tests/fixtures/mock_provider.py"))
    connection_class = runpy.run_path(str(ROOT / "checks/direct_headroom.py"))["Connection"]
    actions = [
        {"action": "spawn", "params": {"role": "researcher", "goal": "Inspect the held fixture", "task_id": "held-fixture"}},
        {"action": "wait_children", "params": {}},
        {"action": "read", "params": {"path": "input.txt"}},
        {"action": "finish", "params": {"summary": "Light read completed; child retained"}},
        {"action": "wait_children", "params": {}},
        {"action": "wait_children", "params": {}},
        {"action": "finish", "params": {"summary": "Held fixture inspected"}},
        {"action": "finish", "params": {"summary": "Held receipt collected"}},
    ]

    class State(mock["MockState"]):
        def next_entry(self, body):
            index, value = super().next_entry(body)
            if index in (1, 4, 5):
                offset, ram = {1: (1, 16), 4: (100, 8192), 5: (105, 8192)}[index]
                metrics.write_text(json.dumps({"at": epoch + offset, "ram": ram}))
            return index, value

    state = State(actions, destination / "provider.jsonl")
    receipts = []
    all_events = []
    env = {"HOME": str(destination / "home"), "TMPDIR": str(destination / "temp"), "PATH": os.defpath,
           "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    with ThreadingHTTPServer(("127.0.0.1", 0), mock["make_handler"](state)) as provider:
        thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        config = destination / "sqwidix.toml"
        config.write_text(f'[model]\nbase_url = "http://127.0.0.1:{provider.server_port}/v1"\nmodel = "mock"\ntimeout = 5\n'
                          f'[workspace]\nroot = {json.dumps(str(work))}\n[session]\ndir = {json.dumps(str(destination / "sessions"))}\n'
                          '[jev]\nmode = "off"\n[cycle]\nprofile = "simple"\n')
        try:
            for phase, resume in enumerate((False, True)):
                with (destination / f"sidecar-{phase}.stderr").open("x") as errors, subprocess.Popen(
                    [str(cli.with_name("python")), "-I", "-B", str(entry), str(metrics), "sidecar", "--json", "--config", str(config)],
                    cwd=destination, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                    text=True, encoding="utf-8", bufsize=1,
                ) as process:
                    connection = connection_class(process)
                    try:
                        connection.event("ready")
                        connection.command("start", cycle="c-recovery", session="s-recovery", resume=resume,
                                           workspace=str(work), goal="Inspect the queued fixture", role="lead", permission="full",
                                           network="denied", plan_before_edit=False, deadline={"kind": "minutes", "minutes": 1},
                                           limits={"steps": 20, "seconds": 60})
                        done = connection.event("finished")
                        connection.command("shutdown")
                        assert process.wait(timeout=8) == (0 if resume else 1)
                    finally:
                        if process.poll() is None:
                            process.stdin.close()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.terminate()
                                process.wait(timeout=5)
                        connection.reader.join(timeout=2)
                checkpoint = json.loads((destination / "sessions/s-recovery/checkpoint.json").read_text())
                all_events.extend(connection.events)
                if not resume:
                    assert done["partial"] and done["stop_reason"] == "waiting_resources"
                    assert checkpoint["finished"] is False and checkpoint["resource_governor"]["slots"] == 0
                    held = checkpoint["children"]["queue"]
                    assert len(held) == 1
                    child_id = held[0][0]
                    assert not any(row.get("event") == "child_spawned" for row in connection.events)
                    first_checkpoint = checkpoint
                else:
                    assert done["partial"] is False and done["stop_reason"] == "finish"
                    assert checkpoint["children"]["queue"] == []
                receipts.append(done)
        finally:
            provider.shutdown()
            thread.join(timeout=2)
    posts = [json.loads(line) for line in (destination / "provider.jsonl").read_text().splitlines()]
    assert len(posts) == 8 and "light recovery proof" in posts[3]["last"]
    assert all(not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(row["keys"]) for row in posts)
    starts = [row for row in all_events if row.get("event") == "child_spawned"]
    assert len(starts) == 1 and starts[0]["child_id"] == child_id
    assert receipts[0]["cycle"] == receipts[1]["cycle"] and receipts[0]["session"] == receipts[1]["session"]
    assert (work / "input.txt").read_text() == "light recovery proof\n"
    rows = [json.loads(line) for line in (destination / "sessions/s-recovery/session.jsonl").read_text().splitlines()]
    assert len([row for row in rows if row.get("kind") == "agent_started" and row.get("agent") == child_id]) == 1
    result = {"schema": 1, "card": "P023", "provider_posts": len(posts), "held_child": child_id,
              "same_cycle_session": True, "child_starts": len(starts), "explicit_resume": True,
              "checkpoints": {"paused_finished": first_checkpoint["finished"], "final_finished": checkpoint["finished"]},
              "issuance": [{key: row[key] for key in ("slots", "limited", "reason") if key in row}
                           for row in rows if row.get("kind") == "resource_issuance"],
              "receipts": receipts, "metric_scope": "process-local synthetic RAM and wall clock, not real pressure"}
    (destination / "recovery.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"output": str(destination / "recovery.json"), "provider_posts": len(posts),
                      "held_child": child_id, "child_starts": len(starts), "same_cycle_session": True}))


if __name__ == "__main__":
    if len(sys.argv) != 3 or not __debug__:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute())
