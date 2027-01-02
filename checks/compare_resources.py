"""P023 A23 short local comparison, not a stress/performance certification.

python3 -I -B checks/compare_resources.py BASE_CLI CANDIDATE_CLI /new/output
Runs installed engines in private HOME with loopback-only synthetic providers.
Linux wait4 reports each CLI process's peak RSS; elapsed includes mock HTTP and
filesystem time. Three samples per engine/profile are kept raw, never pooled.
"""

from __future__ import annotations

import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import statistics
import subprocess
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]


def action(name, **params):
    return {"action": name, "params": params}


def fixture(profile, work):
    source = json.loads((ROOT / "checks/fixtures/direct-s.json").read_text())
    (work / "calc.py").write_text(source["before"])
    (work / "test_calc.py").write_text(source["test"])
    expected = {"calc.py": source["after"], "test_calc.py": source["test"] + source["boundaries"]}
    replies = [action("read", path="calc.py"), action("read", path="test_calc.py"),
               action("write", path="calc.py", content=expected["calc.py"]),
               action("write", path="test_calc.py", content=expected["test_calc.py"])]
    if profile == "M":
        (work / "totals.py").write_text("def total(text):\n    return 0\n")
        expected["totals.py"] = ("from calc import price\n\ndef total(text):\n    result = 0\n"
                                 "    for number, line in enumerate(text.splitlines(), 1):\n        try:\n"
                                 "            amount, discount = map(int, line.split(';'))\n"
                                 "            result += price(amount, discount)\n        except (ValueError, TypeError):\n"
                                 "            raise ValueError(f'line {number}') from None\n    return result\n")
        replies += [action("read", path="totals.py"), action("write", path="totals.py", content=expected["totals.py"]),
                    action("spawn", role="researcher", goal="Independently inspect calc.py", task_id="check-price"),
                    action("wait_children"), action("read", path="calc.py"), action("finish", summary="Price implementation inspected"),
                    action("spawn", role="researcher", goal="Independently inspect totals.py", task_id="check-totals"),
                    action("wait_children"), action("read", path="totals.py"), action("finish", summary="CSV implementation inspected")]
    if profile == "long-feed":
        for index in range(20):
            name = f"note-{index:02}.txt"
            (work / name).write_text(f"synthetic note {index}\n")
            replies.append(action("read", path=name))
    replies.append(action("finish", summary="Fixture change completed"))
    return replies, expected


def reap(process, timeout=25):
    deadline = time.monotonic() + timeout
    while True:
        pid, status, usage = os.wait4(process.pid, os.WNOHANG)
        if pid:
            process.returncode = os.waitstatus_to_exitcode(status)
            return usage
        if time.monotonic() > deadline:
            process.terminate()
            process.wait(timeout=5)
            raise TimeoutError("private comparison CLI did not finish")
        time.sleep(0.01)


