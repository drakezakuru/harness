"""ROY-MASTER: оркестрация цепочки волн кодового роя (замена bash chain-runner).

Роль roy-master (Тир 2, `архитектура/РОЛИ-2026-10-17.md`; сид — `agents/prompts/role__roy-master.md`)
принимает решения о содержании (план волны, зоны файлов, оценка ретроспективы); этот сервис —
чистая механика без LLM:

- состояние волны: `pending` → `running` → `collected` → `integrated` / `failed`
  (`failed` → `collected` — пересборка той же волны после исправлений);
- проверка «все REPORT готовы» по копиям агентов (`<agents_root>/<имя>/REPORT.md`);
- сборка ПО СПИСКУ ФАЙЛОВ из REPORT, а не по диффам (урок волн 2–3,
  `docs/планы/ПЛАН-РОЯ-2026-10-17.md` «Правило сборки»): из отчёта каждого агента вычитывается
  раздел со списком файлов, отчёт без обязательных разделов отклоняется (контракт —
  `integrator_queue.validate_report_contract`), переносятся только заявленные файлы;
- прогон тестов — через `qa_runner.run_suites` (сервис только запускает и фиксирует итог);
- жёсткий гейт: новая волна не ставится и не стартует, пока предыдущая не `integrated` — красный
  прогон (волна `failed`) цепочку стопорит; пересечение файлов в волне ловится до запуска
  (правило «файл за одним агентом», см. `roy_wave_gate`);
- фиксация итога: запись прогона в состояние волны + ретроспектива в память роя
  (`librarian`, доверие verified; содержание оценок — от роли, сервис пишет механические факты).

Хранение — один JSON-файл цепочки в `state_dir` (атомарная запись tmp+replace, как
`librarian.save_memory`); цепочку ведёт один roy-master, гонок нет. Запуск процессов агентов
остаётся у лаунчера `deploy/roy`: сервис управляет состоянием, а не процессами.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from swarmdeck.services import librarian, qa_runner
from swarmdeck.services.integrator_queue import normalize_files, validate_report_contract
from swarmdeck.services.roy_wave_gate import (
    ClaimDecision,
    assert_claims_unique,
    assert_previous_integrated,
    plan_file_claims,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

CHAIN_VERSION = 1
CHAIN_FILE = "roy-chain.json"

PENDING = "pending"
RUNNING = "running"
COLLECTED = "collected"
INTEGRATED = "integrated"
FAILED = "failed"
STATUSES = frozenset({PENDING, RUNNING, COLLECTED, INTEGRATED, FAILED})
# волна держит цепочку, пока не стала integrated; failed — красный прогон, стоп следующей волны
BLOCKING = frozenset({PENDING, RUNNING, COLLECTED, FAILED})

MAX_NAME_CHARS = 120
MAX_AGENT_CHARS = 64
MAX_AGENTS = 24
MAX_REASON_CHARS = 2000
REPORT_NAME = "REPORT.md"
# инфраструктурные файлы копии агента: в базу не переносятся, даже если агент их заявил
INFRA_FILES = frozenset({"PROMPT.txt", "REPORT.md", "agent.log", "opencode.json"})
INFRA_PREFIXES = (".home/", ".git/")

_AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$", re.MULTILINE)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d{1,2}[.)])\s+(\S+)")
_FILEISH_RE = re.compile(r"^[\w.@+-]+\.\w{1,12}$")


# --- Модель состояния ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentSlot:
    """Агент волны: имя = имя папки копии (`<agents_root>/<имя>`); applied — перенесённые в базу файлы.

    files — заявленные агентом пути на этапе планирования (до отчёта); используются
    предполётной проверкой «файл за одним агентом». Пустой кортеж — заявка ещё не передана.
    """

    name: str
    applied: tuple[str, ...] = ()
    skipped_infra: tuple[str, ...] = ()
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class TestRecord:
    """Зафиксированный итог прогона тестов по волне (вывод qa-runner, не обещания агентов — B40)."""

    verdict: str  # green | red
    run_id: str
    passed: int | None
    failed: int | None
    errors: int | None
    findings: int
    artifact_id: str | None
    at: str


@dataclass(frozen=True)
class Wave:
    """Волна роя: состав агентов, статус, зафиксированный итог прогона и ретроспективы."""

    wave_id: str
    name: str
    seq: int
    status: str
    agents: tuple[AgentSlot, ...]
    created_at: str
    updated_at: str
    test: TestRecord | None = None
    failure_reason: str | None = None
    retrospective_at: str | None = None
    base_sha: str | None = None  # SHA до мержа: точка отката волны
    head_sha: str | None = None  # SHA после мержа: защита от отката чужого сдвига
    merge_branch: str | None = None  # ветка, в которую сливалась волна
    rolled_back_at: str | None = None


@dataclass(frozen=True)
class Chain:
    """Цепочка волн (тело файла состояния). seq — порядок волн, не убывает по списку."""

    waves: tuple[Wave, ...] = ()
    version: int = CHAIN_VERSION


@dataclass(frozen=True)
class AgentOutcome:
    """Итог агента для ретроспективы (оценки — от роли roy-master; сервис пишет факты)."""

    name: str
    steps: int | None = None  # потрачено шагов, если известно (перерасход оценивает роль)
    rework_rounds: int = 0  # сколько раз работу возвращали на доработку
    note: str | None = None  # свободная пометка роли (что пошло не так)


# --- Файл состояния -----------------------------------------------------------------------------------


def chain_path(state_dir: Path) -> Path:
    return state_dir / CHAIN_FILE


def _wave_to_dict(wave: Wave) -> dict[str, Any]:
    return {
        "wave_id": wave.wave_id,
        "name": wave.name,
        "seq": wave.seq,
        "status": wave.status,
        "agents": [
            {
                "name": slot.name,
                "applied": list(slot.applied),
                "skipped_infra": list(slot.skipped_infra),
                "files": list(slot.files),
            }
            for slot in wave.agents
        ],
        "created_at": wave.created_at,
        "updated_at": wave.updated_at,
        "test": None if wave.test is None else {
            "verdict": wave.test.verdict,
            "run_id": wave.test.run_id,
            "passed": wave.test.passed,
            "failed": wave.test.failed,
            "errors": wave.test.errors,
            "findings": wave.test.findings,
            "artifact_id": wave.test.artifact_id,
            "at": wave.test.at,
        },
        "failure_reason": wave.failure_reason,
        "retrospective_at": wave.retrospective_at,
        "base_sha": wave.base_sha,
        "head_sha": wave.head_sha,
        "merge_branch": wave.merge_branch,
        "rolled_back_at": wave.rolled_back_at,
    }


def _wave_from_dict(data: Any) -> Wave:
    if not isinstance(data, dict):
        raise SwarmError(ErrorCode.validation_error, "файл цепочки повреждён: волна не объект")
    try:
        status = str(data["status"])
        agents = tuple(
            AgentSlot(
                name=str(slot["name"]),
                applied=tuple(str(p) for p in slot.get("applied") or ()),
                skipped_infra=tuple(str(p) for p in slot.get("skipped_infra") or ()),
                files=tuple(str(p) for p in slot.get("files") or ()),
            )
            for slot in data["agents"]
        )
        test = data.get("test")
        record = None
        if test is not None:
            record = TestRecord(
                verdict=str(test["verdict"]),
                run_id=str(test["run_id"]),
                passed=test.get("passed"),
                failed=test.get("failed"),
                errors=test.get("errors"),
                findings=int(test.get("findings") or 0),
                artifact_id=test.get("artifact_id"),
                at=str(test["at"]),
            )
        wave = Wave(
            wave_id=str(data["wave_id"]),
            name=str(data["name"]),
            seq=int(data["seq"]),
            status=status,
            agents=agents,
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
            test=record,
            failure_reason=data.get("failure_reason"),
            retrospective_at=data.get("retrospective_at"),
            base_sha=data.get("base_sha"),
            head_sha=data.get("head_sha"),
            merge_branch=data.get("merge_branch"),
            rolled_back_at=data.get("rolled_back_at"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error, "файл цепочки повреждён: не хватает полей волны") from exc
    if status not in STATUSES:
        raise SwarmError(ErrorCode.validation_error, "файл цепочки повреждён: неизвестный статус волны")
    return wave


def load_chain(state_dir: Path) -> Chain:
    """Цепочка из файла состояния; файла нет — пустая цепочка, мусор — ошибка, а не тихий сброс."""
    path = chain_path(state_dir)
    if not path.exists():
        return Chain()
    try:
        data = json.loads(path.read_text("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SwarmError(ErrorCode.validation_error, "файл цепочки повреждён: не JSON") from exc
    if not isinstance(data, dict) or data.get("version") != CHAIN_VERSION:
        raise SwarmError(ErrorCode.validation_error, "файл цепочки повреждён: чужая версия формата")
    return Chain(waves=tuple(_wave_from_dict(item) for item in data.get("waves") or ()))


def _save_chain(state_dir: Path, chain: Chain) -> None:
    """Атомарная запись: сначала временный файл, потом replace — читатель не увидит половину."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = chain_path(state_dir)
    tmp = path.with_name(path.name + ".tmp")
    payload = {"version": CHAIN_VERSION, "waves": [_wave_to_dict(wave) for wave in chain.waves]}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), "utf-8")
    tmp.replace(path)


