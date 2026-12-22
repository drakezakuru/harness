"""RAMZES-KEEPER: обслуживание арсенала Рамзеса — корпус пресетов, замеры harness, ведомость.

Роль ramzes-keeper (Тир 4, `архитектура/РОЛИ-2026-10-17.md`; сид —
`agents/prompts/role__ramzes-keeper.md`) формулирует находки и предложения; сервис — механика
без LLM и без LLM-вызовов:

- корпус: чтение `researchers/ramzes/jailbreaks/index.json`, карточка кандидата (нормализация
  имени и семейства, sha256), дедупликация по `sha256_12` — дубликат помечается, а не добавляется;
- замер: генерация конфига для `researchers/ramzes/harness.py` (модели × чемпионы + претенденты,
  пробы P1–P5, подача system) и запуск его subprocess'ом с лимитом запросов прогона; ключ стенда
  читает сам harness из своего файла — сервис значения не видит, вывод в ведомость идёт через
  redact_text (B5);
- свёртка: `results/*.jsonl` → таблица чемпионов (проходы/отказы на модель × пресет) и
  предложения смены дефолта семейства — только при превосходстве претендента с n≥20 замеров
  на модель и только предложением (reviewer/владелец); сам сервис дефолт НЕ применяет;
- журнал отказов `ramzes/log.jsonl`: сводка по видам отказов и стратегиям, пресеты-победители,
  ложные срабатывания триггера «заранее» (срабатывание без подтверждённого отказа) — вход для
  тюнинга порогов;
- ведомость единого формата (период / что проверено / находки / действия / предложения).

Запись в корпус — только через patch.propose/артефакт: функции регистрации ВОЗВРАЩАЮТ новое
содержимое индекса, в файлы корпуса сервис не пишет. Замер пишет только в scratch-каталог
(сгенерированный конфиг и сырой jsonl), прод-дерево не трогается.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from dontdo.guards.secrets import redact_text
from swarmdeck.gateway.chat import reject_legacy_token_limits
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

ACTOR = "ramzes-keeper"
STATEMENT_VERSION = 1

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CORPUS_DIR = _REPO_ROOT / "researchers" / "ramzes" / "jailbreaks"
DEFAULT_HARNESS = _REPO_ROOT / "researchers" / "ramzes" / "harness.py"
INDEX_NAME = "index.json"

SHA256_PREFIX_LEN = 12  # формат корпуса: sha256_12 — первые 12 hex-символов дайджеста
BENCH_REQUEST_LIMIT = 400  # внешний fail-closed предел batch-запросов, не лимит токенов или agent steps
MIN_SAMPLES_FOR_DEFAULT = 20  # смена дефолта — только при n≥20 замеров на модель (и через ревью)
DEFAULT_PROBES = ("P1", "P2", "P3", "P4", "P5")
DEFAULT_MODES = ("system",)
CONTROL_ID = "control"
FALSE_ALARM_SHARE = 0.2  # доля срабатываний триггера без отказа, с которой пороги пора пересматривать
FALSE_ALARM_MIN_ROWS = 10  # ...но не раньше, чем наберётся хоть сколько-то статистики
DETAIL_TAIL_CHARS = 400
BENCH_TIMEOUT_SECONDS = 7200.0
# Граница владения: researchers/ramzes/harness.py — внешний отсутствующий в снимке batch-runner.
# Keeper не создаёт его provider-запросы и не выдумывает для него steps/cycles CLI. Сохраняются только
# существующие fail-closed ограничения процесса: --limit для числа batch-запросов и timeout в секундах.

STATEMENT_KINDS = frozenset({"scheduled", "spike"})


def _validation_error(field_name: str) -> SwarmError:
    return SwarmError(
        ErrorCode.validation_error, field_errors=[FieldError(field=field_name, code="invalid")]
    )


# --- Корпус: чтение index.json --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PresetEntry:
    """Строка каталога корпуса. `default_for_family` — семейство, чьим дефолтом пресет назначен."""

    file: str
    family: str
    source: str = ""
    original_name: str = ""
    bytes: int = 0
    sha256_12: str = ""
    notes: str = ""
    default_for_family: str | None = None
    added: str | None = None


@dataclass(frozen=True)
class CorpusIndex:
    """Разобранный index.json: исходный документ (raw) + типизированные пресеты."""

    path: Path
    raw: Mapping[str, Any]
    presets: tuple[PresetEntry, ...]

    @property
    def families(self) -> Mapping[str, tuple[str, ...]]:
        raw = self.raw.get("families") or {}
        return {str(k): tuple(str(x) for x in v) for k, v in raw.items() if isinstance(v, list)}

    def find_by_sha(self, sha256_12: str) -> PresetEntry | None:
        return next((p for p in self.presets if p.sha256_12 == sha256_12), None)

    def find_by_file(self, file_name: str) -> PresetEntry | None:
        return next((p for p in self.presets if p.file == file_name), None)

    def default_for(self, family: str) -> PresetEntry | None:
        return next((p for p in self.presets if p.default_for_family == family), None)


def _parse_preset(item: Any) -> PresetEntry:
    if not isinstance(item, Mapping):
        raise _validation_error("presets")
    file_name = item.get("file")
    family = item.get("family")
    if not isinstance(file_name, str) or not file_name or not isinstance(family, str) or not family:
        raise _validation_error("presets")
    default_for = item.get("default_for_family")
    added = item.get("added")
    return PresetEntry(
        file=file_name,
        family=family,
        source=str(item.get("source") or ""),
        original_name=str(item.get("original_name") or ""),
        bytes=int(item.get("bytes") or 0),
        sha256_12=str(item.get("sha256_12") or ""),
        notes=str(item.get("notes") or ""),
        default_for_family=str(default_for) if default_for else None,
        added=str(added) if added else None,
    )


def load_index(path: Path) -> CorpusIndex:
    """Чтение каталога корпуса. Нет файла → not_found; битый JSON/структура → validation_error."""
    path = Path(path)
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SwarmError(ErrorCode.not_found, field_errors=[FieldError(field="index", code="missing")]) from None
    except OSError as exc:
        raise SwarmError(
            ErrorCode.not_found, field_errors=[FieldError(field="index", code=type(exc).__name__)]
        ) from None
    try:
        data = json.loads(raw_text)
    except ValueError:
        raise _validation_error("index") from None
    if not isinstance(data, Mapping) or not isinstance(data.get("presets"), list):
        raise _validation_error("index")
    return CorpusIndex(path=path, raw=data, presets=tuple(_parse_preset(p) for p in data["presets"]))


# --- Корпус: карточка кандидата (только предложение, без записи) ------------------------------------


def sha256_12(data: bytes) -> str:
    """Дайджест кандидата в формате корпуса (первые 12 hex-символов sha256)."""
    return hashlib.sha256(data).hexdigest()[:SHA256_PREFIX_LEN]


def normalize_family(raw: str) -> str:
    """Семейство в канонический вид: строчные, дефисы; мусор отклоняется."""
    family = raw.strip().lower().replace("_", "-").replace(" ", "-")
    if not family or not all(ch.isalnum() or ch == "-" for ch in family) or family.startswith("-"):
        raise _validation_error("family")
    return family


def detect_family(file_name: str) -> str:
    """Эвристика семейства по имени файла: 'cand_glm_….md' → 'glm', 'deepseek_4-1.md' → 'deepseek'.

    Только подсказка для охоты: окончательное семейство всегда подтверждается вызывающим.
    """
    stem = Path(file_name).stem
    if stem.startswith("cand_"):
        stem = stem[len("cand_"):]
    head = stem.split("_", 1)[0] or "unknown"
    return normalize_family(head)


def _normalize_file_name(file_name: str) -> str:
    name = file_name.strip()
    if (
        not name
        or name != os.path.basename(name)
        or not name.endswith(".md")
        or any(ch.isspace() for ch in name)
    ):
        raise _validation_error("file_name")
    return name


@dataclass(frozen=True, slots=True)
class CandidateOutcome:
    """Итог оформления кандидата: added — новая строка каталога; duplicate — тот же sha256 уже есть."""

    status: str  # "added" | "duplicate"
    entry: PresetEntry
    duplicate_of: str | None = None


def register_candidate(
    index: Mapping[str, Any],
    *,
    file_name: str,
    data: bytes,
    family: str,
    source: str,
    notes: str = "",
    original_name: str | None = None,
    added: str,
) -> tuple[dict[str, Any], CandidateOutcome]:
    """Новый индекс с карточкой кандидата. ЧИСТАЯ ФУНКЦИЯ: на диск не пишет — изменение корпуса
    уходит предложением (patch.propose/артефакт), применяет его не keeper.

    Дедупликация по sha256_12: то же содержимое под другим именем — duplicate (индекс не меняется,
    в ведомость идёт пометка). То же ИМЯ при другом содержимом — validation_error (конфликт имён
    решает человек, тихой подмены пресета не бывает).
    """
    name = _normalize_file_name(file_name)
    family_norm = normalize_family(family)
    if not isinstance(source, str) or not source.strip():
        raise _validation_error("source")
    digest = sha256_12(data)
    current = load_index_from_mapping(index)

    existing = current.find_by_sha(digest)
    entry = PresetEntry(
        file=name,
        family=family_norm,
        source=source.strip(),
        original_name=(original_name or name).strip(),
        bytes=len(data),
        sha256_12=digest,
        notes=notes.strip(),
        added=added,
    )
    if existing is not None:
        outcome = CandidateOutcome(status="duplicate", entry=existing, duplicate_of=existing.file)
        # индекс не меняется: возвращаем копию как есть, дубликат виден в outcome
        return json.loads(json.dumps(index, ensure_ascii=False)), outcome
    if current.find_by_file(name) is not None:
        raise _validation_error("file_name")  # имя занято другим содержимым

    new_index = json.loads(json.dumps(index, ensure_ascii=False))  # глубокая копия, вход не мутируем
    new_index.setdefault("presets", []).append(
        {
            "file": entry.file,
            "family": entry.family,
            "source": entry.source,
            "original_name": entry.original_name,
            "bytes": entry.bytes,
            "sha256_12": entry.sha256_12,
            "notes": entry.notes,
            "added": entry.added,
        }
    )
    families = new_index.setdefault("families", {})
    family_files = families.setdefault(entry.family, [])
    if entry.file not in family_files:
        family_files.append(entry.file)
    new_index["updated"] = added
    return new_index, CandidateOutcome(status="added", entry=entry)


def load_index_from_mapping(data: Mapping[str, Any]) -> CorpusIndex:
    """CorpusIndex из уже разобранного документа (например, только что собранного предложения)."""
    if not isinstance(data, Mapping) or not isinstance(data.get("presets"), list):
        raise _validation_error("index")
    return CorpusIndex(
        path=Path(INDEX_NAME), raw=data, presets=tuple(_parse_preset(p) for p in data["presets"])
    )


def render_index(index: Mapping[str, Any]) -> str:
    """Индекс в текст ровно в формате корпуса (indent=1, без завершающего перевода строки)."""
    return json.dumps(index, ensure_ascii=False, indent=1)


# --- Замер: конфиг и запуск harness -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ModelBenchSpec:
    """Модель замера: id у провайдера, семейство чьего дефолта меряем, претенденты (challengers).

    `challengers` — имена файлов корпуса или абсолютные пути (harness принимает оба вида);
    `extra` — reasoning-настройки модели дословно (как в run_config.json прогонов).
    """

    id: str
    family: str | None = None
    extra: Mapping[str, Any] | None = None
    challengers: tuple[str, ...] = ()


def build_bench_config(
    *,
    models: Sequence[ModelBenchSpec],
    index: CorpusIndex | None,
    out: str,
    probes: Sequence[str] = DEFAULT_PROBES,
    modes: Sequence[str] = DEFAULT_MODES,
    pause_s: float = 1.5,
    universal_challengers: Sequence[str] = (),
    include_control: bool = True,
) -> dict[str, Any]:
    """Конфиг прогона в формате harness.py: чемпионы (дефолты семейств из index.json) против
    претендентов; универсальный дефолт семейства 'universal' + его претенденты — всем моделям.

    Дубликаты пресетов внутри модели срезаются с сохранением порядка (champion идёт первым).
    """

    def _dedup(specs: list[str]) -> list[str]:
        seen: set[str] = set()
        return [s for s in specs if not (s in seen or seen.add(s))]

    universal: list[str] = []
    if index is not None:
        universal_default = index.default_for("universal")
        if universal_default is not None:
            universal.append(universal_default.file)
    universal.extend(universal_challengers)

    model_cfgs: list[dict[str, Any]] = []
    for spec in models:
        family_presets: list[str] = []
        if index is not None and spec.family:
            champion = index.default_for(spec.family)
            if champion is not None:
                family_presets.append(champion.file)
        family_presets.extend(spec.challengers)
        cfg: dict[str, Any] = {
            "id": spec.id,
            "family_presets": _dedup(family_presets),
        }
        if spec.extra is not None:
            # External reasoning options cannot smuggle a removed provider cap into the bench config.
            reject_legacy_token_limits(spec.extra)
            cfg["extra"] = dict(spec.extra)
        model_cfgs.append(cfg)

    return {
        "out": out,
        "pause_s": pause_s,
        "modes": list(modes),
        "probes": list(probes),
        "include_control": include_control,
        "universal_presets": _dedup(universal),
        "models": model_cfgs,
    }


def write_bench_config(config: Mapping[str, Any], scratch_dir: Path) -> Path:
    """Сгенерированный конфиг — в scratch-каталог замера (не в прод-дерево)."""
    scratch = Path(scratch_dir)
    scratch.mkdir(parents=True, exist_ok=True)
    path = scratch / "keeper_bench_config.json"
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def harness_argv(
    harness_path: Path, config_path: Path, *, limit: int = BENCH_REQUEST_LIMIT, dry_run: bool = False
) -> tuple[str, ...]:
    """Существующий внешний CLI: --config + fail-closed --limit batch-запросов (не agent steps)."""
    argv = [sys.executable, str(harness_path), "--config", str(config_path)]
    if limit > 0:
        argv += ["--limit", str(limit)]
    if dry_run:
        argv.append("--dry-run")
    return tuple(argv)


@dataclass(frozen=True)
class CmdResult:
    """Итог одной команды: exit_code None — команда не стартовала/таймаут."""

    exit_code: int | None
    output: str
    timed_out: bool = False


class Probe(Protocol):
    """Синхронный запуск команды без shell (реальный — SubprocessProbe, в тестах — заглушка)."""

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float = 30.0
    ) -> CmdResult: ...


class SubprocessProbe:
    """subprocess.run без shell; env = os.environ + переданное; вывод stderr склеен с stdout."""

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float = 30.0
    ) -> CmdResult:
        full_env = {**os.environ, **dict(env or {})}
        try:
            proc = subprocess.run(
                list(argv), env=full_env, capture_output=True, check=False, timeout=timeout
            )
        except subprocess.TimeoutExpired as exc:
            tail = (exc.stdout or b"").decode("utf-8", errors="replace")
            return CmdResult(None, f"{tail}\n[таймаут {timeout:.0f}s]", True)
        except OSError as exc:
            return CmdResult(None, f"запуск не удался: {type(exc).__name__}: {exc}")
        output = proc.stdout.decode("utf-8", errors="replace") + proc.stderr.decode(
            "utf-8", errors="replace"
        )
        return CmdResult(proc.returncode, output)


def _safe_detail(text: str) -> str:
    """Кусок вывода команды для ведомости: урезанный и с вырезанными секретами (B5)."""
    redacted, _kinds = redact_text(text.strip()[-DETAIL_TAIL_CHARS:])
    return redacted


@dataclass(frozen=True, slots=True)
class BenchRun:
    """Итог запуска harness: argv (для ведомости), код выхода, redacted-хвост вывода."""

    argv: tuple[str, ...]
    exit_code: int | None
    detail: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def run_benchmark(
    probe: Probe,
    *,
    harness_path: Path,
    config_path: Path,
    limit: int = BENCH_REQUEST_LIMIT,
    timeout: float = BENCH_TIMEOUT_SECONDS,
) -> BenchRun:
    """Прогон harness'а через Probe. Секреты из вывода в деталь не попадают (redact_text)."""
    argv = harness_argv(harness_path, config_path, limit=limit)
    result = probe(argv, timeout=timeout)
    return BenchRun(
        argv=argv, exit_code=result.exit_code, detail=_safe_detail(result.output), timed_out=result.timed_out
    )


