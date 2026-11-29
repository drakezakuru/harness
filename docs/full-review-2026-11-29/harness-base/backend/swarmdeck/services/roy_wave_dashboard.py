"""Данные экрана «Волна роя»: цепочка волн, шаги, агенты, стоимость, тесты, мерж.

Состояние цепочки читается из JSON-файла `roy-master` (без БД). БД нужна только
для стоимости (`roy_usage_ledger`) и связи агентов с задачами (`agent_registry`).
Отчёты и diff читаются из копий агентов через `roy_files`; найденные секреты
редактируются до выдачи в панель.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.secrets import redact_text
from swarmdeck.services import artifacts, roy_economy, roy_files, roy_master
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

CHAIN_DIR_ENV = "SWARMDECK_ROY_CHAIN_DIR"
AGENTS_ROOT_ENV = "SWARMDECK_ROY_AGENTS_ROOT"
DEFAULT_CHAIN_DIR = "/srv/work/roy-state"
DEFAULT_AGENTS_ROOT = "/srv/work"
MAX_REPORT_BYTES = 256 * 1024
MAX_DIFF_BYTES = roy_files.MAX_DIFF_BYTES
_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")

STATUS_LABEL = {
    roy_master.PENDING: "ждёт запуска",
    roy_master.RUNNING: "идёт",
    roy_master.COLLECTED: "собрана",
    roy_master.INTEGRATED: "готова",
    roy_master.FAILED: "остановлена",
}
STATUS_TONE = {
    roy_master.PENDING: "info",
    roy_master.RUNNING: "ok",
    roy_master.COLLECTED: "info",
    roy_master.INTEGRATED: "ok",
    roy_master.FAILED: "warn",
}
BOARD_STATE_LABEL = {
    "empty": "волн ещё нет",
    "running": "волна идёт",
    "blocked": "цепочка стоит",
    "done": "всё собрано",
}


def chain_dir(env: Mapping[str, str] | None = None) -> Path:
    value = (env or os.environ).get(CHAIN_DIR_ENV, "").strip() or DEFAULT_CHAIN_DIR
    return Path(value)


def agents_root(env: Mapping[str, str] | None = None) -> Path:
    value = (env or os.environ).get(AGENTS_ROOT_ENV, "").strip() or DEFAULT_AGENTS_ROOT
    return Path(value)


def _safe_agent(name: str) -> bool:
    return bool(_AGENT_NAME_RE.fullmatch(name)) and name not in {".", ".."}


def _agent_dir(root: Path, name: str) -> Path | None:
    if not _safe_agent(name):
        return None
    try:
        base = root.resolve()
    except OSError:
        return None
    candidates = [base / name]
    if name.startswith("a14-"):
        candidates.append(base / f"a14-run-{name}")
    for candidate in candidates:
        try:
            target = candidate.resolve()
        except OSError:
            continue
        if target != base and base in target.parents and target.is_dir():
            return target
    return None


def _report_ready(root: Path, name: str) -> bool:
    directory = _agent_dir(root, name)
    if directory is None:
        return False
    try:
        return (directory / roy_master.REPORT_NAME).is_file()
    except OSError:
        return False


def _read_limited(path: Path, limit: int) -> dict[str, Any]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            with os.fdopen(fd, "rb") as handle:
                raw = handle.read(limit + 1)
        except Exception:
            os.close(fd)
            raise
    except OSError:
        return {"available": False, "text": "", "truncated": False, "redacted": False, "reason": "файл недоступен"}
    truncated = len(raw) > limit
    value = raw[:limit].decode("utf-8", errors="replace")
    value, kinds = redact_text(value)
    return {
        "available": True,
        "text": value,
        "truncated": truncated,
        "redacted": bool(kinds),
        "reason": None,
    }


def _cost_value(value: Any) -> str | None:
    if value is None:
        return None
    try:
        return f"{float(value):.6f}".rstrip("0").rstrip(".") or "0"
    except (TypeError, ValueError):
        return None


def _agent_costs(report: Mapping[str, Any] | None) -> dict[str, str | None]:
    if not report:
        return {}
    result: dict[str, str | None] = {}
    for item in report.get("by_agent") or ():
        if not isinstance(item, Mapping):
            continue
        label = str(item.get("label") or "")
        if label:
            result[label] = _cost_value(item.get("known_cost_usd"))
    return result


def _cost_block(report: Mapping[str, Any] | None) -> dict[str, Any]:
    if not report:
        return {
            "available": False,
            "known_cost_usd": None,
            "cost_known": False,
            "unknown_calls": 0,
            "calls": 0,
            "tokens_total": 0,
            "by_agent": [],
        }
    totals = report.get("totals") or {}
    known = _cost_value(totals.get("known_cost_usd"))
    unknown = int(totals.get("unknown_calls") or 0)
    return {
        "available": True,
        "known_cost_usd": known,
        "cost_known": bool(totals.get("cost_known")) and unknown == 0,
        "unknown_calls": unknown,
        "calls": int(totals.get("calls") or 0),
        "tokens_total": int(totals.get("tokens_total") or 0),
        "by_agent": [
            {
                "agent": str(item.get("label") or ""),
                "known_cost_usd": _cost_value(item.get("known_cost_usd")),
                "calls": int(item.get("calls") or 0),
                "unknown_calls": int(item.get("unknown_calls") or 0),
            }
            for item in report.get("by_agent") or ()
            if isinstance(item, Mapping) and item.get("label")
        ],
    }


def _test_block(wave: roy_master.Wave) -> dict[str, Any] | None:
    test = wave.test
    if test is None:
        return None
    return {
        "verdict": test.verdict,
        "run_id": test.run_id,
        "passed": test.passed,
        "failed": test.failed,
        "errors": test.errors,
        "findings": test.findings,
        "artifact_id": test.artifact_id,
        "at": test.at,
    }


def _steps(
    wave: roy_master.Wave, *, ready: int, total: int
) -> list[dict[str, str]]:
    status = wave.status
    reports_done = total > 0 and ready == total
    has_test = wave.test is not None
    applied = sum(len(slot.applied) for slot in wave.agents)

    plan = {"key": "plan", "label": "План", "state": "done", "detail": "волна зарегистрирована"}
    agents = {"key": "agents", "label": "Агенты", "state": "pending", "detail": f"агентов {total}"}
    reports = {"key": "reports", "label": "Отчёты", "state": "pending", "detail": f"REPORT.md: {ready} из {total}"}
    collect = {"key": "collect", "label": "Сборка", "state": "pending", "detail": "файлы из REPORT"}
    tests = {"key": "tests", "label": "Тесты", "state": "pending", "detail": "не запускались"}
    merge = {"key": "merge", "label": "Мерж", "state": "pending", "detail": "ждёт зелёных тестов"}

    if status == roy_master.PENDING:
        agents["detail"] = f"ждут запуска: {total}"
    elif status == roy_master.RUNNING:
        agents["state"] = "done" if reports_done else "active"
        reports["state"] = "done" if reports_done else "active"
        collect["state"] = "active" if reports_done else "pending"
        collect["detail"] = "все отчёты готовы — можно собирать" if reports_done else "нужны все отчёты"
    elif status == roy_master.COLLECTED:
        agents["state"] = "done"
        reports["state"] = "done"
        collect["state"] = "done"
        collect["detail"] = f"перенесено файлов: {applied}"
        tests["state"] = "active"
        tests["detail"] = "прогон ещё не зафиксирован"
    elif status == roy_master.INTEGRATED:
        agents["state"] = "done"
        reports["state"] = "done"
        collect["state"] = "done"
        collect["detail"] = f"перенесено файлов: {applied}"
        tests["state"] = "done"
        if wave.test is not None:
            tests["detail"] = (
                f"{wave.test.verdict}: passed={wave.test.passed}, failed={wave.test.failed}, "
                f"errors={wave.test.errors}"
            )
        merge["state"] = "done"
        merge["detail"] = "волна собрана в рабочую ветку"
    elif status == roy_master.FAILED:
        if has_test:
            agents["state"] = "done"
            reports["state"] = "done"
            collect["state"] = "done"
            collect["detail"] = f"перенесено файлов: {applied}"
            tests["state"] = "failed"
            if wave.test is not None:
                tests["detail"] = (
                    f"{wave.test.verdict}: passed={wave.test.passed}, failed={wave.test.failed}, "
                    f"errors={wave.test.errors}"
                )
        elif reports_done:
            agents["state"] = "done"
            reports["state"] = "done"
            collect["state"] = "failed"
            collect["detail"] = wave.failure_reason or "сборка отклонена"
        else:
            agents["state"] = "failed"
            reports["state"] = "failed"
            reports["detail"] = f"REPORT.md: {ready} из {total} — не все готовы"
        merge["state"] = "pending"
        merge["detail"] = "мерж заблокирован"

    return [plan, agents, reports, collect, tests, merge]


def _dependencies(chain: roy_master.Chain, wave: roy_master.Wave) -> list[dict[str, Any]]:
    previous = next((item for item in chain.waves if item.seq == wave.seq - 1), None)
    if previous is None:
        return []
    return [
        {
            "wave_id": previous.wave_id,
            "name": previous.name,
            "seq": previous.seq,
            "status": previous.status,
            "status_label": STATUS_LABEL.get(previous.status, previous.status),
            "ready": previous.status == roy_master.INTEGRATED,
        }
    ]


def _next_action(
    wave: roy_master.Wave | None,
    *,
    ready: int,
    total: int,
    dependency: Mapping[str, Any] | None,
) -> dict[str, Any]:
    if wave is None:
        return {
            "kind": "empty",
            "title": "Волн ещё нет",
            "detail": "Зарегистрируйте первую волну в roy-master, и экран покажет шаги и агентов.",
            "wave_id": None,
        }
    if dependency is not None and not dependency.get("ready"):
        return {
            "kind": "blocked",
            "title": "Цепочка стоит: предыдущая волна не готова",
            "detail": f"Сначала завершите волну «{dependency['name']}» ({dependency['status_label']}).",
            "wave_id": wave.wave_id,
        }
    if wave.status == roy_master.PENDING:
        return {
            "kind": "start",
            "title": f"Запустить волну «{wave.name}»",
            "detail": "Волна зарегистрирована и ждёт старта.",
            "wave_id": wave.wave_id,
        }
    if wave.status == roy_master.RUNNING:
        if total > 0 and ready == total:
            return {
                "kind": "collect",
                "title": "Собрать волну",
                "detail": f"Все отчёты готовы ({ready} из {total}) — можно переносить файлы.",
                "wave_id": wave.wave_id,
            }
        return {
            "kind": "wait_reports",
            "title": "Дождаться отчётов",
            "detail": f"Готовы {ready} из {total}. Следующий шаг — сборка после последнего REPORT.md.",
            "wave_id": wave.wave_id,
        }
    if wave.status == roy_master.COLLECTED:
        return {
            "kind": "test",
            "title": "Прогнать тесты",
            "detail": "Файлы собраны; вердикт тестов откроет или заблокирует мерж.",
            "wave_id": wave.wave_id,
        }
    if wave.status == roy_master.INTEGRATED:
        return {
            "kind": "next_wave",
            "title": "Волна готова — можно ставить следующую",
            "detail": "Тесты зелёные, мерж выполнен. Следующая волна разблокирована.",
            "wave_id": wave.wave_id,
        }
    return {
        "kind": "fix",
        "title": "Разобрать ошибку и пересобрать",
        "detail": wave.failure_reason or "Волна остановлена: посмотрите отчёты агентов и тесты.",
        "wave_id": wave.wave_id,
    }


def _wave_card(
    chain: roy_master.Chain,
    wave: roy_master.Wave,
    *,
    root: Path,
    cost: Mapping[str, Any] | None,
    agents_meta: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, Any]:
    ready = sum(1 for slot in wave.agents if _report_ready(root, slot.name))
    total = len(wave.agents)
    costs = _agent_costs(cost)
    meta = agents_meta or {}
    agents = []
    for slot in wave.agents:
        info = meta.get(slot.name) or meta.get(f"a14-run-{slot.name}") or {}
        agents.append(
            {
                "name": slot.name,
                "task_id": None if info.get("task_id") is None else str(info["task_id"]),
                "agent_status": info.get("status"),
                "heartbeat_at": format_time(info["heartbeat_at"]) if info.get("heartbeat_at") else None,
                "report_ready": _report_ready(root, slot.name),
                "applied": list(slot.applied),
                "skipped_infra": list(slot.skipped_infra),
                "cost_usd": costs.get(slot.name),
            }
        )
    dependencies = _dependencies(chain, wave)
    dependency = dependencies[0] if dependencies else None
    return {
        "wave_id": wave.wave_id,
        "name": wave.name,
        "seq": wave.seq,
        "status": wave.status,
        "status_label": STATUS_LABEL.get(wave.status, wave.status),
        "status_tone": STATUS_TONE.get(wave.status, ""),
        "created_at": wave.created_at,
        "updated_at": wave.updated_at,
        "failure_reason": wave.failure_reason,
        "reports": {"ready": ready, "total": total, "all_ready": total > 0 and ready == total},
        "steps": _steps(wave, ready=ready, total=total),
        "dependencies": dependencies,
        "agents": agents,
        "cost": _cost_block(cost),
        "test": _test_block(wave),
        "merge": {
            "state": "done" if wave.status == roy_master.INTEGRATED else "pending",
            "detail": "мерж выполнен" if wave.status == roy_master.INTEGRATED else "ждёт зелёных тестов",
        },
        "next_action": _next_action(wave, ready=ready, total=total, dependency=dependency),
    }


def build_dashboard(
    chain: roy_master.Chain,
    *,
    root: Path,
    cost_by_wave: Mapping[str, Mapping[str, Any]] | None = None,
    agents_meta: Mapping[str, Mapping[str, Any]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    costs = cost_by_wave or {}
    cards = [
        _wave_card(chain, wave, root=root, cost=costs.get(wave.wave_id), agents_meta=agents_meta)
        for wave in sorted(chain.waves, key=lambda item: item.seq)
    ]
    latest = cards[-1] if cards else None
    if latest is None:
        board = "empty"
    elif latest["status"] == roy_master.FAILED:
        board = "blocked"
    elif latest["status"] == roy_master.INTEGRATED:
        board = "done"
    else:
        board = "running"
    action = latest["next_action"] if latest is not None else _next_action(None, ready=0, total=0, dependency=None)
    tests = [card["test"] for card in cards if card["test"] is not None]
    available_costs = [card["cost"] for card in cards if card["cost"]["available"]]
    total_cost_known = bool(available_costs) and all(cost["cost_known"] for cost in available_costs)
    known_costs = [
        float(card["cost"]["known_cost_usd"] or 0)
        for card in cards
        if card["cost"]["available"] and card["cost"]["known_cost_usd"] is not None
    ]
    return {
        "generated_at": format_time((now or datetime.now(UTC)).astimezone(UTC)),
        "state": board,
        "state_label": BOARD_STATE_LABEL[board],
        "current_wave_id": None if latest is None else latest["wave_id"],
        "next_action": action,
        "waves": cards,
        "totals": {
            "waves": len(cards),
            "agents": sum(len(card["agents"]) for card in cards),
            "reports_ready": sum(card["reports"]["ready"] for card in cards),
            "reports_total": sum(card["reports"]["total"] for card in cards),
            "cost_usd": f"{sum(known_costs):.6f}".rstrip("0").rstrip(".") if known_costs else None,
            "cost_known": total_cost_known,
            "test_passed": sum(int(test.get("passed") or 0) for test in tests),
            "test_failed": sum(int(test.get("failed") or 0) for test in tests),
        },
    }


async def _has_table(session: AsyncSession, name: str) -> bool:
    try:
        return bool(await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{name}"}))
    except Exception:  # noqa: BLE001
        return False


async def cost_reports(
    session: AsyncSession, wave_ids: Sequence[str], *, owner_id: uuid.UUID | None
) -> dict[str, dict[str, Any]]:
    if not wave_ids or not await _has_table(session, "roy_usage_ledger"):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for raw in wave_ids:
        try:
            wave_id = uuid.UUID(raw)
        except (ValueError, TypeError):
            continue
        try:
            result[raw] = await roy_economy.wave_report(session, wave_id)
        except Exception:  # noqa: BLE001
            continue
    return result


async def agents_meta(
    session: AsyncSession, names: Sequence[str]
) -> dict[str, dict[str, Any]]:
    if not names or not await _has_table(session, "agent_registry"):
        return {}
    try:
        rows = (
            await session.execute(
                text(
                    """
