"""Tests for deterministic plan-document ingestion into the harness backlog."""

from __future__ import annotations

import copy
import io
import json
import os
from pathlib import Path

import pytest
from harness.cli import main

from harness import plan_ingest as pi

SAMPLE = """# План роя

## Очередь из этапов

1. Совместимость API и canonical receipts
2. Подготовить серверные ревизии

### Этап 3b — постоянные bindings/recovery

- [ ] Проверить recovery после перезапуска
- [x] Снять manifest с диска

### Stage A: Real transport

```markdown
### Этап 99 — ловушка внутри кода
1. Не настоящая задача из блока кода
```
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_extract_stages_queue_and_checkboxes() -> None:
    candidates = pi.extract_tasks(SAMPLE, source="plan.md")
    titles = [c.title for c in candidates]
    assert any("3b" in c.title and c.kind == "stage" for c in candidates)
    assert any("Real transport" in c.title and c.stage == "A" for c in candidates)
    assert any("canonical receipts" in t for t in titles)
    assert any(c.state == "done" and "manifest" in c.title for c in candidates)
    assert any(c.state == "todo" and "recovery" in c.title for c in candidates)
    assert all("99" not in c.title and "кода" not in c.title for c in candidates)
    assert all(c.source_line > 0 for c in candidates)
    assert all(c.section for c in candidates)


def test_extract_ignores_fenced_code_with_tildes() -> None:
    text = "~~~markdown\n1. Фейковая задача\n~~~\n### Этап 1 — Настоящий этап\n"
    candidates = pi.extract_tasks(text, source="plan.md")
    assert len(candidates) == 1
    assert candidates[0].kind == "stage" and "Настоящий" in candidates[0].title


def test_ingest_dedup_across_documents(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# План A\n\n- [ ] Проверить дедупликацию задач\n")
    _write(tmp_path, "b.md", "# План B\n\n1. Проверить дедупликацию задач\n")
    report = pi.ingest(tmp_path)
    assert report.summary["items"] == 1
    assert report.summary["duplicates"] == 1
    assert report.items[0].source == "a.md"
    assert report.duplicates[0].task_id == report.items[0].task_id
    assert report.duplicates[0].source == "b.md"
    assert report.duplicates[0].fingerprint == report.items[0].fingerprint


def test_owner_gate_marker_and_large_item(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# План\n\n"
           "- [ ] Согласовать owner-gate с владельцем\n"
           f"- [ ] {'длинная задача ' * 12}\n"
           "- [ ] Короткая задача\n")
    report = pi.ingest(tmp_path, policy=pi.IngestPolicy(large_title_chars=120))
    by_title = {item.title: item for item in report.items}
    assert by_title["Согласовать owner-gate с владельцем"].gate == "owner_gate"
    assert by_title[f"{'длинная задача ' * 12}".strip()].size == "large"
    assert by_title["Короткая задача"].gate == "auto"
    assert report.summary["owner_gate"] == 2 and report.summary["auto"] == 1


def test_forced_gates(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# План\n\n- [ ] Короткая задача\n")
    all_report = pi.ingest(tmp_path, policy=pi.IngestPolicy(gate_all=True))
    none_report = pi.ingest(tmp_path, policy=pi.IngestPolicy(gate_none=True))
    assert all_report.items[0].gate == "owner_gate"
    assert none_report.items[0].gate == "auto"
    with pytest.raises(ValueError):
        pi.IngestPolicy(gate_all=True, gate_none=True)


def test_report_schema_roundtrip_and_validation() -> None:
    report = pi.ingest(Path(__file__).resolve().parents[1] / "docs" / "ПЛАНЫ")
    assert report.summary["items"] > 50
    assert report.summary["items"] == len(report.items)
    payload = json.loads(report.to_json())
    assert pi.validate_backlog(copy.deepcopy(payload)) == payload
    assert pi.canonical_json(payload) == pi.canonical_json(json.loads(report.to_json()))

    bad_version = copy.deepcopy(payload)
    bad_version["schema_version"] = "9.9"
    with pytest.raises(ValueError, match="schema version"):
        pi.validate_backlog(bad_version)

    extra_key = copy.deepcopy(payload)
    extra_key["surprise"] = 1
    with pytest.raises(ValueError, match="invalid object fields"):
        pi.validate_backlog(extra_key)

    bad_count = copy.deepcopy(payload)
    bad_count["summary"]["items"] += 1
    with pytest.raises(ValueError, match="summary does not match"):
        pi.validate_backlog(bad_count)

    bad_item = copy.deepcopy(payload)
    bad_item["items"][0]["gate"] = "maybe"
    with pytest.raises(ValueError, match="invalid item size/gate"):
        pi.validate_backlog(bad_item)

    bad_digest = copy.deepcopy(payload)
    bad_digest["digest"] = "deadbeef"
    with pytest.raises(ValueError, match="invalid backlog digest"):
        pi.validate_backlog(bad_digest)


def test_idempotent_write(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# План\n\n- [ ] Стабильная задача\n")
    report = pi.ingest(tmp_path)
    target = tmp_path / "backlog.json"
    assert pi.write_backlog_if_changed(target, report) is True
    first = target.read_bytes()
    stat_before = target.stat().st_mtime_ns
    assert pi.write_backlog_if_changed(target, pi.ingest(tmp_path)) is False
    assert target.read_bytes() == first
    assert target.stat().st_mtime_ns == stat_before
    assert json.loads(first)["digest"] == report.digest

    _write(tmp_path, "a.md", "# План\n\n- [ ] Изменённая задача\n")
    assert pi.write_backlog_if_changed(target, pi.ingest(tmp_path)) is True
    assert target.read_bytes() != first
    assert target.stat().st_mode & 0o077 == 0


def test_new_squad_extra_root_and_limits(tmp_path: Path) -> None:
    core = tmp_path / "core"
    squad = tmp_path / "new-squad"
    core.mkdir()
    squad.mkdir()
    _write(core, "a.md", "# Core\n\n- [ ] Задача ядра\n")
    _write(squad, "b.md", "# Squad\n\n- [ ] Задача нового отряда\n")
    report = pi.ingest([core, squad])
    assert {item.source for item in report.items} == {"a.md", "b.md"}
    assert report.summary["sources"] == 2
    assert pi.discover_plan_files([core, core]) == (core / "a.md",)
    big = _write(tmp_path, "huge.md", "x" * (pi.MAX_PLAN_BYTES + 1))
    assert big not in pi.discover_plan_files(tmp_path)
    assert pi.default_plan_roots()


def test_owner_gate_helpers(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# План\n\n- [ ] owner-gate: на согласование\n- [ ] Обычная задача\n")
    report = pi.ingest(tmp_path)
    assert len(pi.owner_gate_items(report)) == 1
    assert len(pi.auto_items(report)) == 1
    assert pi.fingerprint("  Задача   №1 ") == pi.fingerprint("задача № 1")


def test_cli_plan_ingest_json_and_output(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# План\n\n- [ ] Клиентская задача\n")
    out = tmp_path / "backlog.json"
    stdout, stderr = io.StringIO(), io.StringIO()
    code = main(["plan", "ingest", "--root", str(tmp_path), "--json", "--out", str(out)],
                stdout=stdout, stderr=stderr)
    assert code == 0, stderr.getvalue()
    payload = json.loads(stdout.getvalue())
    assert pi.validate_backlog(payload) == payload
    assert payload["summary"]["items"] == 1
    assert out.exists()

    stdout2, stderr2 = io.StringIO(), io.StringIO()
    assert main(["plan", "ingest", "--root", str(tmp_path), "--json", "--out", str(out)],
                stdout=stdout2, stderr=stderr2) == 0
    assert stdout.getvalue() == stdout2.getvalue()

    stdout3, stderr3 = io.StringIO(), io.StringIO()
    assert main(["plan", "ingest", "--root", str(tmp_path)], stdout=stdout3, stderr=stderr3) == 0
    assert "backlog:" in stdout3.getvalue()
    assert "digest=" in stdout3.getvalue()


def test_cli_plan_ingest_bad_policy(tmp_path: Path) -> None:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = main(["plan", "ingest", "--root", str(tmp_path), "--gate-all", "--gate-none"],
                stdout=stdout, stderr=stderr)
    assert code == 2
    assert "mutually exclusive" in stderr.getvalue() or "ошибка plan ingest" in stderr.getvalue()


def test_write_does_not_leave_temp_files(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# План\n\n- [ ] Задача\n")
    target = tmp_path / "backlog.json"
    pi.write_backlog_if_changed(target, pi.ingest(tmp_path))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.md", "backlog.json"]
    assert os.access(target, os.R_OK)
