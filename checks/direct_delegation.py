"""P025: installed solo S and two-file M through existing CLI/sidecar entrypoints.

python3 -I -B checks/direct_delegation.py /absolute/engine/bin/sqwidix /new/output
Private HOME/temp, synthetic loopback model; no external providers or keys.
M uses two scoped coder children, the existing shared-write serialization and a
trusted process check of 279 plus a bad-line diagnostic. No speedup is claimed.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
TOTALS_BEFORE = "def total(text):\n    return 0\n"
TOTALS_AFTER = ("from calc import price\n\ndef total(text):\n    result = 0\n"
                "    for number, line in enumerate(text.splitlines(), 1):\n        try:\n"
                "            amount, discount = map(int, line.split(';'))\n"
                "            result += price(amount, discount)\n        except (ValueError, TypeError):\n"
                "            raise ValueError(f'line {number}') from None\n    return result\n")
INTEGRATION = '''import unittest
from pathlib import Path
from totals import total
from calc import price
assert total("199;10\\n100;0") == 279
try:
    total("199;10\\nbad")
except ValueError as exc:
    assert "line 2" in str(exc)
else:
    raise AssertionError("bad CSV was accepted")
assert price(251, 17) == 208
suite = unittest.defaultTestLoader.loadTestsFromName("test_calc")
assert unittest.TextTestRunner().run(suite).wasSuccessful()
Path("integration-receipt.txt").write_text("279; line 2 rejected; unit tests passed\\n")
'''


def act(name, **params):
    return {"action": name, "params": params}


def main(cli, destination):
    destination.mkdir(mode=0o700)
    Provider = runpy.run_path(str(ROOT / "checks/direct_models.py"))["Provider"]
    Connection = runpy.run_path(str(ROOT / "checks/direct_headroom.py"))["Connection"]
    fixture = json.loads((ROOT / "checks/fixtures/direct-s.json").read_text())
    profiles = []
    for case in ("S", "solo-spawn-refused", "M"):
        root = destination / case
        root.mkdir(mode=0o700)
        for leaf in ("home", "temp", "work"):
            (root / leaf).mkdir(mode=0o700)
        work = root / "work"
        (work / "calc.py").write_text(fixture["before"])
        (work / "test_calc.py").write_text(fixture["test"] + fixture["boundaries"])
        env = {"HOME": str(root / "home"), "PATH": os.defpath, "TMPDIR": str(root / "temp"),
               "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        if case == "M":
            (work / "totals.py").write_text(TOTALS_BEFORE)
            (work / "check_integration.py").write_text(INTEGRATION)
            script = [
                act("spawn", role="coder", goal="Fix only calc.py discount rounding", brief={
                    "objective": "Fix price rounding", "files": ["calc.py"], "done_when": ["199 at 10 percent is 179"]}, task_id="price-part"),
                act("spawn", role="coder", goal="Fix only totals.py CSV parsing", brief={
                    "objective": "Parse semicolon CSV and reject bad lines", "files": ["totals.py"], "done_when": ["Total 279; bad line number"]}, task_id="csv-part"),
                act("wait_children"),
                act("read", path="calc.py"), act("write", path="calc.py", content=fixture["after"]),
                act("finish", summary="Price part completed"),
                act("read", path="totals.py"), act("write", path="totals.py", content=TOTALS_AFTER),
                act("finish", summary="CSV part completed"),
                act("read", path="calc.py"), act("read", path="totals.py"),
                act("finish", summary="Both scoped parts collected; shared writers ran sequentially"),
            ]
        else:
            script = ([act("spawn", role="researcher", goal="Inspect calc.py")] if case == "solo-spawn-refused" else [])
            script += [act("read", path="calc.py"), act("write", path="calc.py", content=fixture["after"]),
                       act("read", path="test_calc.py"), act("finish", summary="Root price change completed")]
        with Provider("delegation-fixture", script) as provider:
            cfg = root / "sqwidix.toml"
            body = (f'[model]\nbase_url = "{provider.url}"\nmodel = "delegation-fixture"\ntimeout = 5\n'
                    f'[workspace]\nroot = {json.dumps(str(work))}\n'
                    f'[session]\ndir = {json.dumps(str(root / "sessions"))}\n'
                    '[jev]\nmode = "off"\n[cycle]\nprofile = "simple"\n')
            if case == "M":
                command = (str(cli.with_name("python")), "-B", "check_integration.py")
                digest = subprocess.run([str(cli.with_name("python")), "-I", "-B", "-c",
                    "import sys; from sqwidix.verification import compute_allowlist_sha256; print(compute_allowlist_sha256({'integration': tuple(sys.argv[1:])}))", *command],
                    check=True, capture_output=True, text=True, timeout=8).stdout.strip()
                body += '[verification.allowlist]\nintegration = ' + json.dumps(list(command)) + '\n'
            cfg.write_text(body)
            events = []
            if case == "S":
                result = subprocess.run([str(cli), "run", "--config", str(cfg), "--non-interactive", "--approval", "ultra", fixture["goal"]],
                                        cwd=root, env=env, capture_output=True, text=True, timeout=25)
                (root / "cli.out").write_text(result.stdout + result.stderr)
                assert result.returncode == 0
                journal = next((root / "sessions").glob("*/session.jsonl"))
                receipt = {"partial": False, "stop_reason": "finish"}
            else:
                with (root / "sidecar.stderr").open("x") as errors, subprocess.Popen(
                    [str(cli), "sidecar", "--json", "--config", str(cfg)], cwd=root, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True, encoding="utf-8", bufsize=1,
                ) as process:
                    connection = Connection(process)
                    try:
                        connection.event("ready")
                        connection.command("start", cycle=f"c-{case}", session=f"s-{case}", resume=False,
                            workspace=str(work), goal=("Work alone. Fix calc.py and verify its tests" if case != "M" else
                                "Agreed format: amount;discount lines. Fix price and CSV total in separate files; verify 279 and line 2 error"),
                            role="lead", permission="ask" if case != "M" else "full", network="denied", plan_before_edit=False,
                            deadline={"kind": "minutes", "minutes": 1}, limits={"steps": 25, "seconds": 45},
                            **({"verification_policy": {"allowlist_sha256": digest, "review": False, "max_verify_retries": 0}} if case == "M" else {}))
                        if case != "M":
                            permission = connection.event("permission.request")
                            assert str(permission["action"]).startswith("write"), "solo must refuse spawn before prompting"
                            connection.command("permission", permission_id=permission["permission_id"], decision="allow_once")
                        receipt = connection.event("finished")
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
                assert receipt["stop_reason"] == "finish" and receipt["partial"] is False
                journal = root / f"sessions/s-{case}/session.jsonl"
            rows = [json.loads(line) for line in journal.read_text().splitlines()]
            decisions = [row for row in rows if row.get("kind") == "delegation_decision"]
            child_starts = [row for row in rows if row.get("kind") == "agent_started" and row.get("agent") != "root"]
            assert provider.problems == [] and provider.replies == [] and len(provider.posts) == len(script)
            assert (work / "calc.py").read_text() == fixture["after"]
            checked = subprocess.run([str(cli.with_name("python")), "-B", "-m", "unittest", "test_calc"], cwd=work, env=env,
                                     capture_output=True, text=True, timeout=8)
            assert checked.returncode == 0 and "Ran 4 tests" in checked.stderr
            if case == "M":
                assert len(child_starts) == 2 and {row["agent"] for row in child_starts} == {"root.1", "root.2"}
                assert len(decisions) == 2 and all(row["reason"] == "shared_writer_serialized" for row in decisions)
                assert all(row["scope_basis"] == "declared_brief" and row["isolation_verified"] is False for row in decisions)
                assert (work / "totals.py").read_text() == TOTALS_AFTER
                assert (work / "integration-receipt.txt").read_text() == "279; line 2 rejected; unit tests passed\n"
                assert receipt["evidence"][0]["status"] == "pass"
                reports = [row for row in rows if row.get("kind") == "report" and row.get("agent") != "root"]
                assert len(reports) == 2 and all(not row["partial"] for row in reports)
            else:
                assert child_starts == []
                if case != "S":
                    assert len(decisions) == 1 and decisions[0]["reason"] == "owner_solo"
                    assert "owner_solo" in provider.posts[1]["last"]
                    assert len([row for row in events if row.get("event") == "permission.request"]) == 1
            profiles.append({"case": case, "provider_posts": len(provider.posts), "child_starts": len(child_starts),
                "partial": receipt["partial"], "stop_reason": receipt["stop_reason"],
                "decisions": [{key: row[key] for key in ("child_id", "reason", "state", "integration_cost", "scope_basis", "isolation_verified") if key in row}
                              for row in decisions],
                "integration": "279 and line 2 error" if case == "M" else "four unit tests",
                "calc_sha256": hashlib.sha256((work / "calc.py").read_bytes()).hexdigest()})
    output = {"schema": 1, "card": "P025", "profiles": profiles,
              "entry": "installed CLI run and ordinary sidecar JSONL, loopback provider",
              "scope": "S root only; owner solo rejects a requested child; M actual two scoped sequential writers and trusted integration; not performance or full parallel M"}
    (destination / "delegation.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({"output": str(destination / "delegation.json"), "cases": [
        {"case": row["case"], "posts": row["provider_posts"], "children": row["child_starts"]} for row in profiles]}))


if __name__ == "__main__":
    if len(sys.argv) != 3 or not __debug__:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]).absolute(), Path(sys.argv[2]).absolute())