def main(base, candidate, destination):
    destination.mkdir(mode=0o700)
    mock = runpy.run_path(str(ROOT / "harness/tests/fixtures/mock_provider.py"))
    rows = []
    for repeat in range(3):
        for profile in ("S", "M", "idle", "long-feed"):
            for label, cli in (("base", base), ("candidate", candidate)):
                root = destination / f"{label}-{profile}-{repeat}"
                root.mkdir(mode=0o700)
                for leaf in ("home", "temp", "work"):
                    (root / leaf).mkdir(mode=0o700)
                work = root / "work"
                actions, expected = fixture(profile, work)
                env = {"HOME": str(root / "home"), "PATH": os.defpath, "TMPDIR": str(root / "temp"),
                       "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
                state = mock["MockState"](actions, root / "provider.jsonl")
                with ThreadingHTTPServer(("127.0.0.1", 0), mock["make_handler"](state)) as provider:
                    worker = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                    worker.start()
                    cfg = root / "sqwidix.toml"
                    cfg.write_text(f'[model]\nbase_url = "http://127.0.0.1:{provider.server_port}/v1"\nmodel = "mock"\ntimeout = 5\n'
                                   f'[workspace]\nroot = {json.dumps(str(work))}\n[session]\ndir = {json.dumps(str(root / "sessions"))}\n'
                                   '[jev]\nmode = "off"\n[limits]\nsteps = 80\nseconds = 30\n'
                                   'no_progress_steps = 40\nno_progress_read_only_steps = 40\n')
                    try:
                        command = [str(cli), "sidecar", "--json", "--config", str(cfg)] if profile == "idle" else [
                            str(cli), "run", "--config", str(cfg), "--non-interactive", "--approval", "ultra", "Apply the synthetic fixture changes"]
                        with (root / "cli.out").open("x") as output:
                            started = time.monotonic()
                            process = subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE if profile == "idle" else subprocess.DEVNULL,
                                                       stdout=output, stderr=subprocess.STDOUT, text=True)
                            try:
                                if profile == "idle":
                                    time.sleep(0.3)
                                    process.stdin.write(json.dumps({"v": 1, "id": "close", "cmd": "shutdown"}) + "\n")
                                    process.stdin.flush()
                                usage = reap(process)
                                elapsed = time.monotonic() - started
                                assert process.returncode == 0, str(root / "cli.out")
                            finally:
                                if process.returncode is None:
                                    process.terminate()
                                    process.wait(timeout=5)
                        calls = [json.loads(line) for line in (root / "provider.jsonl").read_text().splitlines()] if (root / "provider.jsonl").exists() else []
                        assert all(not {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(row["keys"]) for row in calls)
                        if profile == "idle":
                            assert calls == []
                            assert '"ready"' in (root / "cli.out").read_text()
                        else:
                            assert len(calls) == len(actions), str(root)
                            for name, text in expected.items():
                                assert (work / name).read_text() == text
                            validation = ("import unittest; from calc import price; r=unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromName('test_calc')); "
                                          "assert r.wasSuccessful(); assert price(251,17)==208")
                            if profile == "M":
                                validation += ("; from totals import total; assert total('199;10\\n100;0')==279; "
                                               "exec(\"try:\\n total('199;10\\\\nbad')\\nexcept ValueError as exc:\\n assert 'line 2' in str(exc)\\nelse:\\n raise AssertionError('bad CSV accepted')\")")
                            subprocess.run([str(cli.with_name("python")), "-B", "-c", validation], cwd=work, env=env,
                                           check=True, capture_output=True, timeout=8)
                        result = {"engine": label, "profile": profile, "repeat": repeat,
                                  "elapsed_s": elapsed, "peak_rss_kib": usage.ru_maxrss,
                                  "provider_posts": len(calls), "cli_exit": process.returncode,
                                  "result_sha256": {name: hashlib.sha256((work / name).read_bytes()).hexdigest() for name in sorted(expected)} if profile != "idle" else {}}
                        rows.append(result)
                    finally:
                        provider.shutdown()
                        worker.join(timeout=2)
    summaries = []
    for label in ("base", "candidate"):
        for profile in ("S", "M", "idle", "long-feed"):
            selected = [row for row in rows if row["engine"] == label and row["profile"] == profile]
            summaries.append({"engine": label, "profile": profile, "samples": len(selected),
                              "elapsed_s": {"min": min(row["elapsed_s"] for row in selected), "median": statistics.median(row["elapsed_s"] for row in selected), "max": max(row["elapsed_s"] for row in selected)},
                              "peak_rss_kib": {"min": min(row["peak_rss_kib"] for row in selected), "median": statistics.median(row["peak_rss_kib"] for row in selected), "max": max(row["peak_rss_kib"] for row in selected)}})
    for profile in ("S", "M", "idle", "long-feed"):
        assert len({json.dumps(row["result_sha256"], sort_keys=True) for row in rows if row["profile"] == profile}) == 1
    profile = {"schema": 1, "card": "P023", "check": "A23 short local samples", "samples": rows, "summary": summaries,
               "scope": "same Linux host, interleaved installed CLI, loopback model; 3 samples/profile/engine; not full gate or stress",
               "memory": "Linux wait4 ru_maxrss of each CLI process, KiB; includes child threads but excludes separate provider process",
               "idle": "sidecar readiness and shutdown after 0.3s wall wait; not a sustained idle benchmark",
               "M": "canonical CSV result 279 and line 2 error; sequential writer + two independent reader child checks; not full parallel M acceptance"}
    (destination / "comparison.json").write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({"output": str(destination / "comparison.json"), "summary": summaries}))


if __name__ == "__main__":
    if len(sys.argv) != 4 or not __debug__:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute(), Path(sys.argv[3]).absolute())