def _now(clock: Callable[[], datetime] | None) -> datetime:
    return (clock or (lambda: datetime.now(UTC)))()


def get_wave(chain: Chain, wave_id: str) -> Wave:
    for wave in chain.waves:
        if wave.wave_id == wave_id:
            return wave
    raise SwarmError(ErrorCode.not_found, "такой волны в цепочке нет")


def latest_wave(chain: Chain) -> Wave | None:
    return chain.waves[-1] if chain.waves else None


def _replace(chain: Chain, updated: Wave) -> Chain:
    return Chain(waves=tuple(updated if wave.wave_id == updated.wave_id else wave for wave in chain.waves))


# --- Регистрация и запуск -------------------------------------------------------------------------------


def _clean_name(value: Any, *, what: str, limit: int) -> str:
    if not isinstance(value, str):
        raise SwarmError(ErrorCode.validation_error)
    text = value.strip()
    if not text or len(text) > limit:
        raise SwarmError(ErrorCode.validation_error, f"{what}: пустое или слишком длинное")
    return text


def _check_agent_name(name: str) -> str:
    """Имя агента — имя папки копии: строгий алфавит, без разделителей путей (траверсал недопустим)."""
    text = _clean_name(name, what="имя агента", limit=MAX_AGENT_CHARS)
    if _AGENT_NAME_RE.match(text) is None:
        raise SwarmError(ErrorCode.validation_error, "имя агента: только [a-z0-9-], начиная с буквы/цифры")
    return text


