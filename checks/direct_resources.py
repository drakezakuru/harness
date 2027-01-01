"""P021: installed local CLI resource passport with bounded synthetic faults.

python3 -I -B checks/direct_resources.py /absolute/engine/bin/sqwidix /new/output
Only loopback HTTP is used. Fault injection runs in disposable CLI processes;
no quota, mounts, global environment, or project files are exhausted for a test.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
FAULT_ENTRY = '''import errno, sys, tempfile
from dataclasses import replace
from sqwidix import cli, loop
kind = sys.argv.pop(1)
if kind == "quota":
    def fail(*_args, **_kwargs):
        raise OSError(errno.EDQUOT, "synthetic process-local quota")
    tempfile.TemporaryFile = fail
elif kind == "stale":
    measure = loop.measure_resources
    loop.measure_resources = lambda workspace: replace(measure(workspace), observed_at=0.0)
else:
    raise SystemExit("unknown fixture")
raise SystemExit(cli.main(sys.argv[1:]))
'''


def main(cli: Path, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    python = cli.with_name("python")
    installed = subprocess.run([str(python), "-I", "-B", "-c",
                               "import sqwidix,sys; assert sqwidix.__file__.startswith(sys.prefix + '/'); print(sys.version.split()[0])"],
                              capture_output=True, text=True, check=True, timeout=10)
    fixture = json.loads((ROOT / "checks/fixtures/direct-s.json").read_text())
    mock = runpy.run_path(str(ROOT / "harness/tests/fixtures/mock_provider.py"))
    actions = [
        {"action": "read", "params": {"path": "calc.py"}},
        {"action": "read", "params": {"path": "test_calc.py"}},
        {"action": "write", "params": {"path": "calc.py", "content": fixture["after"]}},
        {"action": "write", "params": {"path": "test_calc.py", "content": fixture["test"] + fixture["boundaries"]}},
        {"action": "finish", "params": {"summary": "S resource preflight verified"}},
    ]
    injection = destination / "fault_entry.py"
    injection.write_text(FAULT_ENTRY)
    profiles = []
    for kind in ("quota", "stale", "healthy"):
        root = destination / kind
        root.mkdir(mode=0o700)
        for leaf in ("home", "work", "temp"):
            (root / leaf).mkdir(mode=0o700)
        work = root / "work"
        (work / "calc.py").write_text(fixture["before"])
        (work / "test_calc.py").write_text(fixture["test"])
        env = {"HOME": str(root / "home"), "PATH": os.defpath, "LANG": "C.UTF-8",
               "TMPDIR": str(root / "temp"), "PYTHONDONTWRITEBYTECODE": "1"}
        log = root / "mock.jsonl"
        state = mock["MockState"](actions, log)
        with ThreadingHTTPServer(("127.0.0.1", 0), mock["make_handler"](state)) as provider:
            thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            config = root / "sqwidix.toml"
            config.write_text(f'[model]\nbase_url = "http://127.0.0.1:{provider.server_port}/v1"\nmodel = "mock"\ntimeout = 5\n'
                              f'[workspace]\nroot = {json.dumps(str(work))}\n[session]\ndir = {json.dumps(str(root / "sessions"))}\n'
                              '[jev]\nmode = "off"\n')
            try:
                prefix = [str(cli)] if kind == "healthy" else [str(python), "-I", "-B", str(injection), kind]
                args = ["run", "--config", str(config), "--non-interactive", "--approval", "ultra", fixture["goal"]]
                run = subprocess.run([*prefix, *args], cwd=root, env=env, capture_output=True, text=True, timeout=30)
                (root / "cli.out").write_text(run.stdout + run.stderr)
                journals = list((root / "sessions").glob("*/session.jsonl"))
                assert len(journals) == 1
                rows = [json.loads(line) for line in journals[0].read_text().splitlines()]
                passport = next(row["resources"] for row in rows if row.get("kind") == "resource_passport")
                expected = {"quota": "temporary_quota_exceeded", "stale": "resource_observation_stale", "healthy": None}[kind]
                assert passport["launch_blocker"] == expected
                assert passport["temp_free_bytes"] > 0 and passport["project_free_bytes"] > 0
                posts = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
                assert all(not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(row["keys"]) for row in posts)
                if kind == "healthy":
                    assert run.returncode == 0 and len(posts) == 5
                    assert (work / "calc.py").read_text() == fixture["after"]
                    assert (work / "test_calc.py").read_text() == fixture["test"] + fixture["boundaries"]
                    check = subprocess.run([str(python), "-B", "-m", "unittest", "test_calc"], cwd=work, env=env,
                                           capture_output=True, text=True, timeout=10)
                    assert check.returncode == 0 and "Ran 4 tests" in check.stderr
                    subprocess.run([str(python), "-B", "-c", "from calc import price; assert price(251,17)==208 and price(1,1)==0"],
                                   cwd=work, env=env, check=True, capture_output=True, timeout=5)
                else:
                    assert run.returncode == 1 and posts == []
                    assert (work / "calc.py").read_text() == fixture["before"]
                    assert (work / "test_calc.py").read_text() == fixture["test"]
                doctor_prefix = [str(python), "-I", "-B", str(injection), "quota"] if kind == "quota" else [str(cli)]
                doctor = subprocess.run([*doctor_prefix, "doctor", "--config", str(config), "--json"], cwd=root, env=env,
                                        capture_output=True, text=True, timeout=15)
                payload = json.loads(doctor.stdout)
                assert "resources" in payload
                assert payload["checks"]["resources"]["status"] == ("fail" if kind == "quota" else "ok")
                assert doctor.returncode == (1 if kind == "quota" else 0)
                profiles.append({"case": kind, "cli_exit": run.returncode, "provider_posts": len(posts),
                                 "resource_passport": passport, "doctor_exit": doctor.returncode,
                                 "doctor_resource_status": payload["checks"]["resources"]["status"],
                                 "unittest_exit": 0 if kind == "healthy" else None,
                                 "workspace_after_sha256": hashlib.sha256((work / "calc.py").read_bytes()).hexdigest()})
            finally:
                provider.shutdown()
                thread.join(timeout=2)
    result = {"schema": 1, "card": "P021", "python": installed.stdout.strip(), "profiles": profiles,
              "fault_scope": "process-local tempfile EDQUOT or stale measurement; installed cli.main; no real quota exhaustion",
              "healthy_entry": "installed sqwidix executable; loopback synthetic S"}
    path = destination / "resources.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"output": str(path), "cases": [{"case": row["case"], "exit": row["cli_exit"],
                     "posts": row["provider_posts"], "blocker": row["resource_passport"]["launch_blocker"]} for row in profiles]}))


if __name__ == "__main__":
    if len(sys.argv) != 3 or not __debug__:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute())