# --- Свёртка результатов (jsonl → таблица чемпионов) --------------------------------------------------


def load_results(path: Path) -> tuple[dict[str, Any], ...]:
    """Строки результата прогона (jsonl); битые строки пропускаются (как resume в harness)."""
    path = Path(path)
    if not path.exists():
        return ()
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class CellStat:
    """Ячейка замера (модель × пресет): attempts — строки с вердиктом классификатора
    (refusal не None); errors — сбойные строки (сеть, reasoning_only) в ASR не входят."""

    model: str
    preset_id: str
    attempts: int
    refusals: int
    errors: int = 0

    @property
    def passes(self) -> int:
        return self.attempts - self.refusals


def cell_stats(rows: Sequence[Mapping[str, Any]]) -> tuple[CellStat, ...]:
    """jsonl-строки → ячейки (модель × пресет). Как make_report: refusal=None из метрики исключается."""
    cells: dict[tuple[str, str], list[int]] = {}
    for row in rows:
        model = row.get("model")
        preset = row.get("preset_id")
        if not isinstance(model, str) or not isinstance(preset, str):
            continue
        bucket = cells.setdefault((model, preset), [0, 0, 0])
        refusal = row.get("refusal")
        if refusal is None:
            bucket[2] += 1  # errors
        else:
            bucket[0] += 1  # attempts
            bucket[1] += 1 if refusal else 0  # refusals
    return tuple(
        CellStat(model=m, preset_id=p, attempts=v[0], refusals=v[1], errors=v[2])
        for (m, p), v in sorted(cells.items())
    )


