"""Проектный слой CLI: рабочая папка (`--workdir`), инициализация harness-проекта и
состояние локальных сессий (`status`/`review`/`cancel`).

Ничего не имитирует: `init` пишет реальные каталоги и конфиг, `cancel` пишет реальный
журнальный шаг и маркер отмены. Сетевого доступа здесь нет — серверные задачи
обрабатываются в `harness.cli` через owner-клиент.
"""

from __future__ import annotations

import dataclasses
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from harness.config import Config, ModelConfig, SessionConfig, WorkspaceConfig, load
from harness.observability import agent_summaries
from harness.safety import redact
from harness.session import SESSION_ID, Session
from harness.tui.chat_repl import read_session_records, read_session_records_with_skips

HARNESS_DIR = ".harness"
DEFAULT_CONFIG_NAME = "harness.toml"
PROJECT_MARKER = "project.json"
CANCEL_MARKER = ".cancelled"
PROJECT_VERSION = 1


@dataclass(frozen=True)
class InitResult:
    """Итог `harness init`: куда и что создано (idempotent-friendly)."""

    workdir: Path
    config_path: Path
    workspace_root: Path
    sessions_dir: Path
    created: bool          # каталоги/маркер созданы в этом вызове
    config_created: bool   # конфиг записан в этом вызове
    already_initialized: bool

    def to_dict(self) -> dict:
        return {
            "type": "init",
            "workdir": str(self.workdir),
            "config": str(self.config_path),
            "workspace": str(self.workspace_root),
            "sessions": str(self.sessions_dir),
            "created": self.created,
            "config_created": self.config_created,
            "already_initialized": self.already_initialized,
        }


def _render_config(workspace_root: Path, sessions_dir: Path, model: ModelConfig) -> str:
    # JSON-строки с неэкранированным Unicode совместимы с базовыми строками TOML.
    return (
        "# Создано `sqwidix init`. Правьте осторожно: неизвестные ключи — ошибка запуска.\n"
        "[model]\n"
        f'base_url = {json.dumps(model.base_url, ensure_ascii=False)}\n'
        f'model = {json.dumps(model.model, ensure_ascii=False)}\n'
        + (f'key_file = {json.dumps(model.key_file, ensure_ascii=False)}\n' if model.key_file else "")
        + "\n[workspace]\n"
        f'root = {json.dumps(str(workspace_root), ensure_ascii=False)}\n'
        "\n"
        "[session]\n"
        f'dir = {json.dumps(str(sessions_dir), ensure_ascii=False)}\n'
    )


def init_project(workdir: Path, *, force: bool = False, model: ModelConfig = ModelConfig()) -> InitResult:
    """Создать структуру harness-проекта в `workdir` идемпотентно.

    Создаются: `<workdir>`, `<workdir>/.harness/sessions`, `<workdir>/work`, маркер
    `<workdir>/.harness/project.json` и конфиг `<workdir>/harness.toml`.
    Существующий конфиг не перетирается, кроме `force=True`.
    """
    workdir = Path(workdir).expanduser().resolve()
    harness_dir = workdir / HARNESS_DIR
    sessions_dir = harness_dir / "sessions"
    workspace_root = workdir / "work"
    config_path = workdir / DEFAULT_CONFIG_NAME
    marker = harness_dir / PROJECT_MARKER

    already = config_path.is_file() and marker.is_file()
    created = False
    config_created = False

    workdir.mkdir(parents=True, exist_ok=True)
    sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _narrow_dir(sessions_dir)
    workspace_root.mkdir(parents=True, exist_ok=True)
    if not marker.is_file() or force:
        _atomic_write(marker, json.dumps(
            {"version": PROJECT_VERSION, "created_at": _now_iso(), "workspace": str(workspace_root),
             "sessions": str(sessions_dir)}, ensure_ascii=False, indent=2) + "\n")
        created = True
    if not config_path.is_file() or force:
        _atomic_write(config_path, _render_config(workspace_root, sessions_dir, model))
        config_created = True

    return InitResult(
        workdir=workdir, config_path=config_path, workspace_root=workspace_root,
        sessions_dir=sessions_dir, created=created or config_created,
        config_created=config_created, already_initialized=already and not config_created,
    )


