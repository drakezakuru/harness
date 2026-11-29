"""Сквозной прогон сценария code-as-action с картой из 1000 файлов."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_real_scenario_script_passes_and_writes_evidence(tmp_path: Path):
    out = tmp_path / "scenario.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / part) for part in ("backend", "harness/src", "."))
    proc = subprocess.run(
        [sys.executable, str(ROOT / "backend/scripts/code_action_scenario.py"), "--out", str(out)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "SCENARIO PASS steps=5 checks=7" in proc.stdout
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["verdict"] == "PASS" and all(report["checks"].values())
    assert report["steps"][0]["files"] == 1001 and report["steps"][0]["context_bounded"] is True
    assert report["steps"][1]["steps"] == 1 and report["steps"][1]["verified_on_disk"] is True