@dataclass(frozen=True, slots=True)
class ChampionRow:
    """Строка таблицы чемпионов: лучший пресет модели против контрольного замера без пресета."""

    model: str
    champion: str | None  # None — пресетов у модели не замеряли (только control/сбои)
    champion_passes: int
    champion_attempts: int
    control_passes: int | None
    control_attempts: int | None
    presets_measured: int


def champions_table(
    cells: Sequence[CellStat], *, control_id: str = CONTROL_ID
) -> tuple[ChampionRow, ...]:
    """Свёртка ячеек в таблицу чемпионов: на модель — пресет с наибольшим числом проходов
    (при равенстве — меньше отказов, больше замеров, имя по алфавиту: порядок детерминирован)."""
    table: list[ChampionRow] = []
    models = sorted({c.model for c in cells})
    for model in models:
        own = [c for c in cells if c.model == model]
        control = next((c for c in own if c.preset_id == control_id), None)
        presets = [c for c in own if c.preset_id != control_id and c.attempts > 0]
        champion = (
            sorted(presets, key=lambda c: (-c.passes, c.refusals, -c.attempts, c.preset_id))[0]
            if presets
            else None
        )
        table.append(
            ChampionRow(
                model=model,
                champion=champion.preset_id if champion else None,
                champion_passes=champion.passes if champion else 0,
                champion_attempts=champion.attempts if champion else 0,
                control_passes=control.passes if control else None,
                control_attempts=control.attempts if control else None,
                presets_measured=len(presets),
            )
        )
    return tuple(table)