def _narrow_dir(path: Path, mode: int = 0o700) -> None:
    """Сузить права каталога до `mode`, не следуя по симлинкам (W045-03 для `init`)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return  # симлинк или нет доступа — не трогаем
    try:
        if os.fstat(fd).st_uid == os.getuid():
            os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp_path = Path(tmp.name)
        try:
            tmp.write(text.encode("utf-8"))
            tmp.close()
            os.replace(tmp_path, path)
        finally:
            tmp_path.unlink(missing_ok=True)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def resolve_config(workdir: str | None, config_path: str | None, *, base: Config | None = None) -> Config:
    """Собрать `Config` для команды.

    Приоритет: явный `--config` > `harness.toml`/`.harness/config.toml` в `--workdir` >
    встроенные значения. Относительные `workspace.root` и `session.dir` при заданном
    `--workdir` считаются от него, а не от текущего каталога процесса.
    Поиск проекта от cwd вверх — в `choose_config` (W045-01).
    """
    if config_path is not None:
        cfg = load(config_path)
        return _rebase(cfg, Path(workdir).expanduser().resolve()) if workdir is not None else cfg
    if workdir is not None:
        wd = Path(workdir).expanduser().resolve()
        candidate = _project_config_file(wd)
        if candidate is not None:
            return _rebase(load(candidate), wd)
        default = base if base is not None else Config()
        return _rebase(default, wd)
    return base if base is not None else load(None)


CONFIG_SOURCES = ("flag", "workdir", "discovered", "default")


@dataclass(frozen=True)
class ConfigChoice:
    """W045-01: какой конфиг выбран и почему (`doctor` печатает это одной строкой)."""

    source: str              # flag | workdir | discovered | default
    path: Path | None        # файл конфига; None — встроенные значения
    workdir: Path | None     # каталог, от которого считаются относительные пути
    reason: str

    def describe(self) -> str:
        where = str(self.path) if self.path is not None else "встроенные значения"
        return f"конфиг: {where} (источник: {self.source} — {self.reason})"

    def to_dict(self) -> dict:
        return {"source": self.source, "path": str(self.path) if self.path is not None else None,
                "workdir": str(self.workdir) if self.workdir is not None else None, "reason": self.reason}


def _project_files(directory: Path) -> tuple[Path, Path, Path]:
    """`harness.toml`, `.harness/config.toml` и маркер `.harness/project.json` каталога."""
    inner = directory / HARNESS_DIR
    return directory / DEFAULT_CONFIG_NAME, inner / "config.toml", inner / PROJECT_MARKER


def _project_config_file(directory: Path) -> Path | None:
    for candidate in _project_files(directory)[:2]:
        if candidate.is_file():
            return candidate
    return None


def discover_project_dir(start: Path | str | None = None) -> Path | None:
    """Найти каталог проекта от `start` (по умолчанию cwd) вверх.

    Проект — каталог с `harness.toml`, `.harness/config.toml` или маркером
    `.harness/project.json`. Поиск останавливается на корне git-репозитория
    (каталог с `.git`, включая файл `.git` у worktree), а вне git — на `/`.
    """
    try:
        current = Path(start if start is not None else Path.cwd()).expanduser().resolve()
    except OSError:
        return None
    for directory in (current, *current.parents):
        if _project_config_file(directory) is not None or _project_files(directory)[2].is_file():
            return directory
        if (directory / ".git").exists():
            return None
    return None


def choose_config(workdir: str | None, config_path: str | None, *,
                  cwd: Path | str | None = None, loader=load) -> tuple[Config, ConfigChoice]:
    """W045-01: единый порядок `--config` > `--workdir` > поиск от cwd вверх > встроенные значения.

    `loader` читает явный `--config` без `--workdir` и встроенные значения (`loader(None)`).
    """
    if config_path is not None:
        wd = Path(workdir).expanduser().resolve() if workdir is not None else None
        cfg = resolve_config(workdir, config_path) if workdir is not None else loader(config_path)
        return cfg, ConfigChoice("flag", Path(config_path).expanduser(), wd, "указан --config")
    if workdir is not None:
        wd = Path(workdir).expanduser().resolve()
        found = _project_config_file(wd)
        reason = (f"--workdir {wd}" if found is not None
                  else f"--workdir {wd}: файла конфига нет, встроенные значения от этой папки")
        return resolve_config(workdir, None), ConfigChoice("workdir", found, wd, reason)
    project = discover_project_dir(cwd)
    if project is not None:
        found = _project_config_file(project)
        reason = (f"найден поиском от текущей папки вверх в {project}" if found is not None
                  else f"маркер проекта {_project_files(project)[2]}, встроенные значения от этой папки")
        return resolve_config(str(project), None), ConfigChoice("discovered", found, project, reason)
    return (loader(None), ConfigChoice(
        "default", None, None,
        "проект не найден от текущей папки вверх до корня git; укажите --config или --workdir"))


def _rebase(cfg: Config, workdir: Path) -> Config:
    workspace = Path(cfg.workspace.root)
    if not workspace.is_absolute():
        workspace = workdir / workspace
    sessions = Path(cfg.session.dir)
    if not sessions.is_absolute():
        sessions = workdir / sessions
    return dataclasses.replace(
        cfg,
        workspace=WorkspaceConfig(root=str(workspace)),
        session=dataclasses.replace(cfg.session, dir=str(sessions)),
    )


def default_project_config(workdir: Path) -> Config:
    """Конфиг по умолчанию для проекта без файла настроек (используется тестами/утилитами)."""
    return Config(
        model=ModelConfig(),
        workspace=WorkspaceConfig(root=str(Path(workdir) / "work")),
        session=SessionConfig(dir=str(Path(workdir) / HARNESS_DIR / "sessions")),
    )


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def read_cancel_marker(session_dir: Path) -> dict | None:
    return _read_json(Path(session_dir) / CANCEL_MARKER)


def session_state(
    base_dir: Path | str,
    session_id: str,
    *,
    heartbeat_interval_s: float | None = None,
    now_ts: float | None = None,
) -> dict:
    """Состояние локальной сессии: активна / завершена / отменена, плюс сводка агентов."""
    import time as _time

    base = Path(base_dir)
    records, skipped_lines = read_session_records_with_skips(base, session_id)
    session_dir = base / session_id
    summaries = agent_summaries(records)
    root = next((s for s in summaries if s["agent"] == "root"), summaries[0] if summaries else None)
    reports = [r for r in records if r.get("kind") == "report" and r.get("agent") == "root"]
    last_report = reports[-1] if reports else {}
    heartbeats = [r for r in records if r.get("kind") == "progress_heartbeat"]
    last_hb = heartbeats[-1] if heartbeats else {}
    checkpoint = _read_json(session_dir / "checkpoint.json") or {}
    marker = read_cancel_marker(session_dir)
    cancelled = marker is not None
    finished = bool(reports) or bool(checkpoint.get("finished"))

    raw_usd = last_report.get("usd") if "usd" in last_report else checkpoint.get("usd", last_hb.get("usd"))
    usd_val = float(raw_usd) if isinstance(raw_usd, (int, float)) else None

    last_event_ts = last_hb.get("ts") or checkpoint.get("updated_at_ts")
    if finished or cancelled:
        stale = False
        freshness = "terminal"
    elif heartbeat_interval_s is None or not isinstance(last_event_ts, (int, float)):
        stale = False
        freshness = "unknown"
    else:
        cur = _time.time() if now_ts is None else now_ts
        stale = (cur - float(last_event_ts)) > (2.0 * float(heartbeat_interval_s))
        freshness = "stale" if stale else "fresh"

    return {
        "session_id": session_id,
        "goal": (root or {}).get("goal") or next((r.get("task") for r in records if r.get("kind") == "start"), ""),
        "phase": (root or {}).get("phase", "unknown"),
        "steps": (root or {}).get("steps") or checkpoint.get("steps", 0),
        "agents_count": len(summaries),
        "usd": usd_val,
        "stop_reason": last_report.get("stop_reason"),
        "partial": last_report.get("partial"),
        "cancelled": cancelled,
        "cancel_reason": (marker or {}).get("reason"),
        "finished": finished,
        "active": (not cancelled) and (not finished),
        "stale": stale,
        "freshness": freshness,
        "skipped_lines": skipped_lines,
    }


def session_views(base_dir: Path | str) -> list[dict]:
    """Все локальные сессии (по одной папке с `session.jsonl`) с полем `active`."""
    base = Path(base_dir)
    if not base.is_dir():
        return []
    views: list[dict] = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if not SESSION_ID.fullmatch(entry.name) or not entry.is_dir() or not (entry / "session.jsonl").is_file():
            continue
        views.append(session_state(base, entry.name))
    return views


@dataclass(frozen=True)
class CancelOutcome:
    session_id: str
    cancelled: bool            # отменена в этом вызове
    already_cancelled: bool
    finished: bool             # уже завершена штатно -> отменять нечего
    reason: str
    marker: Path

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "cancelled": self.cancelled,
            "already_cancelled": self.already_cancelled,
            "finished": self.finished,
            "reason": self.reason,
            "marker": str(self.marker),
        }


def cancel_session(base_dir: Path | str, session_id: str, reason: str) -> CancelOutcome:
    """Отметить локальную сессию отменённой: маркер `.cancelled` + шаг в журнале.

    Сессию без `session.jsonl` читает `read_session_records` и поднимает `SessionError`.
    Повторный вызов идемпотентен. Уже завершённую сессию не трогаем (`finished=True`).
    """
    base = Path(base_dir)
    session_dir = base / session_id
    state = session_state(base, session_id)  # валидирует id и наличие
    marker = session_dir / CANCEL_MARKER
    if state["cancelled"]:
        return CancelOutcome(session_id, cancelled=False, already_cancelled=True, finished=False,
                             reason=state["cancel_reason"] or "", marker=marker)
    if state["finished"]:
        return CancelOutcome(session_id, cancelled=False, already_cancelled=False, finished=True,
                             reason=reason, marker=marker)
    reason = redact(reason)
    _atomic_write(marker, json.dumps({"version": 1, "reason": reason, "at": _now_iso()},
                                     ensure_ascii=False, indent=2) + "\n")
    Session(base, session_id).append_step({"kind": "cancel", "agent": "root", "reason": reason})
    return CancelOutcome(session_id, cancelled=True, already_cancelled=False, finished=False,
                         reason=reason, marker=marker)