def _clean_claims(
    names: tuple[str, ...], files: Mapping[str, Sequence[str]] | None
) -> dict[str, tuple[str, ...]]:
    """Заявки агентов на этапе планирования: ключи — только агенты этой волны, пути нормализованы."""
    if files is None:
        return {}
    if not isinstance(files, Mapping):
        raise SwarmError(ErrorCode.validation_error, "заявки файлов: ожидается объект агент → пути")
    unknown = sorted(set(files) - set(names))
    if unknown:
        raise SwarmError(
            ErrorCode.validation_error, "заявки файлов: агентов нет в волне: " + ", ".join(unknown)
        )
    cleaned: dict[str, tuple[str, ...]] = {}
    for agent in names:
        value = files.get(agent)
        if value is None:
            continue
        if isinstance(value, str) or not isinstance(value, Sequence):
            raise SwarmError(ErrorCode.validation_error, f"заявки файлов агента {agent}: нужен список путей")
        paths = tuple(value)
        cleaned[agent] = normalize_files(list(paths)) if paths else ()
    return cleaned


def register_wave(
    state_dir: Path,
    *,
    name: str,
    agents: Sequence[str],
    files: Mapping[str, Sequence[str]] | None = None,
    now: Callable[[], datetime] | None = None,
) -> Wave:
    """Постановка волны в цепочку (`pending`). Запуск — отдельный шаг с гейтом (start_wave).

    Волна ставится только после `integrated` предыдущей (P12): failed/pending/running/
    collected предыдущей — отказ с понятной причиной. `files` — планируемые зоны агентов:
    их пересечение проверяется ещё до запуска (`start_wave`), правило «файл за одним агентом».
    """
    chain = load_chain(state_dir)
    title = _clean_name(name, what="имя волны", limit=MAX_NAME_CHARS)
    if not isinstance(agents, Sequence) or isinstance(agents, str) or not agents or len(agents) > MAX_AGENTS:
        raise SwarmError(ErrorCode.validation_error, "состав волны: от 1 до 24 агентов")
    names = tuple(_check_agent_name(agent) for agent in agents)
    if len(set(names)) != len(names):
        raise SwarmError(ErrorCode.validation_error, "состав волны: имена агентов повторяются")
    seq = (chain.waves[-1].seq + 1) if chain.waves else 1
    assert_previous_integrated(chain.waves, seq)
    claims = _clean_claims(names, files)
    moment = _now(now).isoformat()
    wave = Wave(
        wave_id=uuid.uuid4().hex,
        name=title,
        seq=seq,
        status=PENDING,
        agents=tuple(AgentSlot(name=agent, files=claims.get(agent, ())) for agent in names),
        created_at=moment,
        updated_at=moment,
    )
    _save_chain(state_dir, Chain(waves=(*chain.waves, wave)))
    return wave