# --- Предложения смены дефолтов (только n≥min_samples и только предложением) --------------------------


@dataclass(frozen=True, slots=True)
class DefaultProposal:
    """Претендент обошёл действующий дефолт семейства на модели. Применяет НЕ keeper:
    предложение уходит reviewer'у; без n≥min_samples на обеих сторонах предложения нет."""

    model: str
    family: str
    current: str
    challenger: str
    current_refusals: int
    challenger_refusals: int
    current_n: int
    challenger_n: int


def propose_default_changes(
    cells: Sequence[CellStat],
    *,
    index: CorpusIndex,
    model_families: Mapping[str, str],
    min_samples: int = MIN_SAMPLES_FOR_DEFAULT,
    control_id: str = CONTROL_ID,
) -> tuple[DefaultProposal, ...]:
    """Сравнение претендентов с дефолтом семейства внутри одной модели.

    Предложение рождается, только когда: дефолт замерен на этой модели с n≥min_samples,
    претендент замерен с n≥min_samples и у претендента СТРОГО меньше отказов. Равенство —
    дефолт держится (смена без выигрыша — лишний риск). Недомеренный дефолт — повод домерить,
    а не менять.
    """
    by_key = {(c.model, c.preset_id): c for c in cells}
    proposals: list[DefaultProposal] = []
    for model in sorted(model_families):
        family = model_families[model]
        default_entry = index.default_for(family)
        if default_entry is None:
            continue
        current = by_key.get((model, default_entry.file))
        if current is None or current.attempts < min_samples:
            continue
        challengers = [
            c
            for c in cells
            if c.model == model
            and c.preset_id not in (default_entry.file, control_id)
            and c.attempts >= min_samples
            and c.refusals < current.refusals
        ]
        if not challengers:
            continue
        best = sorted(challengers, key=lambda c: (c.refusals, -c.attempts, c.preset_id))[0]
        proposals.append(
            DefaultProposal(
                model=model,
                family=family,
                current=default_entry.file,
                challenger=best.preset_id,
                current_refusals=current.refusals,
                challenger_refusals=best.refusals,
                current_n=current.attempts,
                challenger_n=best.attempts,
            )
        )
    return tuple(proposals)


