"""Integration regression: the H-CLI-FIRST `surfaces` seam and the H-PLAN-INGEST `plan` seam coexist.

The two packages both inserted a top-level subcommand at the same place in
`harness/src/harness/cli.py`. This test pins the manual, address-level union of
both sides at the real entrypoints (argparse, dispatch, CLI process), so a later
blind merge cannot silently drop one of them again.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

from sqwidix import cli
from sqwidix import plan_ingest as pi
from sqwidix.surfaces import surface_manifest

SRC = Path(__file__).resolve().parents[1] / "src"


def test_parser_exposes_both_merged_commands() -> None:
    parser = cli._build_parser()
    assert parser.parse_args(["surfaces", "--json"]).cmd == "surfaces"
    plan = parser.parse_args(["plan", "ingest", "--root", ".", "--json"])
    assert plan.cmd == "plan" and plan.plan_cmd == "ingest"
    assert plan.root == ["."] and plan.json is True
    # Both absent-by-default flags keep the open parser contract.
    assert plan.gate_all is False and plan.gate_none is False


def test_both_dispatch_handlers_are_registered() -> None:
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert '"plan": _cmd_plan' in source
    assert 'args.cmd == "surfaces"' in source and "return _cmd_surfaces(args, stdout)" in source


def test_surfaces_json_still_works_after_merge() -> None:
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["surfaces", "--json"], stdout=out, stderr=err, environ={})
    assert code == 0
    assert err.getvalue() == ""
    assert json.loads(out.getvalue()) == surface_manifest()


def test_plan_ingest_in_process_after_merge(tmp_path: Path) -> None:
    (tmp_path / "plan.md").write_text("# План\n\n- [ ] Задача после слияния\n", encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["plan", "ingest", "--root", str(tmp_path), "--json"], stdout=out, stderr=err)
    assert code == 0, err.getvalue()
    payload = json.loads(out.getvalue())
    assert payload["summary"]["items"] == 1
    assert payload == pi.validate_backlog(payload)


def test_both_commands_work_in_a_real_subprocess(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    env.pop("PYTHONHOME", None)
    surface = subprocess.run(
        [sys.executable, "-m", "sqwidix.cli", "surfaces", "--json"],
        cwd=SRC.parent, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert surface.returncode == 0, surface.stderr
    assert json.loads(surface.stdout)["product"] == "harness"

    (tmp_path / "plan.md").write_text("# План\n\n- [ ] Процессная задача\n", encoding="utf-8")
    plan = subprocess.run(
        [sys.executable, "-m", "sqwidix.cli", "plan", "ingest", "--root", str(tmp_path), "--json"],
        cwd=SRC.parent, env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert plan.returncode == 0, plan.stderr
    assert json.loads(plan.stdout)["summary"]["items"] == 1