def _gate_start(chain: Chain, wave: Wave) -> None:
    """Новая волна стартует только когда все ПРЕДЫДУЩИЕ `integrated`; failed — стоп цепочки."""
    assert_previous_integrated(chain.waves, wave.seq)


def _gate_claims(wave: Wave) -> None:
    """Предполётная проверка пересечения файлов: в одной волне файл за одним агентом."""
    assert_claims_unique([(slot.name, slot.files) for slot in wave.agents if slot.files])


def wave_claim_plan(wave: Wave) -> tuple[ClaimDecision, ...]:
    """План заявок волны: первая на файл — pending, вторая — deferred с причиной (для роли)."""
    return plan_file_claims([(slot.name, slot.files) for slot in wave.agents if slot.files])


def start_wave(
    state_dir: Path,
    wave_id: str,
    *,
    now: Callable[[], datetime] | None = None,
) -> Wave:
    """`pending` → `running`: гейт «предыдущая волна integrated» и проверка зон файлов до запуска."""
    chain = load_chain(state_dir)
    wave = get_wave(chain, wave_id)
    if wave.status != PENDING:
        raise SwarmError(ErrorCode.state_conflict, f"запуск возможен из pending, а волна {wave.status}")
    _gate_start(chain, wave)
    _gate_claims(wave)
    updated = dataclasses.replace(wave, status=RUNNING, updated_at=_now(now).isoformat())
    _save_chain(state_dir, _replace(chain, updated))
    return updated


def fail_wave(
    state_dir: Path,
    wave_id: str,
    *,
    reason: str,
    now: Callable[[], datetime] | None = None,
) -> Wave:
    """Механический стоп волны (агенты легли, сборка мусорная): pending/running/collected → failed."""
    chain = load_chain(state_dir)
    wave = get_wave(chain, wave_id)
    if wave.status not in (PENDING, RUNNING, COLLECTED):
        raise SwarmError(ErrorCode.state_conflict, f"остановить можно живую волну, а эта {wave.status}")
    text = _clean_name(reason, what="причина", limit=MAX_REASON_CHARS)
    updated = dataclasses.replace(
        wave, status=FAILED, failure_reason=text, updated_at=_now(now).isoformat()
    )
    _save_chain(state_dir, _replace(chain, updated))
    return updated


def record_merge_point(
    state_dir: Path,
    wave_id: str,
    *,
    base_sha: str,
    head_sha: str,
    target_branch: str,
    now: Callable[[], datetime] | None = None,
) -> Wave:
    """Сохранить SHA до/после мержа волны: `base_sha` — точка отката, `head_sha` — ожидаемый HEAD."""
    for value, what in ((base_sha, "base_sha"), (head_sha, "head_sha")):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{7,64}", value):
            raise SwarmError(ErrorCode.validation_error, f"{what}: нужен git SHA")
    branch = _clean_name(target_branch, what="ветка мержа", limit=200)
    chain = load_chain(state_dir)
    wave = get_wave(chain, wave_id)
    updated = dataclasses.replace(
        wave,
        base_sha=base_sha,
        head_sha=head_sha,
        merge_branch=branch,
        updated_at=_now(now).isoformat(),
    )
    _save_chain(state_dir, _replace(chain, updated))
    return updated


def mark_wave_rolled_back(
    state_dir: Path,
    wave_id: str,
    *,
    sha: str,
    reason: str,
    now: Callable[[], datetime] | None = None,
) -> Wave:
    """Зафиксировать откат волны к `sha`: статус `failed`, момент отката — один раз."""
    chain = load_chain(state_dir)
    wave = get_wave(chain, wave_id)
    if wave.rolled_back_at is not None:
        raise SwarmError(ErrorCode.state_conflict, "откат по этой волне уже выполнен")
    text = _clean_name(reason, what="причина отката", limit=MAX_REASON_CHARS)
    updated = dataclasses.replace(
        wave,
        status=FAILED,
        failure_reason=text,
        base_sha=sha,
        rolled_back_at=_now(now).isoformat(),
        updated_at=_now(now).isoformat(),
    )
    _save_chain(state_dir, _replace(chain, updated))
    return updated


# --- Отчёты агентов и сборка по списку файлов -----------------------------------------------------------


def reports_status(state_dir: Path, wave_id: str, *, agents_root: Path) -> dict[str, Any]:
    """Проверка «все REPORT готовы»: по каждому агенту — есть ли REPORT.md в его копии."""
    wave = get_wave(load_chain(state_dir), wave_id)
    ready = [slot.name for slot in wave.agents if (agents_root / slot.name / REPORT_NAME).is_file()]
    missing = [slot.name for slot in wave.agents if slot.name not in ready]
    return {
        "wave_id": wave.wave_id,
        "all_ready": not missing,
        "ready": ready,
        "missing": missing,
    }


