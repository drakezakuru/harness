"""S137-05/S137-06: `sqwidix compare` — Arena-lite для сохранённых модельных профилей.

Каждый прогон получает собственный workdir: `git worktree` от базового SHA для git-папки
или явную копию (`--allow-copy`) для не-git. Прогоны не пишут в основную папку, не пушат
и не делят сессии: журнал каждого прогона лежит в каталоге отчёта, а не в `[session].dir`
проекта. Победителя выбирает только человек через `compare pick`; авторанжирования нет.

Метрики берутся из `session.jsonl` каждого прогона (шаги и tool calls), а не из слов
модели. Секунды — измеренное wall time процесса прогона. Токены не бюджет (A20).
"""

from __future__ import annotations

import dataclasses
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_text
from .config import Config, ModelConfig
from .limits import Limits
from .safety import redact

SCHEMA = "sqwidix.compare.v1"
COMPARE_JSON = "compare.json"
COMPARE_MD = "compare.md"
EVENTS_JSONL = "events.jsonl"
RUNS_DIR = "runs"
DEFAULT_ROOT = Path(".harness") / "compare"
MAX_DIFF_FILE_BYTES = 8 * 1024 * 1024
_MAX_ERROR_CHARS = 500
_STATUS_OK = "ok"
_STATUS_FAILED = "failed"


class CompareError(RuntimeError):
    """Ошибка постановки сравнения: неправильный профиль, папка, задача или отчёт."""


@dataclass(frozen=True)
class RunOutcome:
    exit_code: int
    error: str | None = None


@dataclass(frozen=True)
class RunContext:
    """Всё, что нужно одному прогону; исполнитель не получает доступ к основной папке."""

    run_id: str
    profile: str
    model: str
    workdir: Path
    worktree_root: Path
    session_dir: Path
    session_id: str
    config_path: Path
    log_path: Path
    task: str
    task_file: Path
    out_dir: Path
    base_sha: str | None
    isolation: str
    isolation_note: str
    limits: Limits


Executor = Callable[[RunContext], int | RunOutcome]


@dataclass(frozen=True)
class _GitInfo:
    repo_root: Path | None = None
    base_sha: str | None = None

    @property
    def is_git(self) -> bool:
        return self.repo_root is not None and self.base_sha is not None


@dataclass(frozen=True)
class _RunFiles:
    files: list[dict[str, Any]]
    additions: int
    deletions: int
    method: str


# --- Пути отчёта ---------------------------------------------------------------------------------


def _default_out_dir() -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    return (Path.cwd() / DEFAULT_ROOT / stamp).resolve()


def ensure_out_dir(value: str | Path | None) -> Path:
    """Создать каталог отчёта; готовый compare.json в нём не перезаписывается."""
    if value is None:
        out = _default_out_dir()
        out.mkdir(parents=True, exist_ok=False)
        try:
            atomic_write_text(out.parent / "LATEST", out.name + "\n", mode=0o600)
        except OSError:
            pass  # указатель «последнего» — удобство, не условие отчёта
        return out
    out = Path(value).expanduser().resolve()
    if (out / COMPARE_JSON).exists():
        raise CompareError(f"в {out} уже есть {COMPARE_JSON}: выберите другой --out")
    out.mkdir(parents=True, exist_ok=True)
    return out


def resolve_out_dir(value: str | Path | None) -> Path:
    """Найти каталог отчёта для `compare pick`: явный --out или последний compare."""
    if value is not None:
        out = Path(value).expanduser().resolve()
        if not (out / COMPARE_JSON).is_file():
            raise CompareError(f"в {out} нет {COMPARE_JSON}")
        return out
    root = (Path.cwd() / DEFAULT_ROOT).resolve()
    latest = root / "LATEST"
    if latest.is_file():
        name = latest.read_text(encoding="utf-8").strip()
        candidate = (root / name).resolve()
        if name and (candidate / COMPARE_JSON).is_file():
            return candidate
    candidates = sorted(
        (child for child in root.glob("*") if (child / COMPARE_JSON).is_file()),
        key=lambda path: path.name,
        reverse=True,
    ) if root.is_dir() else []
    if not candidates:
        raise CompareError("не найден отчёт compare: укажите --out")
    return candidates[0].resolve()


# --- Git -----------------------------------------------------------------------------------------


