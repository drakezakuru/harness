"""swarm_ops: тревоги парсерного конвейера — свод, журнал merge, каталоги `<парсер>/out`.

БД не нужна: `_add_alert` подменяется, проверяется решение «какая тревога и с
каким ключом». Пути — через env, файлы — в `tmp_path`.
"""

import json
import os
import time
from pathlib import Path

import pytest

from swarmdeck.services import service_check, swarm_ops


class _Session:
    """Заглушка сессии: запись тревог проверяется через подменённый `_add_alert`."""


@pytest.fixture
def alerts(monkeypatch):
    captured: list[tuple[str, str, str]] = []

    async def fake_add_alert(session, kind, key, body):
        captured.append((kind, key, body))
        return True

    monkeypatch.setattr(swarm_ops, "_add_alert", fake_add_alert)
    return captured


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Каталог данных парсеров: свод, журнал merge и корень out-каталогов."""
    root = tmp_path / "parsers"
    root.mkdir()
    monkeypatch.setenv("SWARMDECK_ALL_FINDS", str(root / "all-finds.jsonl"))
    monkeypatch.setenv("SWARMDECK_PARSERS_HEALTH", str(root / "health.jsonl"))
    monkeypatch.setenv("SWARMDECK_PARSERS_ROOTS", str(root))
    monkeypatch.delenv("SWARMDECK_PARSERS_STALE_SECONDS", raising=False)
    return root


def _age(path, seconds: float) -> None:
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


def _health(records: list[dict]) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


@pytest.mark.asyncio
async def test_missing_summary_alerts(workspace, alerts):
    new = await swarm_ops._check_parsers_health(_Session())

    assert new == 1
    kind, key, body = alerts[0]
    assert kind == "stale_parsers"
    assert key.startswith("summary:")
    assert "Свода находок нет" in body


@pytest.mark.asyncio
async def test_stale_summary_alerts(workspace, alerts):
    summary = workspace / "all-finds.jsonl"
    summary.write_text('{"id": "1"}\n', encoding="utf-8")
    _age(summary, 5 * 3600)

    new = await swarm_ops._check_parsers_health(_Session())

    assert new == 1
    assert "не обновлялся" in alerts[0][2]


@pytest.mark.asyncio
async def test_healthy_pipeline_is_quiet(workspace, alerts):
    (workspace / "all-finds.jsonl").write_text('{"id": "1"}\n', encoding="utf-8")
    out = workspace / "telegram" / "out"
    out.mkdir(parents=True)
    (out / "finds.jsonl").write_text('{"id": "1"}\n', encoding="utf-8")
    (workspace / "health.jsonl").write_text(
        _health([
            {"ts": f"2026-11-05T0{i}:00:00Z", "rows": 10 + i, "files": 3, "skipped_bad": 0}
            for i in range(6)
        ]),
        encoding="utf-8",
    )

    assert await swarm_ops._check_parsers_health(_Session()) == 0
    assert alerts == []


@pytest.mark.asyncio
async def test_health_rows_stagnant_alerts(workspace, alerts):
    (workspace / "all-finds.jsonl").write_text("{}\n", encoding="utf-8")
    (workspace / "health.jsonl").write_text(
        _health([
            {"ts": f"2026-11-05T0{i}:00:00Z", "rows": 42, "files": 3, "skipped_bad": 0}
            for i in range(6)
        ]),
        encoding="utf-8",
    )

    new = await swarm_ops._check_parsers_health(_Session())

    assert new == 1
    _, key, body = alerts[0]
    assert key.startswith("rows:")
    assert "не растёт" in body


@pytest.mark.asyncio
async def test_health_rows_growth_is_quiet(workspace, alerts):
    (workspace / "all-finds.jsonl").write_text("{}\n", encoding="utf-8")
    (workspace / "health.jsonl").write_text(
        _health([
            {"ts": f"2026-11-05T0{i}:00:00Z", "rows": rows, "files": 3, "skipped_bad": 0}
            for i, rows in enumerate((10, 10, 10, 10, 12, 13))
        ]),
        encoding="utf-8",
    )

    assert await swarm_ops._check_parsers_health(_Session()) == 0


@pytest.mark.asyncio
async def test_skipped_bad_jump_alerts(workspace, alerts):
    (workspace / "all-finds.jsonl").write_text("{}\n", encoding="utf-8")
    (workspace / "health.jsonl").write_text(
        _health([
            {"ts": "2026-11-05T01:00:00Z", "rows": 10, "files": 3, "skipped_bad": 1},
            {"ts": "2026-11-05T02:00:00Z", "rows": 11, "files": 3, "skipped_bad": 9},
        ]),
        encoding="utf-8",
    )

    new = await swarm_ops._check_parsers_health(_Session())

    assert new == 1
    assert "skipped_bad" in alerts[0][2]


@pytest.mark.asyncio
async def test_stale_parser_out_dir_alerts(workspace, alerts):
    (workspace / "all-finds.jsonl").write_text("{}\n", encoding="utf-8")
    out = workspace / "mail" / "out"
    out.mkdir(parents=True)
    finding = out / "mail-finds.jsonl"
    finding.write_text("{}\n", encoding="utf-8")
    _age(finding, 5 * 3600)

    new = await swarm_ops._check_parsers_health(_Session())

    assert new == 1
    assert "mail" in alerts[0][2]
    assert "молчит" in alerts[0][2]


@pytest.mark.asyncio
async def test_empty_parser_dir_alerts(workspace, alerts):
    (workspace / "all-finds.jsonl").write_text("{}\n", encoding="utf-8")
    (workspace / "freetier" / "out").mkdir(parents=True)

    new = await swarm_ops._check_parsers_health(_Session())

    assert new == 1
    assert "пуст" in alerts[0][2]


@pytest.mark.asyncio
async def test_broken_health_lines_do_not_break_collection(workspace, alerts):
    (workspace / "all-finds.jsonl").write_text("{}\n", encoding="utf-8")
    (workspace / "health.jsonl").write_text("не json\n{битый\n", encoding="utf-8")

    assert await swarm_ops._check_parsers_health(_Session()) == 0


@pytest.mark.asyncio
async def test_unreadable_roots_do_not_raise(workspace, alerts, tmp_path, monkeypatch):
    (workspace / "all-finds.jsonl").write_text("{}\n", encoding="utf-8")
    not_a_dir = tmp_path / "файл-вместо-каталога"
    not_a_dir.write_text("x", encoding="utf-8")
    monkeypatch.setenv("SWARMDECK_PARSERS_ROOTS", f"/нет/такого/каталога,{not_a_dir}")

    assert await swarm_ops._check_parsers_health(_Session()) == 0


@pytest.mark.asyncio
async def test_stale_threshold_env_override(workspace, alerts, monkeypatch):
    summary = workspace / "all-finds.jsonl"
    summary.write_text("{}\n", encoding="utf-8")
    _age(summary, 2 * 3600)
    monkeypatch.setenv("SWARMDECK_PARSERS_STALE_SECONDS", "3600")

    assert await swarm_ops._check_parsers_health(_Session()) == 1


@pytest.mark.asyncio
async def test_host_without_parsers_layout_is_quiet(tmp_path, monkeypatch, alerts):
    """Нет ни env, ни каталога данных — парсеров на хосте нет, тревоги не нужны (CI, dev)."""
    if Path(swarm_ops.DEFAULT_ALL_FINDS).parent.is_dir():
        pytest.skip("на машине есть боевой каталог /var/lib/swarmdeck/parsers")
    monkeypatch.delenv("SWARMDECK_ALL_FINDS", raising=False)
    monkeypatch.delenv("SWARMDECK_PARSERS_HEALTH", raising=False)
    monkeypatch.setenv("SWARMDECK_PARSERS_ROOTS", str(tmp_path / "нет-такого-корня"))

    assert await swarm_ops._check_parsers_health(_Session()) == 0
    assert alerts == []


@pytest.mark.asyncio
async def test_failed_units_only_project_ones(monkeypatch, alerts):
    monkeypatch.setattr(service_check, "failed_units", lambda: [
        ("researcher-collect.service", "loaded failed failed"),
        ("unattended-upgrades.service", "loaded failed failed"),
    ])

    assert await swarm_ops._check_failed_units(_Session()) == 1
    kind, key, body = alerts[0]
    assert kind == "failed_units"
    assert key.startswith("researcher-collect.service:")
    assert "failed" in body


@pytest.mark.asyncio
async def test_failed_units_error_is_quiet(monkeypatch, alerts):
    def boom():
        raise OSError("systemctl недоступен")

    monkeypatch.setattr(service_check, "failed_units", boom)

    assert await swarm_ops._check_failed_units(_Session()) == 0
    assert alerts == []