def _files_section(report: str) -> str | None:
    """Тело первого раздела, чей заголовок про список файлов (контракт REPORT, roy-preamble п. 5)."""
    matches = list(_HEADING_RE.finditer(report))
    for index, match in enumerate(matches):
        if "файл" not in match.group(2).lower():
            continue
        end = len(report)
        for following in matches[index + 1:]:
            if len(following.group(1)) <= len(match.group(1)):
                end = following.start()
                break
        return report[match.end():end]
    return None


def _path_candidate(token: str) -> str | None:
    """Токен из отчёта → относительный путь репозитория; не путь (проза, траверсал) — None."""
    path = token.strip().strip("`").strip().replace("\\", "/")
    if not path or len(path) > 500 or any(ch.isspace() for ch in path):
        return None
    parts = PurePosixPath(path).parts
    if path.startswith("/") or ".." in parts:
        return None
    if "/" not in path and _FILEISH_RE.match(path) is None:
        return None  # одиночное слово без расширения — не путь, а слово из прозы
    return path


def extract_file_list(report: str) -> tuple[str, ...]:
    """Список файлов из раздела отчёта: backtick-пути и первый токен пунктов списка, без дублей."""
    section = _files_section(report)
    if section is None:
        raise SwarmError(ErrorCode.validation_error, "в отчёте нет раздела со списком файлов")
    candidates: list[str] = []
    for line in section.splitlines():
        bullet = _BULLET_RE.match(line)
        if bullet is not None:
            candidates.append(bullet.group(1))
        candidates.extend(_BACKTICK_RE.findall(line))
    paths = [path for token in candidates if (path := _path_candidate(token)) is not None]
    if not paths:
        raise SwarmError(ErrorCode.validation_error, "в разделе со списком файлов ни одного пути")
    return normalize_files(paths)