def _run_git(cwd: Path, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _git_info(base_dir: Path) -> _GitInfo:
    try:
        top = _run_git(base_dir, "rev-parse", "--show-toplevel", timeout=10.0)
        if top.returncode != 0:
            return _GitInfo()
        repo_root = Path(top.stdout.decode("utf-8", "replace").strip() or ".").resolve()
        sha = _run_git(repo_root, "rev-parse", "HEAD", timeout=10.0)
        if sha.returncode != 0:
            return _GitInfo()
        base_sha = sha.stdout.decode("ascii", "replace").strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", base_sha):
            return _GitInfo()
    except (OSError, subprocess.SubprocessError):
        return _GitInfo()
    return _GitInfo(repo_root=repo_root, base_sha=base_sha)


def _worktree_add(repo_root: Path, worktree: Path, base_sha: str) -> None:
    worktree.parent.mkdir(parents=True, exist_ok=True)
    result = _run_git(repo_root, "worktree", "add", "--detach", str(worktree), base_sha, timeout=120.0)
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        reason = detail[-1] if detail else "git worktree add завершился ошибкой"
        raise CompareError(f"не удалось создать worktree: {reason}")


def _worktree_remove(repo_root: Path, worktree: Path) -> None:
    try:
        _run_git(repo_root, "worktree", "remove", "--force", str(worktree), timeout=60.0)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        _run_git(repo_root, "worktree", "prune", timeout=30.0)
    except (OSError, subprocess.SubprocessError):
        pass


def _git_numstat(worktree_root: Path, base_sha: str) -> _RunFiles:
    """S137-06: `git diff --numstat base..run`; untracked файлы входят через `git add -A`."""
    try:
        add = _run_git(worktree_root, "add", "-A", timeout=60.0)
        if add.returncode != 0:
            return _RunFiles([], 0, 0, "git")
        diff = _run_git(
            worktree_root,
            "diff", "--cached", "--numstat", "--no-renames", "-z", base_sha,
            timeout=120.0,
        )
        if diff.returncode != 0:
            return _RunFiles([], 0, 0, "git")
    except (OSError, subprocess.SubprocessError):
        return _RunFiles([], 0, 0, "git")
    files: list[dict[str, Any]] = []
    additions = deletions = 0
    for raw in diff.stdout.split(b"\0"):
        if not raw:
            continue
        parts = raw.split(b"\t", 2)
        if len(parts) != 3:
            continue
        add_raw, del_raw, path_raw = parts
        path = path_raw.decode("utf-8", "surrogateescape")
        if not path:
            continue
        added = _positive_int(add_raw)
        removed = _positive_int(del_raw)
        additions += added
        deletions += removed
        files.append({"path": path, "additions": added, "deletions": removed})
    files.sort(key=lambda item: item["path"])
    return _RunFiles(files, additions, deletions, "git")


def _positive_int(raw: bytes) -> int:
    try:
        value = int(raw)
    except ValueError:
        return 0
    return value if value > 0 else 0


# --- Копия и difflib -----------------------------------------------------------------------------


def _skip_copy(child: Path, skips: Sequence[Path]) -> bool:
    if child.name == ".git":
        return True
    for skip in skips:
        try:
            if child == skip or child.is_relative_to(skip):
                return True
        except OSError:
            continue
    return False


def _copy_tree(source: Path, target: Path, skips: Sequence[Path]) -> None:
    resolved_skips = [path.resolve() for path in skips]

    def ignore(directory: str, names: list[str]) -> set[str]:
        return {name for name in names if _skip_copy(Path(directory) / name, resolved_skips)}

    shutil.copytree(source, target, symlinks=True, ignore=ignore)


def _text_lines(path: Path) -> list[str] | None:
    """Строки файла или None для бинарного/слишком большого: 0/0 в отчёте честнее вранья."""
    try:
        if path.stat().st_size > MAX_DIFF_FILE_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\0" in raw[:8192]:
        return None
    return raw.decode("utf-8", "replace").splitlines()


def _diff_copy(base_dir: Path, run_dir: Path, skips: Sequence[Path]) -> _RunFiles:
    """Построчный diff копии через difflib (method=copy).

    `skips` относится только к основной папке (каталог отчёта/сессии не входят в базу);
    сам run_dir лежит внутри каталога отчёта и не должен отбрасываться.
    """
    resolved_skips = [path.resolve() for path in skips]
    base_files = _relative_files(base_dir, resolved_skips)
    run_files = _relative_files(run_dir, [])
    files: list[dict[str, Any]] = []
    additions = deletions = 0
    for rel in sorted(base_files | run_files):
        old_path = base_dir / rel
        new_path = run_dir / rel
        old_lines = _text_lines(old_path) if rel in base_files else []
        new_lines = _text_lines(new_path) if rel in run_files else []
        if old_lines is None or new_lines is None:
            added = removed = 0
        else:
            added, removed = _line_delta(old_lines, new_lines)
        if added or removed:
            files.append({"path": rel, "additions": added, "deletions": removed})
            additions += added
            deletions += removed
    return _RunFiles(files, additions, deletions, "copy")


def _relative_files(root: Path, skips: Sequence[Path]) -> set[str]:
    found: set[str] = set()
    if not root.is_dir():
        return found
    for directory, dirs, names in os.walk(root, followlinks=False):
        current = Path(directory)
        dirs[:] = [name for name in dirs if not _skip_copy(current / name, skips)]
        for name in names:
            path = current / name
            if not path.is_file() or _skip_copy(path, skips):
                continue
            found.add(path.relative_to(root).as_posix())
    return found


def _line_delta(old_lines: list[str], new_lines: list[str]) -> tuple[int, int]:
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    added = removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in {"replace", "delete"}:
            removed += i2 - i1
        if tag in {"replace", "insert"}:
            added += j2 - j1
    return added, removed


# --- Метрики прогона -----------------------------------------------------------------------------


def _session_metrics(session_base: Path, session_id: str) -> dict[str, Any]:
    """Шаги и tool calls — из session.jsonl, не из отчёта модели.

    Идентификатор сессии CLI выбирает сам; каталог прогона выделен одному запуску,
    поэтому журнал ищется по факту, а ожидаемый id — лишь первый кандидат.
    """
    session_dir = Path(session_base) / session_id
    if not (session_dir / "session.jsonl").is_file():
        try:
            candidates = [
                child for child in Path(session_base).glob("*")
                if (child / "session.jsonl").is_file()
            ]
        except OSError:
            candidates = []
        if candidates:
            session_dir = max(candidates, key=lambda path: (path / "session.jsonl").stat().st_mtime)
    session_id = session_dir.name
    journal = session_dir / "session.jsonl"
    steps = 0
    tool_calls = 0
    if journal.is_file():
        try:
            lines = journal.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(record, dict):
                continue
            agent = record.get("agent")
            if agent not in (None, "root"):
                continue
            step = record.get("step")
            if isinstance(step, int) and not isinstance(step, bool):
                steps = max(steps, step)
            # Финальный report пишет loop (не модель) и знает полное число шагов,
            # включая finish без отдельной строки действия.
            if record.get("kind") == "report" and type(record.get("steps")) is int:
                steps = max(steps, record["steps"])
            if "action" in record:
                tool_calls += 1
    return {"steps": steps, "tool_calls": tool_calls, "session_id": session_id}


# --- Конфиг прогона ------------------------------------------------------------------------------


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise CompareError(f"неподдерживаемое значение конфигурации: {type(value).__name__}")


def _toml_table(name: str, values: dict[str, object]) -> list[str]:
    lines = [f"[{name}]"]
    for key in sorted(values):
        value = values[key]
        if value is None:
            continue
        lines.append(f"{key} = {_toml_value(value)}")
    return lines + [""]


def _profile_fields(profile: ModelConfig, base_dir: Path) -> dict[str, object]:
    fields: dict[str, object] = {}
    for item in dataclasses.fields(profile):
        value = getattr(profile, item.name)
        if value is None:
            continue
        if item.name == "key_file":
            key_path = Path(str(value)).expanduser()
            value = str(key_path if key_path.is_absolute() else (base_dir / key_path).resolve())
        fields[item.name] = value
    # Провайдерный потолок — единственное честное имя; legacy-алиас не дублируем.
    if fields.get("provider_max_output_tokens") is not None:
        fields.pop("max_output_tokens", None)
    return fields


def _limits_fields(limits: Limits) -> dict[str, object]:
    allowed = ("steps", "minutes", "usd", "hard_usd", "max_children", "max_depth",
               "seconds", "cycles", "protocol_errors", "repeated_actions", "no_progress_steps")
    return {name: getattr(limits, name) for name in allowed}


def _render_run_config(ctx: RunContext, profile: ModelConfig, base_dir: Path) -> str:
    lines: list[str] = ["# sqwidix compare: одноразовый конфиг изолированного прогона", ""]
    lines += _toml_table("model", _profile_fields(profile, base_dir))
    lines += _toml_table("limits", _limits_fields(ctx.limits))
    lines += _toml_table("workspace", {"root": str(ctx.workdir)})
    lines += _toml_table("session", {"dir": str(ctx.session_dir)})
    lines += _toml_table("jev", {"mode": "off"})
    lines += _toml_table("git", {"auto_commit": "off"})
    return "\n".join(lines).rstrip() + "\n"


def _run_timeout(limits: Limits) -> float:
    if limits.seconds is not None:
        return float(limits.seconds) + 120.0
    return 3600.0


def _execute_subprocess(ctx: RunContext, profile: ModelConfig) -> RunOutcome:
    """Штатный исполнитель: отдельный процесс CLI в изолированном workdir, без push и без сети к owner."""
    # Относительный key_file профиля резолвится от каталога вызова, как и в обычном CLI.
    config_text = _render_run_config(ctx, profile, Path.cwd())
    atomic_write_text(ctx.config_path, config_text, mode=0o600, create_parents=True)
    command = [
        sys.executable, "-m", "sqwidix.cli", "run",
        "--offline", "--non-interactive", "--mode", "ultra", "--json",
        "--config", str(ctx.config_path), "--workdir", str(ctx.workdir), "-",
    ]
    try:
        fd = os.open(ctx.log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.run(
                command,
                input=ctx.task,
                text=True,
                cwd=str(ctx.workdir),
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=_run_timeout(ctx.limits),
                check=False,
            )
    except subprocess.TimeoutExpired:
        return RunOutcome(exit_code=124, error="timeout: прогон превысил [limits].seconds")
    except OSError as exc:
        return RunOutcome(exit_code=127, error=f"{type(exc).__name__}: {exc}")
    if proc.returncode == 0:
        return RunOutcome(exit_code=0)
    return RunOutcome(exit_code=proc.returncode, error=f"exit:{proc.returncode}")


# --- События и отчёт -----------------------------------------------------------------------------


def _event(out_dir: Path, name: str, **fields: Any) -> None:
    payload = {"event": name, "ts": round(time.time(), 3), **fields}
    try:
        with open(out_dir / EVENTS_JSONL, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _md(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _render_markdown(report: dict[str, Any], *, keep: bool = False) -> str:
    runs = report.get("runs", [])
    winner = report.get("winner")
    lines = [
        "# Сравнение моделей (Arena-lite)",
        "",
        f"- Схема: `{report.get('schema', SCHEMA)}`",
        f"- Задача sha256: `{report.get('task_sha256', '')}`",
        f"- База: `{report.get('base_sha') or 'copy'}`",
        f"- Прогонов: {len(runs)}",
        "- Секунды — wall time процесса прогона; шаги и tool calls — из `session.jsonl`.",
        "",
        "| run | профиль | модель | изоляция | статус | exit | шаги | сек | tool calls | + | − | файлов |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for run in runs:
        lines.append(
            "| `{run_id}` | {profile} | {model} | {isolation} | {status} | {exit_code} | {steps} | "
            "{seconds} | {tool_calls} | {total_additions} | {total_deletions} | {count} |".format(
                run_id=_md(run.get("run_id", "")),
                profile=_md(run.get("profile", "")),
                model=_md(run.get("model", "")),
                isolation=_md(run.get("isolation", "")),
                status=_md(run.get("status", "")),
                exit_code=run.get("exit_code", 0),
                steps=run.get("steps", 0),
                seconds=run.get("seconds", 0),
                tool_calls=run.get("tool_calls", 0),
                total_additions=run.get("total_additions", 0),
                total_deletions=run.get("total_deletions", 0),
                count=len(run.get("files", [])),
            )
        )
    lines += ["", "## Файлы по прогонам", ""]
    if not runs:
        lines.append("Прогонов нет.")
    for run in runs:
        lines.append(f"### `{_md(run.get('run_id', ''))}` — {_md(run.get('profile', ''))} ({run.get('status', '')})")
        if run.get("isolation_note"):
            lines.append("")
            lines.append(f"Изоляция: {run['isolation_note']}")
        files = run.get("files", [])
        if not files:
            lines.append("")
            lines.append("Изменённых файлов нет.")
            continue
        lines += ["", "| файл | + | − |", "|---|---|---|"]
        for item in files:
            lines.append(f"| `{_md(item.get('path', ''))}` | {item.get('additions', 0)} | {item.get('deletions', 0)} |")
        lines.append("")
    lines += ["## Победитель", ""]
    if winner:
        lines.append(f"Выбран вручную: `{winner}`.")
    else:
        lines.append("Не выбран. Автоматического ранжирования нет; выбор — только вручную:")
        lines.append("")
        lines.append("```bash")
        lines.append("sqwidix compare pick <run_id> --out <DIR>")
        lines.append("```")
    if keep:
        lines += ["", "Прогоны запускались с `--keep`: workdir и журналы сессий оставлены в "
                      "`<out>/runs/<run_id>/`."]
    return "\n".join(lines).rstrip() + "\n"


def _write_report(out_dir: Path, report: dict[str, Any], *, keep: bool = False) -> None:
    atomic_write_text(
        out_dir / COMPARE_JSON,
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
        create_parents=True,
    )
    atomic_write_text(out_dir / COMPARE_MD, _render_markdown(report, keep=keep), mode=0o600, create_parents=True)
    _event(out_dir, "compare.report", path=str(out_dir / COMPARE_JSON))


def format_summary(report: dict[str, Any], out_dir: Path | None = None) -> str:
    runs = report.get("runs", [])
    lines = [f"сравнение: прогонов {len(runs)}, база {report.get('base_sha') or 'copy'}"]
    for run in runs:
        lines.append(
            f"  {run.get('run_id')}: {run.get('profile')} [{run.get('status')}] "
            f"exit={run.get('exit_code')} шаги={run.get('steps')} сек={run.get('seconds')} "
            f"tools={run.get('tool_calls')} +{run.get('total_additions')}/-{run.get('total_deletions')}"
        )
    lines.append("победитель: " + (str(report.get("winner")) if report.get("winner") else "не выбран (compare pick)"))
    if out_dir is not None:
        lines.append(f"отчёт: {out_dir / COMPARE_JSON}")
    return "\n".join(lines)


# --- Сравнение -----------------------------------------------------------------------------------


def _validate_profiles(cfg: Config, names: Sequence[str]) -> list[str]:
    if not names:
        raise CompareError("нужен хотя бы один --profile (сохранённый [profiles.<name>])")
    ordered: list[str] = []
    for name in names:
        if name not in cfg.model_profiles:
            known = ", ".join(sorted(cfg.model_profiles)) or "нет"
            raise CompareError(f"неизвестный профиль {name!r}: сохранённые профили — {known}")
        if name not in ordered:
            ordered.append(name)
    return ordered


def _read_task(task_file: str | Path) -> tuple[Path, str, str]:
    if not str(task_file).strip():
        raise CompareError("нужен --task-file TASK.md с текстом задачи")
    path = Path(task_file).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CompareError(f"не удалось прочитать --task-file {path}: {exc}") from None
    if not text.strip():
        raise CompareError("--task-file пуст: нужен текст задачи")
    return path, text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _new_run_id(profile: str, index: int) -> str:
    return f"{profile}-{index:02d}-{uuid.uuid4().hex[:6]}"


def _cleanup_run(ctx: RunContext, keep: bool, git_info: _GitInfo) -> None:
    if keep:
        return
    if ctx.isolation == "worktree" and git_info.repo_root is not None:
        _worktree_remove(git_info.repo_root, ctx.worktree_root)
    else:
        shutil.rmtree(ctx.worktree_root, ignore_errors=True)
    shutil.rmtree(ctx.session_dir, ignore_errors=True)
    try:
        ctx.config_path.unlink(missing_ok=True)
    except OSError:
        pass


def _prepare_isolation(
    *,
    out_dir: Path,
    run_id: str,
    base_dir: Path,
    git_info: _GitInfo,
    allow_copy: bool,
    copy_skips: Sequence[Path] = (),
) -> tuple[Path, str, str]:
    """(worktree_root, isolation, isolation_note) или CompareError. Никакой записи в основную папку."""
    run_root = out_dir / RUNS_DIR / run_id
    run_root.mkdir(parents=True, exist_ok=False)
    if git_info.is_git:
        worktree = run_root / "worktree"
        _worktree_add(git_info.repo_root, worktree, git_info.base_sha or "")
        note = f"git worktree от {git_info.base_sha}: отдельная папка; сессия — в каталоге отчёта"
        return worktree, "worktree", note
    if not allow_copy:
        shutil.rmtree(run_root, ignore_errors=True)
        raise CompareError(
            "рабочая папка не git: изоляция копией требует явного --allow-copy "
            "(diff будет построчным через difflib, method=copy)"
        )
    worktree = run_root / "worktree"
    skips = [out_dir, *copy_skips]
    _copy_tree(base_dir, worktree, skips)
    note = "не-git: копия рабочей папки с явным --allow-copy; diff — difflib (method=copy); сессия — в каталоге отчёта"
    return worktree, "copy", note


def run_compare(
    cfg: Config,
    task_file: str | Path,
    profiles: Sequence[str],
    *,
    runs: int = 1,
    out: str | Path | None = None,
    keep: bool = False,
    allow_copy: bool = False,
    base_dir: str | Path | None = None,
    executor: Executor | None = None,
) -> dict[str, Any]:
    """Выполнить N прогонов на профиль и записать compare.json/compare.md.

    Провал одного прогона не отменяет остальные: он попадает в runs[] со status=failed.
    Возвращается отчёт; `winner` всегда null — выбор только через `pick_winner`.
    """
    ordered_profiles = _validate_profiles(cfg, profiles)
    if type(runs) is not int or runs < 1:
        raise CompareError("--runs: нужно целое положительное число")
    task_path, task_text, task_sha = _read_task(task_file)
    source = Path(base_dir if base_dir is not None else cfg.workspace.root).expanduser().resolve()
    if not source.is_dir():
        raise CompareError(f"рабочая папка не найдена: {source}")
    git_info = _git_info(source)
    if not git_info.is_git and not allow_copy:
        raise CompareError(
            "рабочая папка не git: без изоляции compare не запускается; "
            "явно добавьте --allow-copy (diff будет method=copy)"
        )
    out_dir = ensure_out_dir(out)
    (out_dir / RUNS_DIR).mkdir(parents=True, exist_ok=True)
    project_session_dir = Path(cfg.session.dir).expanduser().resolve()
    _event(out_dir, "compare.started", task_sha256=task_sha, base_sha=git_info.base_sha,
           profiles=list(ordered_profiles), runs=runs)

    execute = executor or (lambda ctx: _execute_subprocess(ctx, cfg.model_profiles[ctx.profile]))
    records: list[dict[str, Any]] = []
    repo_relative = Path(".")
    if git_info.is_git and git_info.repo_root is not None:
        try:
            repo_relative = source.relative_to(git_info.repo_root)
        except ValueError:
            repo_relative = Path(".")

    for profile_name in ordered_profiles:
        profile_cfg = cfg.model_profiles[profile_name]
        for index in range(1, runs + 1):
            run_id = _new_run_id(profile_name, index)
            run_root = out_dir / RUNS_DIR / run_id
            default_isolation = "worktree" if git_info.is_git else "copy"
            isolation = default_isolation
            isolation_note = ""
            worktree_root = run_root / "worktree"
            workdir = worktree_root / repo_relative if repo_relative != Path(".") else worktree_root
            session_base = run_root / "sessions"
            session_id = "cmp-" + uuid.uuid4().hex[:20]
            log_path = run_root / "run.log"
            config_path = run_root / "config.toml"
            started = time.monotonic()
            seconds = 0.0
            outcome = RunOutcome(exit_code=1, error="run не выполнен")
            ctx: RunContext | None = None

            def fallback_ctx() -> RunContext:
                return RunContext(
                    run_id=run_id, profile=profile_name, model=profile_cfg.model, workdir=workdir,
                    worktree_root=worktree_root, session_dir=session_base, session_id=session_id,
                    config_path=config_path, log_path=log_path, task=task_text, task_file=task_path,
                    out_dir=out_dir, base_sha=git_info.base_sha, isolation=isolation,
                    isolation_note=isolation_note, limits=cfg.limits,
                )

            try:
                worktree_root, isolation, isolation_note = _prepare_isolation(
                    out_dir=out_dir,
                    run_id=run_id,
                    base_dir=source,
                    git_info=git_info,
                    allow_copy=allow_copy,
                    copy_skips=[project_session_dir],
                )
                workdir = worktree_root / repo_relative if repo_relative != Path(".") else worktree_root
                session_base.mkdir(parents=True, exist_ok=True)
                ctx = RunContext(
                    run_id=run_id,
                    profile=profile_name,
                    model=profile_cfg.model,
                    workdir=workdir,
                    worktree_root=worktree_root,
                    session_dir=session_base,
                    session_id=session_id,
                    config_path=config_path,
                    log_path=log_path,
                    task=task_text,
                    task_file=task_path,
                    out_dir=out_dir,
                    base_sha=git_info.base_sha,
                    isolation=isolation,
                    isolation_note=isolation_note,
                    limits=cfg.limits,
                )
                started = time.monotonic()
                result = execute(ctx)
                if isinstance(result, RunOutcome):
                    outcome = result
                else:
                    code = int(result)
                    outcome = RunOutcome(exit_code=code, error=None if code == 0 else f"exit:{code}")
            except KeyboardInterrupt:
                _cleanup_run(ctx or fallback_ctx(), keep, git_info)
                raise
            except Exception as exc:  # noqa: BLE001 — один прогон не отменяет остальные
                detail = redact(str(exc))[:_MAX_ERROR_CHARS]
                outcome = RunOutcome(exit_code=1, error=f"{type(exc).__name__}: {detail}")
            finally:
                seconds = round(max(0.0, time.monotonic() - started), 3)
            if ctx is None:
                ctx = fallback_ctx()
            metrics = _session_metrics(session_base, ctx.session_id)
            if git_info.is_git:
                diff = _git_numstat(worktree_root, git_info.base_sha or "")
            else:
                diff = _diff_copy(source, worktree_root, [out_dir, project_session_dir])
            status = _STATUS_OK if outcome.exit_code == 0 and outcome.error is None else _STATUS_FAILED
            record = {
                "run_id": run_id,
                "profile": profile_name,
                "model": profile_cfg.model,
                "isolation": isolation,
                "isolation_note": isolation_note,
                "ephemeral": True,
                "status": status,
                "exit_code": outcome.exit_code,
                "steps": metrics["steps"],
                "seconds": seconds,
                "tool_calls": metrics["tool_calls"],
                "files": diff.files,
                "total_additions": diff.additions,
                "total_deletions": diff.deletions,
                "diff_method": diff.method,
                "session_id": metrics["session_id"],
                "error": outcome.error if status == _STATUS_FAILED else None,
            }
            records.append(record)
            _cleanup_run(ctx, keep, git_info)
            _event(out_dir, "compare.run.finished", run_id=run_id, profile=profile_name,
                   status=status, exit_code=outcome.exit_code, steps=metrics["steps"],
                   seconds=seconds, tool_calls=metrics["tool_calls"])

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "task_sha256": task_sha,
        "base_sha": git_info.base_sha,
        "runs": records,
        "winner": None,
    }
    _write_report(out_dir, report, keep=keep)
    return report


def pick_winner(out_dir: Path, run_id: str) -> dict[str, Any]:
    """Ручной выбор победителя: только явный run_id из отчёта, без ранжирования."""
    out_dir = Path(out_dir).resolve()
    path = out_dir / COMPARE_JSON
    if not path.is_file():
        raise CompareError(f"в {out_dir} нет {COMPARE_JSON}")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CompareError(f"не удалось прочитать {path}: {exc}") from None
    if not isinstance(report, dict):
        raise CompareError(f"{path}: ожидался JSON-объект")
    runs = report.get("runs")
    if not isinstance(runs, list):
        raise CompareError(f"{path}: нет списка runs")
    if not any(isinstance(run, dict) and run.get("run_id") == run_id for run in runs):
        known = ", ".join(str(run.get("run_id")) for run in runs if isinstance(run, dict))
        raise CompareError(f"run_id {run_id!r} нет в отчёте; прогоны: {known}")
    report["winner"] = run_id
    _write_report(out_dir, report)
    _event(out_dir, "compare.pick", run_id=run_id)
    return {
        "winner": run_id,
        "out": str(out_dir),
        "compare_json": str(path),
        "compare_md": str(out_dir / COMPARE_MD),
    }