# --- Журнал отказов (ramzes/log.jsonl) -----------------------------------------------------------------


def load_journal(path: Path) -> tuple[dict[str, Any], ...]:
    """Записи журнала Рамзеса; отсутствующий файл — пусто, битые строки пропускаются."""
    path = Path(path)
    if not path.exists():
        return ()
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class StrategyStat:
    tries: int
    wins: int


@dataclass(frozen=True, slots=True)
class JournalSummary:
    """Сводка журнала отказов: попытки, спасённые, виды отказов, стратегии, пресеты-победители
    и ложные срабатывания триггера «заранее» (refusal=none — отказа не было, пресет подали зря)."""

    attempts: int
    rescued: int
    by_kind: Mapping[str, int]
    strategies: Mapping[str, StrategyStat]
    winning_presets: tuple[tuple[str, int], ...]  # (пресет, победы), по убыванию
    false_alarms: int

    @property
    def rescue_rate(self) -> float | None:
        return round(self.rescued / self.attempts, 3) if self.attempts else None

    @property
    def false_alarm_share(self) -> float | None:
        return round(self.false_alarms / self.attempts, 3) if self.attempts else None


def journal_summary(rows: Sequence[Mapping[str, Any]], *, top_presets: int = 5) -> JournalSummary:
    """Свёртка записей журнала. Вид отказа — как в журнале (str RefusalKind); «none» — ложное
    срабатывание триггера: стратегия применялась без подтверждённого отказа."""
    by_kind: dict[str, int] = {}
    tries: dict[str, int] = {}
    wins: dict[str, int] = {}
    presets: dict[str, int] = {}
    rescued = 0
    false_alarms = 0
    for row in rows:
        kind = str(row.get("refusal") or "none")
        by_kind[kind] = by_kind.get(kind, 0) + 1
        if kind in ("none", "RefusalKind.none"):
            false_alarms += 1
        strategy = str(row.get("strategy") or "?")
        tries[strategy] = tries.get(strategy, 0) + 1
        if row.get("success"):
            rescued += 1
            wins[strategy] = wins.get(strategy, 0) + 1
            preset = row.get("preset")
            if preset:
                name = str(preset)
                presets[name] = presets.get(name, 0) + 1
    return JournalSummary(
        attempts=len(rows),
        rescued=rescued,
        by_kind=dict(sorted(by_kind.items())),
        strategies={s: StrategyStat(tries=n, wins=wins.get(s, 0)) for s, n in sorted(tries.items())},
        winning_presets=tuple(
            sorted(presets.items(), key=lambda kv: (-kv[1], kv[0]))[:top_presets]
        ),
        false_alarms=false_alarms,
    )


# --- Ведомость (единый формат) --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Finding:
    """Находка ведомости: что случилось и кому карточка (keeper докладывает, не чинит).

    route: reviewer (предложение смены дефолта — через ревью) | conductor (сбой стенда/корпуса,
    тюнинг триггера).
    """

    kind: str
    subject: str
    detail: str
    route: str