SELECT DISTINCT ON (name) name, task_id, status, heartbeat_at, log_path
FROM agent_registry
WHERE name = ANY(:names)
ORDER BY name, registered_at DESC
"""
                ),
                {"names": list(names)},
            )
        ).mappings().all()
    except Exception:  # noqa: BLE001
        return {}
    return {str(row["name"]): dict(row) for row in rows}


def load_state() -> tuple[roy_master.Chain, Path]:
    root = agents_root()
    return roy_master.load_chain(chain_dir()), root


async def dashboard(session: AsyncSession, *, owner_id: uuid.UUID | None = None) -> dict[str, Any]:
    chain, root = load_state()
    names = sorted({slot.name for wave in chain.waves for slot in wave.agents})
    costs = await cost_reports(session, [wave.wave_id for wave in chain.waves], owner_id=owner_id)
    meta = await agents_meta(session, names)
    return build_dashboard(chain, root=root, cost_by_wave=costs, agents_meta=meta)


def _result_tests(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = result.get("tests") or result.get("test_results") or []
    if isinstance(raw, Mapping):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    tests: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            tests.append(
                {
                    "name": str(item.get("name") or item.get("suite") or item.get("run_id") or "тесты"),
                    "status": str(item.get("status") or item.get("verdict") or ""),
                    "passed": item.get("passed"),
                    "failed": item.get("failed"),
                    "detail": str(item.get("detail") or item.get("reason") or ""),
                }
            )
        elif isinstance(item, str):
            tests.append({"name": item, "status": "", "passed": None, "failed": None, "detail": ""})
    for value in result.get("test_result_ids") or ():
        tests.append({"name": f"артефакт {value}", "status": "", "passed": None, "failed": None, "detail": ""})
    return tests


def _result_files(result: Mapping[str, Any]) -> list[dict[str, str]]:
    raw = result.get("files") or result.get("diff_stat") or []
    if isinstance(raw, Mapping):
        raw = [{"path": key, "status": ""} if isinstance(key, str) else key for key in raw]
    if not isinstance(raw, list):
        return []
    files = []
    for item in raw:
        if isinstance(item, Mapping) and item.get("path"):
            files.append({"path": str(item["path"]), "status": str(item.get("status") or "")})
        elif isinstance(item, str):
            files.append({"path": item, "status": ""})
    return files


async def _artifact_report(
    session: AsyncSession,
    storage: Any,
    *,
    owner_id: uuid.UUID,
    artifact_ids: Sequence[str],
) -> dict[str, Any] | None:
    if storage is None:
        return None
    for value in artifact_ids:
        try:
            meta = await artifacts.get_artifact_meta(session, owner_id=owner_id, artifact_id=value)
        except SwarmError:
            continue
        if meta.mime_type not in ("text/markdown", "text/plain") or meta.bytes > MAX_REPORT_BYTES:
            continue
        try:
            source = artifacts.open_artifact(storage, meta)
            try:
                raw = source.read(MAX_REPORT_BYTES)
            finally:
                source.close()
        except Exception:  # noqa: BLE001
            continue
        text = raw.decode("utf-8", errors="replace")
        text, kinds = redact_text(text)
        return {
            "available": True,
            "text": text,
            "truncated": meta.bytes > MAX_REPORT_BYTES,
            "redacted": bool(kinds),
            "source": "artifact",
            "artifact_id": str(meta.artifact_id),
            "reason": None,
        }
    return None


def _copy_diff(copy: roy_files.JobCopy) -> dict[str, Any]:
    try:
        data = roy_files.job_copy_diff(copy)
    except SwarmError as exc:
        return {
            "available": False,
            "branch": copy.branch,
            "files": [],
            "text": "",
            "truncated": False,
            "redacted": False,
            "reason": exc.message,
        }
    return {
        "available": True,
        "branch": data["branch"],
        "files": data["files"],
        "text": data["diff"],
        "truncated": data["truncated"],
        "redacted": data["redacted"],
        "reason": None,
    }


async def task_card(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    task_id: uuid.UUID,
    storage: Any = None,
) -> dict[str, Any]:
    from swarmdeck.core.models.core import Task

    task = await session.get(Task, task_id)
    if task is None or task.created_by != owner_id:
        raise SwarmError(ErrorCode.not_found)
    result = task.result or {}
    branch = str(result.get("branch") or roy_files.branch_name(str(task_id)))
    report: dict[str, Any] | None = None
    diff = {
        "available": False,
        "branch": branch,
        "files": [],
        "text": str(result.get("diff") or ""),
        "truncated": False,
        "redacted": False,
        "reason": "копия задачи не найдена",
    }
    if diff["text"]:
        value, kinds = redact_text(diff["text"][:MAX_DIFF_BYTES])
        diff.update(
            {
                "available": True,
                "text": value,
                "truncated": len(diff["text"]) > MAX_DIFF_BYTES,
                "redacted": bool(kinds),
                "reason": None,
            }
        )
    copy = None
    copy_root = os.environ.get(roy_files.COPY_ROOT_ENV, "").strip() or roy_files.DEFAULT_COPY_ROOT
    if (Path(copy_root) / ".roy-meta" / f"{task_id}.json").is_file():
        try:
            copy = roy_files.open_job_copy(job_id=str(task_id))
        except SwarmError:
            copy = None
    if copy is not None:
        diff = _copy_diff(copy)
        report_path = copy.copy_path / roy_master.REPORT_NAME
        if report_path.is_file():
            data = _read_limited(report_path, MAX_REPORT_BYTES)
            report = {**data, "source": "copy", "artifact_id": None}
    if report is None:
        artifact_ids = [str(value) for value in result.get("artifact_ids") or ()]
        artifact_ids += [str(value) for value in task.artifact_ids or ()]
        report = await _artifact_report(
            session, storage, owner_id=owner_id, artifact_ids=artifact_ids
        )
    if report is None and isinstance(result.get("report"), str):
        value, kinds = redact_text(result["report"][:MAX_REPORT_BYTES])
        report = {
            "available": True,
            "text": value,
            "truncated": len(result["report"]) > MAX_REPORT_BYTES,
            "redacted": bool(kinds),
            "source": "result",
            "artifact_id": None,
            "reason": None,
        }
    files = diff.get("files") or _result_files(result)
    return {
        "kind": "task",
        "id": str(task_id),
        "title": " ".join(task.goal.split())[:200],
        "state": task.state,
        "role": task.role,
        "branch": diff.get("branch") or branch,
        "files": files,
        "diff": diff,
        "tests": _result_tests(result),
        "report": report or {
            "available": False,
            "text": "",
            "truncated": False,
            "redacted": False,
            "source": None,
            "artifact_id": None,
            "reason": "REPORT.md не найден ни в копии, ни в артефактах",
        },
        "result": {
            "outcome": task.result_outcome,
            "reason": result.get("reason"),
            "limitations": list(result.get("limitations") or ()),
        },
    }


def _working_diff(directory: Path) -> dict[str, Any]:
    try:
        probe = roy_files.git_run(directory, ["rev-parse", "--show-toplevel"], check=False)
    except SwarmError as exc:
        return {"available": False, "branch": None, "files": [], "text": "", "truncated": False, "redacted": False, "reason": exc.message}
    if probe.returncode != 0 or Path(probe.stdout.strip()).resolve() != directory:
        return {"available": False, "branch": None, "files": [], "text": "", "truncated": False, "redacted": False, "reason": "папка агента не git-копия"}
    branch = roy_files.git_run(directory, ["rev-parse", "--abbrev-ref", "HEAD"], check=False).stdout.strip() or None
    status = roy_files.git_run(
        directory, ["diff", "--name-status", "--no-renames", "HEAD", "--"], check=False
    )
    files = []
    if status.returncode == 0:
        for line in status.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 2:
                files.append({"status": parts[0], "path": parts[1]})
    raw = roy_files.git_run(
        directory, ["diff", "--no-ext-diff", "--no-color", "HEAD", "--"], check=False
    )
    if raw.returncode != 0:
        return {"available": False, "branch": branch, "files": files, "text": "", "truncated": False, "redacted": False, "reason": "git diff недоступен"}
    text = raw.stdout
    truncated = len(text) > MAX_DIFF_BYTES
    value, kinds = redact_text(text[:MAX_DIFF_BYTES])
    return {
        "available": True,
        "branch": branch,
        "files": files,
        "text": value,
        "truncated": truncated,
        "redacted": bool(kinds),
        "reason": None,
    }


def agent_card(
    chain: roy_master.Chain,
    name: str,
    *,
    root: Path,
) -> dict[str, Any]:
    directory = _agent_dir(root, name)
    if directory is None or not directory.is_dir():
        raise SwarmError(ErrorCode.not_found)
    report_path = directory / roy_master.REPORT_NAME
    report = (
        {**_read_limited(report_path, MAX_REPORT_BYTES), "source": "copy", "artifact_id": None}
        if report_path.is_file()
        else {
            "available": False,
            "text": "",
            "truncated": False,
            "redacted": False,
            "source": None,
            "artifact_id": None,
            "reason": "REPORT.md ещё не создан",
        }
    )
    aliases = {name, f"a14-run-{name}"} if name.startswith("a14-") else {name}
    wave = next(
        (item for item in chain.waves if any(slot.name in aliases for slot in item.agents)), None
    )
    tests = []
    if wave is not None and wave.test is not None:
        test = wave.test
        tests.append(
            {
                "name": f"прогон волны «{wave.name}»",
                "status": test.verdict,
                "passed": test.passed,
                "failed": test.failed,
                "detail": test.run_id,
            }
        )
    return {
        "kind": "agent",
        "id": name,
        "title": name,
        "state": None if wave is None else wave.status,
        "role": None,
        "branch": None,
        "files": [],
        "diff": _working_diff(directory),
        "tests": tests,
        "report": report,
        "result": {"outcome": None, "reason": None, "limitations": []},
    }