def _split_infra(paths: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Инфраструктурные файлы копии (PROMPT.txt, agent.log, .home/…) в базу не переносятся."""
    keep, skip = [], []
    for path in paths:
        if path in INFRA_FILES or any(path.startswith(prefix) for prefix in INFRA_PREFIXES):
            skip.append(path)
        else:
            keep.append(path)
    return tuple(keep), tuple(skip)


def _resolve_in_copy(copy_root: Path, rel: str, *, agent: str) -> Path:
    """Реальный путь заявленного файла ВНУТРИ копии агента.

    Побег за пределы копии — «..» в пути или симлинк наружу (например, на /etc/passwd) —
    отклоняется с причиной path_escape: сборка по списку не должна тащить в базу файлы,
    которых нет в копии агента (ревью К-2). Симлинк, ведущий внутрь той же копии, разрешён.
    """
    if ".." in PurePosixPath(rel).parts:
        raise SwarmError(
            ErrorCode.validation_error, f"агент {agent}: path_escape: «{rel}» содержит «..»"
        )
    base = copy_root.resolve()
    candidate = (base / rel).resolve()
    if candidate != base and base not in candidate.parents:
        raise SwarmError(
            ErrorCode.validation_error,
            f"агент {agent}: path_escape: «{rel}» выходит за пределы копии (симлинк наружу)",
        )
    return candidate


def collect_wave(
    state_dir: Path,
    wave_id: str,
    *,
    agents_root: Path,
    base_root: Path,
    now: Callable[[], datetime] | None = None,
) -> Wave:
    """Сборка волны ПО СПИСКУ ФАЙЛОВ из REPORT (не по диффам): running/failed → collected.

    Отчёт каждого агента обязан быть по контракту (все разделы), список файлов — непустым;
    заявленный файл должен существовать в копии агента и его реальный путь обязан оставаться
    внутри копии (иначе — отклонение с причиной path_escape, ревью К-2). Пересечение списков
    двух агентов — конфликт зон: сборка отклоняется, состояние волны не меняется
    (перераздача зон — решение роли).
    """
    chain = load_chain(state_dir)
    wave = get_wave(chain, wave_id)
    if wave.status not in (RUNNING, FAILED):
        raise SwarmError(ErrorCode.state_conflict, f"сборка возможна из running/failed, а волна {wave.status}")
    missing_reports = [
        slot.name for slot in wave.agents if not (agents_root / slot.name / REPORT_NAME).is_file()
    ]
    if missing_reports:
        raise SwarmError(
            ErrorCode.state_conflict, "отчёты не готовы: " + ", ".join(missing_reports)
        )

    wanted: dict[str, str] = {}  # путь → агент (детект пересечения зон внутри волны)
    claim_files = {slot.name: slot.files for slot in wave.agents}
    plan: list[tuple[str, tuple[str, ...], tuple[str, ...], tuple[Path, ...]]] = []
    for slot in wave.agents:
        report = (agents_root / slot.name / REPORT_NAME).read_text("utf-8")
        gaps = validate_report_contract(report)
        if gaps:
            raise SwarmError(
                ErrorCode.validation_error, f"отчёт агента {slot.name} не по контракту: " + "; ".join(gaps)
            )
        try:
            files, skipped = _split_infra(extract_file_list(report))
        except SwarmError as exc:
            raise SwarmError(exc.code, f"отчёт агента {slot.name}: {exc.message}") from exc
        for path in files:
            if path in wanted:
                raise SwarmError(
                    ErrorCode.state_conflict,
                    f"конфликт зон: «{path}» заявили и {wanted[path]}, и {slot.name}",
                )
            wanted[path] = slot.name
        resolved: list[Path] = []
        for path in files:
            source = _resolve_in_copy(agents_root / slot.name, path, agent=slot.name)
            if not source.is_file():
                raise SwarmError(
                    ErrorCode.not_found, f"агент {slot.name} заявил файл, которого нет в копии: {path}"
                )
            resolved.append(source)
        plan.append((slot.name, files, skipped, tuple(resolved)))

    for _agent, files, _skipped, sources in plan:
        for path, source in zip(files, sources, strict=True):
            target = base_root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    moment = _now(now).isoformat()
    updated = dataclasses.replace(
        wave,
        status=COLLECTED,
        agents=tuple(
            AgentSlot(
                name=agent,
                applied=files,
                skipped_infra=skipped,
                files=claim_files.get(agent, ()),
            )
            for agent, files, skipped, _src in plan
        ),
        failure_reason=None,
        updated_at=moment,
    )
    _save_chain(state_dir, _replace(chain, updated))
    return updated


# --- Прогон тестов и фиксация итога ---------------------------------------------------------------------


async def run_tests(
    state_dir: Path,
    wave_id: str,
    *,
    specs: Sequence[qa_runner.RunSpec],
    runner: qa_runner.CommandRunner,
    repo_root: Path,
    store: qa_runner.StatementStore | None = None,
    code_revision: str | None = None,
    now: Callable[[], datetime] | None = None,
) -> tuple[Wave, qa_runner.Statement]:
    """Прогон тестов по собранной волне: collected/failed → integrated (green) или failed (red).

    Вердикт — из разобранного вывода qa_runner, не из одного кода возврата; итог фиксируется
    в состоянии волны (TestRecord), сама ведомость уходит в `store` (её читает librarian).
    """
    chain = load_chain(state_dir)
    wave = get_wave(chain, wave_id)
    if wave.status not in (COLLECTED, FAILED):
        raise SwarmError(ErrorCode.state_conflict, f"прогон возможен из collected/failed, а волна {wave.status}")
    statement = await qa_runner.run_suites(
        specs, repo_root=repo_root, runner=runner, store=store, code_revision=code_revision
    )
    green = statement.verdict == "green"
    # qa_runner отдаёт id сохранённой ведомости только строкой в actions — достаём её дословно
    saved = next(
        (
            action.rsplit(" ", 1)[-1]
            for action in statement.actions
            if action.startswith("ведомость сохранена артефактом ")
        ),
        None,
    )
    record = TestRecord(
        verdict=statement.verdict,
        run_id=statement.run_id,
        passed=sum((run.passed or 0) for run in statement.runs),
        failed=sum((run.failed or 0) for run in statement.runs),
        errors=sum((run.errors or 0) for run in statement.runs),
        findings=len(statement.findings),
        artifact_id=saved,
        at=statement.finished_at,
    )
    reason = None if green else (
        f"прогон красный: failed={record.failed}, errors={record.errors}, находок {record.findings}; "
        f"ведомость {statement.run_id}"
    )[:MAX_REASON_CHARS]
    updated = dataclasses.replace(
        wave,
        status=INTEGRATED if green else FAILED,
        test=record,
        failure_reason=reason,
        updated_at=_now(now).isoformat(),
    )
    _save_chain(state_dir, _replace(chain, updated))
    return updated, statement


# --- Ретроспектива в память роя ---------------------------------------------------------------------------


def build_retrospective_records(
    wave: Wave, outcomes: Sequence[AgentOutcome] = ()
) -> tuple[librarian.FoldRecord, ...]:
    """Механические факты ретроспективы (verified): итог волны, rework и шаги по агентам.
    Оценки («перерасход», «лишнее в плане») роль передаёт отдельно через extra_records."""
    source = f"roy-master, волна {wave.name}"
    test = wave.test
    head = f"волна «{wave.name}» ({len(wave.agents)} агентов): итог {wave.status}"
    if test is not None:
        head += (
            f"; прогон {test.verdict} (passed={test.passed}, failed={test.failed}, "
            f"errors={test.errors}, находок {test.findings})"
        )
    if wave.failure_reason:
        head += f"; {wave.failure_reason}"
    records = [librarian.FoldRecord(section=librarian.SECTION_FOUND, text=head, source=source, trust="verified")]
    known = {slot.name for slot in wave.agents}
    for outcome in outcomes:
        if outcome.name not in known:
            raise SwarmError(ErrorCode.validation_error, f"ретроспектива: агента {outcome.name} нет в волне")
        facts = []
        if outcome.rework_rounds:
            facts.append(f"rework {outcome.rework_rounds} раз(а)")
        if outcome.steps is not None:
            facts.append(f"шагов {outcome.steps}")
        if not facts and outcome.note is None:
            continue
        text = f"волна «{wave.name}», агент {outcome.name}: " + ", ".join(facts)
        if outcome.note:
            text += f" — {outcome.note.strip()}"
        records.append(
            librarian.FoldRecord(section=librarian.SECTION_FOUND, text=text, source=source, trust="verified")
        )
    return tuple(records)


def record_retrospective(
    state_dir: Path,
    wave_id: str,
    *,
    memory_path: Path,
    outcomes: Sequence[AgentOutcome] = (),
    extra_records: Sequence[librarian.FoldRecord] = (),
    today: date | None = None,
    now: Callable[[], datetime] | None = None,
) -> librarian.FoldResult:
    """Фиксация ретроспективы в памяти роя (librarian): один раз на волну, после её завершения."""
    chain = load_chain(state_dir)
    wave = get_wave(chain, wave_id)
    if wave.status not in (INTEGRATED, FAILED):
        raise SwarmError(ErrorCode.state_conflict, "ретроспектива — после завершения волны (integrated/failed)")
    if wave.retrospective_at is not None:
        raise SwarmError(ErrorCode.state_conflict, "ретроспектива по этой волне уже записана")
    memory = librarian.load_or_init(memory_path)
    result = librarian.fold(
        memory,
        (*build_retrospective_records(wave, outcomes), *tuple(extra_records)),
        today=today or _now(now).date(),
    )
    librarian.save_memory(memory_path, memory)
    moment = _now(now).isoformat()
    updated = dataclasses.replace(wave, retrospective_at=moment, updated_at=moment)
    _save_chain(state_dir, _replace(chain, updated))
    return result


# --- Автосцепка (один обход — один шаг волны) -------------------------------------------------------------


async def sweep_chain(
    state_dir: Path,
    *,
    agents_root: Path,
    base_root: Path,
    specs: Sequence[qa_runner.RunSpec] = (),
    runner: qa_runner.CommandRunner | None = None,
    repo_root: Path | None = None,
    store: qa_runner.StatementStore | None = None,
    code_revision: str | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Шаг автосцепки волн (вызывается джобом по расписанию): не более одного действия за обход.

    running + все отчёты готовы → сборка; collected → прогон тестов; активной нет и есть
    failed → цепочка стоит (красный прогон); активной нет, есть pending и все прочие зелёные →
    старт следующей волны (процессы агентов запускает лаунчер `deploy/roy`).
    """
    chain = load_chain(state_dir)
    active = next((wave for wave in chain.waves if wave.status in (RUNNING, COLLECTED)), None)
    if active is None:
        stuck = next((wave for wave in chain.waves if wave.status == FAILED), None)
        if stuck is not None:
            return {
                "action": "blocked",
                "wave_id": stuck.wave_id,
                "actions": [f"цепочка стоит: красный прогон по волне «{stuck.name}» — сначала довести её до зелёного"],
            }
        pending = next((wave for wave in chain.waves if wave.status == PENDING), None)
        if pending is None:
            return {"action": "idle", "actions": ["активной волны нет"]}
        started = start_wave(state_dir, pending.wave_id, now=now)
        return {
            "action": "started_next",
            "wave_id": started.wave_id,
            "actions": [
                f"старт волны «{started.name}»: лаунчеру запустить агентов " + ", ".join(s.name for s in started.agents)
            ],
        }
    if active.status == RUNNING:
        status = reports_status(state_dir, active.wave_id, agents_root=agents_root)
        if not status["all_ready"]:
            return {
                "action": "waiting_reports",
                "wave_id": active.wave_id,
                "actions": ["ждём отчёты: " + ", ".join(status["missing"])],
                "waiting": status["missing"],
            }
        collected = collect_wave(state_dir, active.wave_id, agents_root=agents_root, base_root=base_root, now=now)
        return {
            "action": "collected",
            "wave_id": collected.wave_id,
            "actions": [
                f"волна «{collected.name}» собрана по спискам файлов: "
                + ", ".join(f"{slot.name} ({len(slot.applied)})" for slot in collected.agents)
            ],
        }
    if runner is None or repo_root is None:
        return {
            "action": "waiting_tests",
            "wave_id": active.wave_id,
            "actions": ["волна собрана, но прогон не настроен (нет runner/repo_root)"],
        }
    wave, statement = await run_tests(
        state_dir,
        active.wave_id,
        specs=specs,
        runner=runner,
        repo_root=repo_root,
        store=store,
        code_revision=code_revision,
        now=now,
    )
    return {
        "action": wave.status,
        "wave_id": wave.wave_id,
        "verdict": statement.verdict,
        "actions": [
            f"прогон по волне «{wave.name}»: {statement.verdict} "
            f"(passed={wave.test.passed}, failed={wave.test.failed}, errors={wave.test.errors})"
        ],
    }


# --- Итог для владельца -----------------------------------------------------------------------------------


def render_wave_summary(wave: Wave) -> str:
    """Итог волны в едином формате ведомости (период / что проверено / находки / действия / предложения)."""
    lines = [
        f"# Итог волны «{wave.name}» — {wave.status}",
        "",
        "## Период",
        f"- создана: {wave.created_at}",
        f"- обновлена: {wave.updated_at}",
        "",
        "## Что проверено",
        f"- агентов: {len(wave.agents)}; отчёты по контракту, списки файлов, пересечение зон",
    ]
    if wave.test is not None:
        lines.append(
            f"- прогон тестов {wave.test.run_id}: **{wave.test.verdict}** "
            f"(passed={wave.test.passed}, failed={wave.test.failed}, errors={wave.test.errors}, находок {wave.test.findings})"
        )
    lines.append("")
    lines.append("## Находки")
    for slot in wave.agents:
        note = f"- {slot.name}: перенесено файлов {len(slot.applied)}"
        if slot.skipped_infra:
            note += f", инфраструктурных пропущено {len(slot.skipped_infra)}"
        lines.append(note)
    if wave.failure_reason:
        lines.append(f"- причина остановки: {wave.failure_reason}")
    lines.append("")
    lines.append("## Действия")
    actions = {
        PENDING: "волна ждёт запуска",
        RUNNING: "волна в работе, ждём отчёты агентов",
        COLLECTED: "волна собрана, впереди прогон тестов",
        INTEGRATED: "волна интегрирована; ретроспектива → librarian, дальше — следующая волна",
        FAILED: "волна остановлена; исправления этой же волной, новый рой не стартует",
    }
    lines.append(f"- {actions[wave.status]}")
    lines.append(f"- ретроспектива: {'записана ' + wave.retrospective_at if wave.retrospective_at else 'не записана'}")
    lines.append("")
    lines.append("## Предложения владельцу")
    if wave.status == INTEGRATED:
        lines.append("- собранное готово к выкладке; deploy — только по слову владельца")
    elif wave.status == FAILED:
        lines.append("- довести волну до зелёного прогона или решить судьбу волны словом")
    else:
        lines.append("- нет")
    lines.append("")
    return "\n".join(lines)


__all__ = [
    "BLOCKING",
    "CHAIN_FILE",
    "CHAIN_VERSION",
    "COLLECTED",
    "FAILED",
    "INFRA_FILES",
    "INTEGRATED",
    "PENDING",
    "REPORT_NAME",
    "RUNNING",
    "STATUSES",
    "AgentOutcome",
    "AgentSlot",
    "Chain",
    "TestRecord",
    "Wave",
    "build_retrospective_records",
    "chain_path",
    "collect_wave",
    "extract_file_list",
    "fail_wave",
    "get_wave",
    "latest_wave",
    "load_chain",
    "record_retrospective",
    "register_wave",
    "render_wave_summary",
    "reports_status",
    "run_tests",
    "start_wave",
    "sweep_chain",
    "wave_claim_plan",
]
