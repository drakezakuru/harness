from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from swarmdeck.selfreview import main

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


def _sample(path: Path) -> Path:
    payload = {
        "since": (NOW - timedelta(days=7)).isoformat(),
        "until": NOW.isoformat(),
        "generated_at": NOW.isoformat(),
        "tasks_created": 4,
        "tasks_done": 2,
        "failed": [
            {
                "task_id": "00000000-0000-0000-0000-000000000001",
                "role": "coder",
                "state": "failed",
                "goal": "Собрать отчёт",
                "reason": "Timeout after 600s",
                "cost_usd": "0.40",
                "updated_at": (NOW - timedelta(hours=2)).isoformat(),
            }
        ],
        "cancelled": [
            {
                "task_id": "00000000-0000-0000-0000-000000000002",
                "role": "finder",
                "state": "cancelled",
                "goal": "Обойти источники",
                "reason": "Отменено владельцем.",
                "cost_usd": "0.10",
                "updated_at": (NOW - timedelta(hours=1)).isoformat(),
            }
        ],
        "runs": {"completed": 2, "failed": 1},
        "total_cost_usd": "1.00",
        "failed_cost_usd": "0.40",
        "cancelled_cost_usd": "0.10",
        "pending_liability_usd": "0.05",
        "unknown_cost_calls": 1,
        "cost_by_model": [{"key": "model-a", "cost_usd": "1.00", "calls": 5}],
        "cost_by_role": [{"key": "coder", "cost_usd": "0.70", "calls": 3}],
        "cost_by_service": [{"key": "gateway", "cost_usd": "1.00", "calls": 5}],
        "source": "unit",
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_cli_writes_report_into_existing_dir(tmp_path: Path) -> None:
    source = _sample(tmp_path / "sample.json")
    out_dir = tmp_path / "reports"
    out_dir.mkdir()

    assert main(["--input", str(source), "--out-dir", str(out_dir), "--no-artifact"]) == 0
    # Повторный запуск в тот же каталог не должен падать на существующем каталоге.
    assert main(["--input", str(source), "--out-dir", str(out_dir), "--no-artifact"]) == 0

    md = out_dir / "selfreview-2026-W43.md"
    js = out_dir / "selfreview-2026-W43.json"
    assert md.is_file()
    assert js.is_file()

    report = md.read_text(encoding="utf-8")
    assert "# Self-review роя за неделю 2026-W43" in report
    assert "## Причины" in report
    assert "## Предложения (3–5)" in report
    assert "Timeout after 600s" in report
    assert "Отменено владельцем." in report
    assert "Почему:" in report
    assert "Что сделать:" in report

    numbers = [
        line.split(".", 1)[0]
        for line in report.splitlines()
        if line[:1].isdigit() and ". **" in line
    ]
    assert 3 <= len(numbers) <= 5
    assert numbers == [str(index) for index in range(1, len(numbers) + 1)]

    assert md.stat().st_mode & 0o777 == 0o600
    assert js.stat().st_mode & 0o777 == 0o600