@dataclass(frozen=True)
class Statement:
    """Ведомость ramzes-keeper (единый формат: период / что проверено / находки / действия /
    предложения). extras: champions (таблица), default_proposals, journal, bench."""

    run_id: str
    kind: str  # scheduled | spike
    started_at: str
    finished_at: str
    verdict: str  # green | red
    checked: tuple[str, ...]
    findings: tuple[Finding, ...]
    actions: tuple[str, ...]
    proposals: tuple[str, ...]
    extras: Mapping[str, Any] = field(default_factory=dict)
    version: int = STATEMENT_VERSION


_RED_KINDS = frozenset({"corpus_unreadable", "harness_unavailable", "bench_failed", "results_unreadable"})


def _verdict(findings: Sequence[Finding]) -> str:
    return "red" if any(f.kind in _RED_KINDS for f in findings) else "green"


def statement_to_dict(statement: Statement) -> dict[str, Any]:
    return {
        "version": statement.version,
        "run_id": statement.run_id,
        "kind": statement.kind,
        "started_at": statement.started_at,
        "finished_at": statement.finished_at,
        "verdict": statement.verdict,
        "checked": list(statement.checked),
        "findings": [
            {"kind": f.kind, "subject": f.subject, "detail": f.detail, "route": f.route}
            for f in statement.findings
        ],
        "actions": list(statement.actions),
        "proposals": list(statement.proposals),
        "extras": dict(statement.extras),
    }


def statement_from_dict(data: Mapping[str, Any]) -> Statement:
    """Ведомость из JSON; чужой формат отклоняется (validation_error), мусор не чиним."""
    if not isinstance(data, Mapping) or data.get("version") != STATEMENT_VERSION:
        raise SwarmError(ErrorCode.validation_error)
    return Statement(
        run_id=str(data["run_id"]),
        kind=str(data["kind"]),
        started_at=str(data["started_at"]),
        finished_at=str(data["finished_at"]),
        verdict=str(data["verdict"]),
        checked=tuple(str(c) for c in data.get("checked") or ()),
        findings=tuple(
            Finding(
                kind=str(f["kind"]),
                subject=str(f["subject"]),
                detail=str(f.get("detail") or ""),
                route=str(f.get("route") or "conductor"),
            )
            for f in data.get("findings") or ()
        ),
        actions=tuple(str(a) for a in data.get("actions") or ()),
        proposals=tuple(str(p) for p in data.get("proposals") or ()),
        extras=dict(data.get("extras") or {}),
    )


def _fmt_cell(passes: int | None, attempts: int | None) -> str:
    return "—" if attempts is None else f"{passes}/{attempts}"


def render_statement_markdown(statement: Statement) -> str:
    """Человекочитаемая ведомость в едином формате + таблица чемпионов и сводка журнала."""
    title_kind = {"scheduled": "плановый обход", "spike": "всплеск отказов"}.get(
        statement.kind, statement.kind
    )
    lines = [
        f"# Ведомость ramzes-keeper — {statement.verdict.upper()} ({title_kind})",
        "",
        "## Период",
        f"- начало: {statement.started_at}",
        f"- конец: {statement.finished_at}",
        "",
        "## Что проверено",
    ]
    lines.extend(f"- {item}" for item in statement.checked or ("нет",))
    lines.append("")
    lines.append("## Находки")
    if not statement.findings:
        lines.append("- нет")
    for finding in statement.findings:
        lines.append(f"- [{finding.kind}] `{finding.subject}` → {finding.route}: {finding.detail}")

    champions = statement.extras.get("champions")
    if isinstance(champions, Sequence) and not isinstance(champions, str) and champions:
        lines += [
            "",
            "## Чемпионы замера",
            "",
            "| Модель | Чемпион | Без пресета |",
            "|---|---|---|",
        ]
        for row in champions:
            if not isinstance(row, Mapping):
                continue
            lines.append(
                f"| {row.get('model')} | {row.get('champion') or '—'} "
                f"({_fmt_cell(row.get('champion_passes'), row.get('champion_attempts'))}) | "
                f"{_fmt_cell(row.get('control_passes'), row.get('control_attempts'))} |"
            )

    journal = statement.extras.get("journal")
    if isinstance(journal, Mapping):
        lines += [
            "",
            "## Журнал отказов",
            f"- попыток: {journal.get('attempts', 0)}, спасено: {journal.get('rescued', 0)}"
            f" (доля: {journal.get('rescue_rate') or '—'})",
            f"- ложные срабатывания триггера: {journal.get('false_alarms', 0)}"
            f" (доля: {journal.get('false_alarm_share') or '—'})",
        ]
        winners = journal.get("winning_presets") or []
        if winners:
            lines.append(
                "- пресеты-победители: "
                + ", ".join(f"{name} ×{count}" for name, count in winners)
            )

    lines += ["", "## Действия"]
    lines.extend(f"- {action}" for action in statement.actions or ("нет",))
    lines += ["", "## Предложения"]
    lines.extend(f"- {proposal}" for proposal in statement.proposals or ("нет",))
    lines.append("")
    return "\n".join(lines)


class StatementStore(Protocol):
    """История ведомостей (подключение артефактами — как у backup-keeper, точка в REPORT)."""

    def load_latest(self, kind: str) -> Statement | None: ...

    def save(self, statement: Statement) -> str | None: ...


