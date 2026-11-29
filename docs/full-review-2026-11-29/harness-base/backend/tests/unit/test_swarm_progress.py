"""Прогресс роёв: сбор из файлов автопилота, проценты, карантин, состояния агентов."""

from __future__ import annotations

import json
from pathlib import Path

from swarmdeck.services import swarm_progress


def _write_queue(path: Path, rows: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def test_percent_counts_only_done(tmp_path: Path, monkeypatch) -> None:
    base = tmp_path / "work"
    state = tmp_path / "state"
    queue = tmp_path / "queue.txt"
    _write_queue(queue, ["a|p1", "b|p2", "c|p3", "d|p4"])
    (base / "roy-a").mkdir(parents=True)
    (base / "roy-a" / "REPORT.md").write_text("report", encoding="utf-8")
    (base / "roy-b").mkdir(parents=True)  # в работе
    (base / "roy-b" / "agent.log").write_text("работает", encoding="utf-8")  # свежий лог = процесс жив
    (base / "roy-c").mkdir(parents=True)  # в карантине
    (state / "audit").mkdir(parents=True)
    (state / "audit" / "a.jsonl").write_text(json.dumps({"at": "2026-10-19T00:00:00Z", "agent": "a", "event": "report_ok"}) + "\n", encoding="utf-8")
    (state / "audit" / "c.jsonl").write_text(
        json.dumps({"at": "2026-10-19T00:00:00Z", "agent": "c", "event": "report_quarantined", "reason": "no-agent-line"}) + "\n",
        encoding="utf-8",
    )
    running = swarm_progress._running_dirs(str(base), ["a", "b", "c", "d"])
    result = swarm_progress.swarm("test", str(queue), str(base), str(state), running,
                                  swarm_progress._audit_rows(str(state)), {})
    assert result["total"] == 4
    assert result["done"] == 1
    assert result["running"] == 1
    assert result["quarantined"] == 1
    assert result["queued"] == 1
    assert result["percent"] == 25.0


def test_escalated_wins_over_quarantined(tmp_path: Path) -> None:
    base = tmp_path / "work"
    state = tmp_path / "state"
    queue = tmp_path / "queue.txt"
    _write_queue(queue, ["x|p"])
    (base / "roy-x").mkdir(parents=True)
    (state / "audit").mkdir(parents=True)
    rows = [
        {"at": "2026-10-19T00:00:00Z", "agent": "x", "event": "report_quarantined", "reason": "no-run-id-line"},
        {"at": "2026-10-19T00:01:00Z", "agent": "x", "event": "escalated", "quarantined": 3},
    ]
    (state / "audit" / "x.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    result = swarm_progress.swarm("test", str(queue), str(base), str(state), set(),
                                  swarm_progress._audit_rows(str(state)), {})
    assert result["escalated"] == 1
    assert result["agents"][0]["state"] == "escalated"
    assert result["agents"][0]["reason"]


def test_agent_dir_detects_prefix(tmp_path: Path) -> None:
    base = tmp_path / "work"
    (base / "codex-z").mkdir(parents=True)
    (base / "drake-z").mkdir(parents=True)
    (base / "roy-z").mkdir(parents=True)
    assert swarm_progress._agent_dir(str(base), "z").name == "roy-z"
    (base / "roy-z").rmdir()
    assert swarm_progress._agent_dir(str(base), "z").name == "codex-z"
    (base / "codex-z").rmdir()
    assert swarm_progress._agent_dir(str(base), "z").name == "drake-z"


def test_collect_shape(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(swarm_progress, "QUEUES", (
        ("one", str(tmp_path / "q1.txt"), str(tmp_path / "w"), str(tmp_path / "s1")),
    ))
    monkeypatch.setattr(swarm_progress, "REMOTE_SITE", {
        **swarm_progress.REMOTE_SITE, "file": str(tmp_path / "no-site.json"),
    })
    _write_queue(tmp_path / "q1.txt", ["a|p"])
    (tmp_path / "w" / "roy-a").mkdir(parents=True)
    (tmp_path / "s1").mkdir(parents=True)
    monkeypatch.setattr(swarm_progress, "_running_dirs", lambda base, agents: set())
    data = swarm_progress.collect()
    assert data["total"] == 1
    assert data["percent"] == 0.0
    assert data["swarms"][0]["swarm"] == "one"
    assert data["checked_at"]


def test_missing_queue_is_empty(tmp_path: Path) -> None:
    result = swarm_progress.swarm("none", str(tmp_path / "nope.txt"), str(tmp_path), str(tmp_path), set(), {}, {})
    assert result["total"] == 0
    assert result["percent"] == 0.0
