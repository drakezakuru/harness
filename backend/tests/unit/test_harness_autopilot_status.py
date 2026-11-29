"""Снимок автопилота харнесса: публикатор (deploy/harness-autopilot-status) и чтение бэкендом."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import time
from pathlib import Path

from swarmdeck.services import harness_autopilot_status

ROOT = Path(__file__).resolve().parents[3]


def load_publisher():
    path = ROOT / "deploy" / "harness-autopilot-status"
    loader = importlib.machinery.SourceFileLoader("harness_autopilot_status_script", str(path))
    spec = importlib.util.spec_from_loader("harness_autopilot_status_script", loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harness_autopilot_status_script"] = module
    loader.exec_module(module)
    return module


def make_root(tmp_path: Path) -> Path:
    root = tmp_path / "autopilot"
    (root / "control").mkdir(parents=True)
    (root / "receipts").mkdir()
    stages = [{"id": f"0{i}-X", "gate": f"G{i}", "completes_gate": True} for i in (1, 2, 3)]
    (root / "control" / "config.json").write_text(json.dumps({"stages": stages}), encoding="utf-8")
    (root / "receipts" / "01-X.json").write_text("{}", encoding="utf-8")
    attempt = root / "attempts" / "01-00"
    (attempt / "run-a" / "output").mkdir(parents=True)
    (attempt / "run-a" / "output" / "REPORT.md").write_text("# plan\nkey sk-abcdefghijklmnop1234", encoding="utf-8")
    log = attempt / "run-a" / "process.log"
    log.write_text("\x1b[0mработаю\nAuthorization: Bearer abcdefghijklmnopqrstu\nконец\n", encoding="utf-8")
    state = {
        "status": "running", "stage": 1, "phase": "builder", "attempt": 0, "agents": 5,
        "max_total_agents": 0, "deadline": time.time() + 3600, "attempt_dir": str(attempt),
        "accepted_gates": ["G0", "G1"], "active": {"kind": "builder", "log": str(log), "started": time.time()},
    }
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
    events = [
        {"time": 1.0, "event": "accepted", "stage": "01-X"},
        {"time": 2.0, "event": "attempt_rejected", "stage": "02-X", "reason": "review changes required: token=abcdef1234567890"},
        {"time": 3.0, "event": "review_out_of_scope", "stage": "02-X", "notes": ["file.py:1 later stage"]},
        {"time": 4.0, "event": "launch_intent", "kind": "builder", "unit": "secret-unit.service"},
    ]
    (root / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\nnot json\n", encoding="utf-8")
    return root


def test_publisher_builds_stage_rows_and_hides_secrets(tmp_path: Path, monkeypatch) -> None:
    publisher = load_publisher()
    root = make_root(tmp_path)
    monkeypatch.setattr(publisher, "ROOT", root)
    monkeypatch.setattr(publisher, "SERVICE", "no-such-unit.service")
    data = publisher.build()
    assert [s["status"] for s in data["stages"]] == ["accepted", "running", "pending"]
    assert data["stage_index"] == 2 and data["stage_total"] == 3 and data["accepted_count"] == 1
    assert data["stages"][1]["rejections"] == 1
    assert data["rejections"][0]["stage"] == "02-X"
    assert data["out_of_scope"][0]["notes"] == ["file.py:1 later stage"]
    text = json.dumps(data, ensure_ascii=False)
    assert "sk-abcdefghijklmnop1234" not in text
    assert "abcdefghijklmnopqrstu" not in text
    assert "token=abcdef1234567890" not in text
    assert "[скрыто]" in text
    assert "secret-unit" not in text  # имена юнитов не публикуются
    assert data["current"]["log_tail"][0] == "работаю"
    assert data["current"]["phase"] == "builder"


def test_publisher_ignores_attempt_dir_outside_root(tmp_path: Path, monkeypatch) -> None:
    publisher = load_publisher()
    root = make_root(tmp_path)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    state["attempt_dir"] = str(tmp_path)
    (root / "state.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(publisher, "ROOT", root)
    monkeypatch.setattr(publisher, "SERVICE", "no-such-unit.service")
    assert publisher.build()["current"]["log_tail"] == []


def test_publish_is_atomic_and_world_readable(tmp_path: Path, monkeypatch) -> None:
    publisher = load_publisher()
    out = tmp_path / "data" / "harness-autopilot.json"
    monkeypatch.setattr(publisher, "OUT", out)
    publisher.publish({"a": 1})
    assert json.loads(out.read_text(encoding="utf-8")) == {"a": 1}
    assert out.stat().st_mode & 0o777 == 0o644
    assert [p.name for p in out.parent.iterdir()] == ["harness-autopilot.json"]


def test_collect_marks_fresh_stale_and_missing(tmp_path: Path) -> None:
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"generated_at": 1000.0, "deadline": 5000.0}), encoding="utf-8")
    fresh = harness_autopilot_status.collect(path, now=1100.0)
    assert fresh["available"] and not fresh["stale"] and fresh["seconds_to_deadline"] == 3900
    stale = harness_autopilot_status.collect(path, now=2000.0)
    assert stale["stale"] and stale["snapshot_age_s"] == 1000
    missing = harness_autopilot_status.collect(tmp_path / "none.json")
    assert missing["available"] is False and missing["error"]
    path.write_text("[1]", encoding="utf-8")
    assert harness_autopilot_status.collect(path)["available"] is False
    path.write_text("{broken", encoding="utf-8")
    assert harness_autopilot_status.collect(path)["available"] is False