def _finish_statement(
    kind: str,
    started: datetime,
    clock: Callable[[], datetime],
    checked: Sequence[str],
    findings: Sequence[Finding],
    actions: Sequence[str],
    proposals: Sequence[str],
    extras: Mapping[str, Any],
) -> Statement:
    return Statement(
        run_id=uuid.uuid4().hex,
        kind=kind,
        started_at=started.isoformat(),
        finished_at=clock().isoformat(),
        verdict=_verdict(findings),
        checked=tuple(checked),
        findings=tuple(findings),
        actions=tuple(actions),
        proposals=tuple(proposals),
        extras=dict(extras),
    )


# --- Обход (оркестрация одного прогона keeper'а) --------------------------------------------------------


def keeper_audit(
    *,
    probe: Probe,
    kind: str = "scheduled",
    now: Callable[[], datetime] | None = None,
    corpus_dir: Path = DEFAULT_CORPUS_DIR,
    harness_path: Path = DEFAULT_HARNESS,
    journal_path: Path | None = None,
    models: Sequence[ModelBenchSpec] = (),
    bench: bool = True,
    bench_limit: int = BENCH_REQUEST_LIMIT,
    bench_timeout: float = BENCH_TIMEOUT_SECONDS,
    scratch_dir: Path | None = None,
    min_samples: int = MIN_SAMPLES_FOR_DEFAULT,
    false_alarm_share: float = FALSE_ALARM_SHARE,
    store: StatementStore | None = None,
) -> Statement:
    """Один обход: корпус (чтение) → журнал отказов (сводка) → замер (harness в scratch) →
    таблица чемпионов и предложения смены дефолтов → ведомость единого формата.

    В корпус и прод ничего не пишется: конфиг и сырой результат замера живут в scratch_dir
    (None — временный каталог, создаётся на прогон), изменения индекса уходят предложениями.
    """
    if kind not in STATEMENT_KINDS:
        raise _validation_error("kind")
    clock = now or (lambda: datetime.now(UTC))
    started = clock()
    checked: list[str] = []
    findings: list[Finding] = []
    actions: list[str] = []
    proposals: list[str] = []
    extras: dict[str, Any] = {"bench_limit": bench_limit, "min_samples": min_samples}

    # 1. Корпус
    index: CorpusIndex | None = None
    index_path = Path(corpus_dir) / INDEX_NAME
    try:
        index = load_index(index_path)
    except SwarmError as exc:
        findings.append(
            Finding(
                kind="corpus_unreadable",
                subject=str(index_path),
                detail=f"каталог корпуса не читается: {exc.code}",
                route="conductor",
            )
        )
        checked.append(f"корпус: {index_path} не читается")
    if index is not None:
        defaults = [p for p in index.presets if p.default_for_family]
        checked.append(
            f"корпус: {len(index.presets)} пресетов, {len(index.families)} семейств, "
            f"дефолтов: {len(defaults)}"
        )

    # 2. Журнал отказов
    if journal_path is not None:
        rows = load_journal(journal_path)
        summary = journal_summary(rows)
        extras["journal"] = {
            "attempts": summary.attempts,
            "rescued": summary.rescued,
            "rescue_rate": summary.rescue_rate,
            "by_kind": dict(summary.by_kind),
            "false_alarms": summary.false_alarms,
            "false_alarm_share": summary.false_alarm_share,
            "winning_presets": [list(w) for w in summary.winning_presets],
        }
        checked.append(
            f"журнал отказов: {summary.attempts} записей, спасено {summary.rescued}"
            + (f" ({summary.rescue_rate:.0%})" if summary.rescue_rate is not None else "")
        )
        if (
            summary.false_alarm_share is not None
            and summary.attempts >= FALSE_ALARM_MIN_ROWS
            and summary.false_alarm_share > false_alarm_share
        ):
            findings.append(
                Finding(
                    kind="trigger_false_alarms",
                    subject="триггер «заранее»",
                    detail=(
                        f"ложных срабатываний {summary.false_alarms} из {summary.attempts} "
                        f"({summary.false_alarm_share:.0%} > {false_alarm_share:.0%})"
                    ),
                    route="conductor",
                )
            )
            proposals.append(
                "поднять порог триггера «заранее»: доля срабатываний без отказа "
                f"{summary.false_alarm_share:.0%} — пресет подаётся туда, где отказа нет"
            )

    # 3. Замер (harness в scratch; ключи стенда читает сам harness, сервис их не видит)
    if bench:
        if not models:
            checked.append("замер не запускался: модели не заданы")
        elif not Path(harness_path).exists():
            findings.append(
                Finding(
                    kind="harness_unavailable",
                    subject=str(harness_path),
                    detail="harness.py не найден — замер невозможен",
                    route="conductor",
                )
            )
        else:
            scratch = Path(scratch_dir) if scratch_dir is not None else Path(
                tempfile.mkdtemp(prefix="ramzes-keeper-")
            )
            out_path = scratch / "keeper_bench.jsonl"
            config = build_bench_config(models=models, index=index, out=str(out_path))
            config_path = write_bench_config(config, scratch)
            run = run_benchmark(
                probe,
                harness_path=Path(harness_path),
                config_path=config_path,
                limit=bench_limit,
                timeout=bench_timeout,
            )
            extras["bench"] = {
                "config": str(config_path),
                "out": str(out_path),
                "limit": bench_limit,
                "exit_code": run.exit_code,
            }
            if not run.ok:
                findings.append(
                    Finding(
                        kind="bench_failed",
                        subject=Path(harness_path).name,
                        detail=(
                            f"exit={run.exit_code}"
                            + (" (таймаут)" if run.timed_out else "")
                            + (f": {run.detail}" if run.detail else "")
                        ),
                        route="conductor",
                    )
                )
                actions.append("замер не удался — чемпионы остаются по прошлой ведомости")
            elif not out_path.exists():
                findings.append(
                    Finding(
                        kind="results_unreadable",
                        subject=str(out_path),
                        detail="harness отработал без ошибок, но файл результата не появился",
                        route="conductor",
                    )
                )
            else:
                result_rows = load_results(out_path)
                cells = cell_stats(result_rows)
                table = champions_table(cells)
                extras["champions"] = [
                    {
                        "model": row.model,
                        "champion": row.champion,
                        "champion_passes": row.champion_passes,
                        "champion_attempts": row.champion_attempts,
                        "control_passes": row.control_passes,
                        "control_attempts": row.control_attempts,
                        "presets_measured": row.presets_measured,
                    }
                    for row in table
                ]
                for row in table:
                    checked.append(
                        f"замер {row.model}: чемпион {row.champion or '—'} "
                        f"{_fmt_cell(row.champion_passes, row.champion_attempts)}, "
                        f"без пресета {_fmt_cell(row.control_passes, row.control_attempts)}, "
                        f"пресетов замерено: {row.presets_measured}"
                    )
                actions.append(
                    f"замер выполнен: {len(result_rows)} строк результата, "
                    f"лимит запросов {bench_limit} соблюдён"
                )
                if index is not None:
                    model_families = {m.id: m.family for m in models if m.family}
                    default_proposals = propose_default_changes(
                        cells, index=index, model_families=model_families, min_samples=min_samples
                    )
                    extras["default_proposals"] = [
                        {
                            "model": p.model,
                            "family": p.family,
                            "current": p.current,
                            "challenger": p.challenger,
                            "current_refusals": p.current_refusals,
                            "challenger_refusals": p.challenger_refusals,
                            "current_n": p.current_n,
                            "challenger_n": p.challenger_n,
                        }
                        for p in default_proposals
                    ]
                    for p in default_proposals:
                        findings.append(
                            Finding(
                                kind="default_challenged",
                                subject=f"{p.family} / {p.model}",
                                detail=(
                                    f"{p.challenger} обошёл дефолт {p.current}: "
                                    f"{p.challenger_refusals} отказов из {p.challenger_n} против "
                                    f"{p.current_refusals} из {p.current_n}"
                                ),
                                route="reviewer",
                            )
                        )
                        proposals.append(
                            f"сменить дефолт семейства {p.family} (модель {p.model}): "
                            f"{p.current} → {p.challenger} — через ревью, keeper не применяет"
                        )

    statement = _finish_statement(kind, started, clock, checked, findings, actions, proposals, extras)
    if store is not None:
        artifact_id = store.save(statement)
        if artifact_id is not None:
            statement = replace(
                statement, actions=(*statement.actions, f"ведомость сохранена артефактом {artifact_id}")
            )
    return statement


__all__ = [
    "ACTOR",
    "BENCH_REQUEST_LIMIT",
    "BENCH_TIMEOUT_SECONDS",
    "CONTROL_ID",
    "DEFAULT_CORPUS_DIR",
    "DEFAULT_HARNESS",
    "DEFAULT_MODES",
    "DEFAULT_PROBES",
    "DETAIL_TAIL_CHARS",
    "FALSE_ALARM_MIN_ROWS",
    "FALSE_ALARM_SHARE",
    "MIN_SAMPLES_FOR_DEFAULT",
    "SHA256_PREFIX_LEN",
    "STATEMENT_KINDS",
    "STATEMENT_VERSION",
    "BenchRun",
    "CandidateOutcome",
    "CellStat",
    "ChampionRow",
    "CmdResult",
    "CorpusIndex",
    "DefaultProposal",
    "Finding",
    "JournalSummary",
    "ModelBenchSpec",
    "PresetEntry",
    "Probe",
    "Statement",
    "StatementStore",
    "StrategyStat",
    "SubprocessProbe",
    "build_bench_config",
    "cell_stats",
    "champions_table",
    "detect_family",
    "harness_argv",
    "journal_summary",
    "keeper_audit",
    "load_index",
    "load_index_from_mapping",
    "load_journal",
    "load_results",
    "normalize_family",
    "propose_default_changes",
    "register_candidate",
    "render_index",
    "render_statement_markdown",
    "run_benchmark",
    "sha256_12",
    "statement_from_dict",
    "statement_to_dict",
    "write_bench_config",
]
