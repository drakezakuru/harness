"""Волна 5 «Файлы»: чтение всего хоста через fsview, копия задачи и ветка `roy/<job-id>`.

Правила (план МАСТЕР-РОЙ, решения 34/36/43/55/75):
- чтение — весь хост, кроме запрещённого: `/etc`, `/root`, секреты, `.env*`, `*.pem`,
  cookie/профили браузера, `.git` и история git. Проверки — `dontdo/guards/roy_files.py`,
  сам доступ — `services/fsview.py` (descriptor-relative, без следования ссылкам);
- правка — только в копии задачи, не в прод-репозитории;
- каждая задача получает ветку `roy/<job-id>` в отдельном git-worktree;
- diff копии считается от базового коммита, секретоподобный текст в ответе редактируется;
- удаление копии — отдельной операцией; автоматическое удаление через 7 дней делает воркер.

Git-операции выполняются в явно переданном репозитории. Модуль не ходит в сеть,
не делает push, не переключает и не удаляет ветки вне своей копии, не трогает прод.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dontdo.guards import roy_files as guard
from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import safe_relative_name
from dontdo.guards.secrets import REDACTED, redact_text
from swarmdeck.services.fsview import FsRoot, list_dir, open_download, read_preview
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard

HOST_ROOT_ID = "host"
HOST_ROOT_LABEL = "Хост"
ROOT_ENV = "SWARMDECK_ROY_FS_ROOT"
COPY_ROOT_ENV = "SWARMDECK_ROY_COPY_ROOT"
DEFAULT_COPY_ROOT = "/srv/work/roy-copies"
MAX_WRITE_BYTES = 2 * 1024 * 1024
MAX_DIFF_BYTES = 512 * 1024
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_META_DIR = ".roy-meta"
_GIT_TIMEOUT = 120


# ----------------------------------------------------------------------------------------------------------------------
# Чтение хоста через fsview
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HostView:
    """Корень чтения. В бою `path="/"`, в тестах — временный каталог."""

    path: str = "/"

    def __post_init__(self) -> None:
        raw = os.path.realpath(self.path)
        if raw != "/" and not os.path.isabs(raw):
            raise ValueError("корень должен быть абсолютным")
        object.__setattr__(self, "path", raw)

    @property
    def root(self) -> FsRoot:
        return FsRoot(HOST_ROOT_ID, HOST_ROOT_LABEL, self.path)

    def relative(self, absolute_path: str) -> str:
        normalized = guard.assert_roy_readable(absolute_path)
        if self.path == "/":
            return "" if normalized == "/" else normalized.lstrip("/")
        if normalized == self.path:
            return ""
        if not normalized.startswith(self.path.rstrip("/") + "/"):
            raise GuardViolation("B10", "путь вне корня чтения", code="forbidden")
        return normalized[len(self.path.rstrip("/")) + 1 :]

    def list(self, path: str = "/") -> dict[str, Any]:
        relative = self.relative(path)
        data = list_dir(self.root, relative, secret_predicate=guard.is_sensitive_name)
        visible = []
        for entry in data["entries"]:
            child = posixpath.join(self.path.rstrip("/") or "/", relative, entry["name"])
            if guard.is_forbidden_path(child):
                continue
            visible.append(entry)
        return {**data, "path": posixpath.join(self.path, relative) if relative else self.path, "entries": visible}

    def read(self, path: str) -> dict[str, Any]:
        relative = self.relative(path)
        if not relative:
            raise GuardViolation("B10", "нужен путь к файлу", code="validation_error")
        data = read_preview(self.root, relative, secret_predicate=guard.is_sensitive_name)
        data["path"] = posixpath.join(self.path, relative) if relative else self.path
        return data

    def open_download(self, path: str):
        relative = self.relative(path)
        if not relative:
            raise GuardViolation("B10", "нужен путь к файлу", code="validation_error")
        return open_download(self.root, relative, secret_predicate=guard.is_sensitive_name)


def host_view(root: str | None = None, *, env: dict[str, str] | None = None) -> HostView:
    """Корень чтения: явный аргумент, переменная окружения или `/`."""
    environment = os.environ if env is None else env
    return HostView(root or environment.get(ROOT_ENV, "/"))


def list_host(path: str = "/", *, root: str | None = None) -> dict[str, Any]:
    return host_view(root).list(path)


def read_host(path: str, *, root: str | None = None) -> dict[str, Any]:
    return host_view(root).read(path)


# ----------------------------------------------------------------------------------------------------------------------
# Git-копия задачи
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class JobCopy:
    job_id: str
    repo: str
    path: str
    branch: str
    base_ref: str
    base_sha: str
    created_at: datetime
    copy_root: str = DEFAULT_COPY_ROOT
    branch_prefix: str = "roy"

    @property
    def copy_path(self) -> Path:
        return Path(self.path)

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "repo": self.repo,
            "path": self.path,
            "branch": self.branch,
            "branch_prefix": self.branch_prefix,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "created_at": self.created_at.isoformat(),
            "copy_root": self.copy_root,
        }


def _error(code: ErrorCode, message: str | None = None) -> SwarmError:
    return SwarmError(code, message)


class DirtyTreeError(SwarmError):
    """Мерж отклонён: в рабочем дереве есть незакоммиченные или чужие файлы."""

    status = "failed"
    reason = "dirty_tree"

    def __init__(self, message: str = "рабочее дерево грязное: слияние запрещено (dirty_tree)") -> None:
        super().__init__(ErrorCode.state_conflict, message)

    def as_result(self, *, job_id: str | None = None) -> dict[str, Any]:
        result: dict[str, Any] = {"status": self.status, "outcome": "failed", "reason": self.reason}
        if job_id is not None:
            result["job_id"] = job_id
        return result


def _git(
    cwd: str | os.PathLike[str],
    args: Sequence[str],
    *,
    check: bool = True,
    timeout: int = _GIT_TIMEOUT,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """git без shell, без интерактивных запросов и без необязательных блокировок."""
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "LC_ALL": "C.UTF-8",
    }
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            input=input_text,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _error(ErrorCode.dependency_unavailable, "git недоступен") from exc
    if check and result.returncode != 0:
        raise _error(ErrorCode.state_conflict, "git-операция не выполнена")
    return result


def git_run(cwd: str | os.PathLike[str], args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Публичная обёртка для integrator: тот же git без shell."""
    return _git(cwd, args, **kwargs)


def validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id) or ".." in job_id:
        raise _error(ErrorCode.validation_error, "некорректный идентификатор задачи")
    return job_id


def branch_name(job_id: str, prefix: str = "roy") -> str:
    """Имя ветки задачи. По умолчанию `roy/<id>` — исторический контракт репозитория.

    Для контура, где требуется `job/<id>`, передайте `prefix="job"` (или
    `SWARMDECK_ROY_BRANCH_PREFIX=job`); префикс хранится в метаданных копии.
    """
    if (
        not isinstance(prefix, str)
        or not prefix
        or prefix.startswith(".")
        or "/" in prefix
        or ".." in prefix
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", prefix)
    ):
        raise _error(ErrorCode.validation_error, "некорректный префикс ветки")
    return f"{prefix}/{validate_job_id(job_id)}"


def branch_prefix_default() -> str:
    """Префикс ветки задач: env `SWARMDECK_ROY_BRANCH_PREFIX`, иначе `roy`."""
    value = os.environ.get("SWARMDECK_ROY_BRANCH_PREFIX", "roy").strip()
    return value or "roy"


def _repo_root(repo: str | os.PathLike[str]) -> str:
    path = os.path.realpath(str(repo))
    if not os.path.isdir(path):
        raise _error(ErrorCode.not_found, "репозиторий не найден")
    result = _git(path, ["rev-parse", "--show-toplevel"], check=False)
    if result.returncode != 0 or os.path.realpath(result.stdout.strip()) != path:
        raise _error(ErrorCode.validation_error, "нужен корень git-репозитория")
    return path


def _copy_root(copy_root: str | os.PathLike[str] | None) -> str:
    raw = str(copy_root or os.environ.get(COPY_ROOT_ENV) or DEFAULT_COPY_ROOT)
    if not os.path.isabs(raw):
        raise _error(ErrorCode.validation_error, "корень копий должен быть абсолютным")
    path = os.path.realpath(raw)
    forbidden = any(path == prefix or path.startswith(prefix + "/") for prefix in guard.FORBIDDEN_PREFIXES)
    if path == "/" or forbidden or guard.is_browser_secret(path):
        raise _error(ErrorCode.validation_error, "недопустимый корень копий")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _meta_path(copy_root: str, job_id: str) -> str:
    return os.path.join(copy_root, _META_DIR, f"{job_id}.json")


def _write_meta(copy_root: str, copy: JobCopy) -> None:
    directory = os.path.join(copy_root, _META_DIR)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".roy-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(copy.as_dict(), handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, _meta_path(copy_root, copy.job_id))
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _read_meta(copy_root: str, job_id: str) -> JobCopy:
    path = _meta_path(copy_root, job_id)
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return JobCopy(
            job_id=str(payload["job_id"]),
            repo=str(payload["repo"]),
            path=str(payload["path"]),
            branch=str(payload["branch"]),
            base_ref=str(payload["base_ref"]),
            base_sha=str(payload["base_sha"]),
            created_at=datetime.fromisoformat(str(payload["created_at"])),
            copy_root=str(payload.get("copy_root") or os.path.dirname(os.path.dirname(path))),
            branch_prefix=str(payload.get("branch_prefix") or str(payload["branch"]).split("/", 1)[0] or "roy"),
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _error(ErrorCode.not_found, "копия задачи не найдена") from exc


def _branch_head(repository: str, branch: str) -> str | None:
    result = _git(repository, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _reopen_existing(copy: JobCopy) -> JobCopy:
    """Повторный запуск: проверяем и возвращаем ту же копию, ничего не пересоздавая."""
    _validate_copy(copy)
    _write_meta(copy.copy_root, copy)
    return copy


def prepare_job_copy(
    repo: str | os.PathLike[str],
    job_id: str,
    *,
    base_ref: str = "HEAD",
    copy_root: str | os.PathLike[str] | None = None,
    branch_prefix: str | None = None,
) -> JobCopy:
    """Создаёт worktree с веткой задачи от `base_ref`. Прод не меняется.

    Повторный вызов идемпотентен: если копия и ветка уже есть и совпадают с
    репозиторием/задачей, возвращается существующая копия без потери её правок.
    Имя ветки по умолчанию `roy/<job-id>` (контракт репозитория); `branch_prefix="job"`
    даёт требуемый в задании `job/<job_id>`.
    """
    job = validate_job_id(job_id)
    repository = _repo_root(repo)
    prefix = branch_prefix if branch_prefix is not None else branch_prefix_default()
    branch = branch_name(job, prefix)
    if not isinstance(base_ref, str) or not base_ref or base_ref.startswith("-"):
        raise _error(ErrorCode.validation_error, "некорректная базовая ветка")
    root = _copy_root(copy_root)
    target = os.path.join(root, job)

    if target == repository or target.startswith(repository.rstrip("/") + "/"):
        raise _error(ErrorCode.validation_error, "копия не может лежать внутри рабочего репозитория")

    base = _git(repository, ["rev-parse", "--verify", f"{base_ref}^{{commit}}"], check=False)
    if base.returncode != 0:
        raise _error(ErrorCode.validation_error, "базовая ветка не найдена")
    base_sha = base.stdout.strip()

    if os.path.exists(target):
        try:
            existing = _read_meta(root, job)
        except SwarmError:
            existing = None
        if existing is not None:
            if (
                existing.repo == repository
                and os.path.realpath(existing.path) == os.path.realpath(target)
                and existing.branch == branch
            ):
                return _reopen_existing(existing)
            raise _error(ErrorCode.state_conflict, "копия задачи занята другой веткой или репозиторием")
        head = _git(target, ["rev-parse", "--abbrev-ref", "HEAD"], check=False)
        if head.returncode == 0 and head.stdout.strip() == branch:
            copy = JobCopy(
                job_id=job,
                repo=repository,
                path=os.path.realpath(target),
                branch=branch,
                base_ref=base_ref,
                base_sha=base_sha,
                created_at=datetime.now(UTC),
                copy_root=root,
                branch_prefix=prefix,
            )
            return _reopen_existing(copy)
        raise _error(ErrorCode.state_conflict, "копия задачи уже существует")

    if _branch_head(repository, branch) is not None:
        # Ветка уцелела после сбоя/ручного удаления каталога — поднимаем её обратно.
        # База diff — точка расхождения с base_ref, даже если base_ref уже ушёл вперёд.
        merged = _git(repository, ["merge-base", base_sha, branch], check=False)
        if merged.returncode == 0 and merged.stdout.strip():
            base_sha = merged.stdout.strip()
        created = _git(repository, ["worktree", "add", target, branch], check=False)
        if created.returncode != 0:
            raise _error(ErrorCode.state_conflict, "не удалось вернуть копию задачи")
    else:
        created = _git(repository, ["worktree", "add", "-b", branch, target, base_sha], check=False)
        if created.returncode != 0:
            raise _error(ErrorCode.state_conflict, "не удалось создать копию задачи")
    copy = JobCopy(
        job_id=job,
        repo=repository,
        path=os.path.realpath(target),
        branch=branch,
        base_ref=base_ref,
        base_sha=base_sha,
        created_at=datetime.now(UTC),
        copy_root=root,
        branch_prefix=prefix,
    )
    _write_meta(root, copy)
    return copy


def open_job_copy(
    repo: str | os.PathLike[str] | None = None,
    job_id: str | None = None,
    *,
    copy_root: str | os.PathLike[str] | None = None,
) -> JobCopy:
    root = _copy_root(copy_root)
    if job_id is None:
        raise _error(ErrorCode.validation_error)
    copy = _read_meta(root, validate_job_id(job_id))
    if repo is not None and os.path.realpath(str(repo)) != copy.repo:
        raise _error(ErrorCode.validation_error, "копия принадлежит другому репозиторию")
    _validate_copy(copy)
    return copy


def _untracked(copy: JobCopy) -> list[str]:
    result = _git(copy.path, ["ls-files", "--others", "--exclude-standard", "-z"], check=False)
    if result.returncode != 0:
        return []
    return [item for item in result.stdout.split("\x00") if item]


def _validate_copy(copy: JobCopy) -> None:
    """Защита от подменённого JobCopy: копия обязана лежать под своим корнем и быть worktree."""
    job = validate_job_id(copy.job_id)
    if copy.branch != branch_name(job, copy.branch_prefix):
        raise _error(ErrorCode.validation_error, "ветка не соответствует задаче")
    root = os.path.realpath(copy.copy_root)
    path = os.path.realpath(copy.path)
    if path == root or not path.startswith(root.rstrip("/") + "/"):
        raise _error(ErrorCode.forbidden, "копия вне разрешённого корня")
    if not os.path.isdir(path):
        raise _error(ErrorCode.not_found, "каталог копии отсутствует")
    check = _git(path, ["rev-parse", "--show-toplevel"], check=False)
    if check.returncode != 0 or os.path.realpath(check.stdout.strip()) != path:
        raise _error(ErrorCode.validation_error, "каталог не является копией задачи")


def _changed_files(copy: JobCopy) -> list[dict[str, str]]:
    result = _git(copy.path, ["diff", "--name-status", "--no-renames", copy.base_sha, "--"], check=False)
    if result.returncode != 0:
        raise _error(ErrorCode.dependency_unavailable, "git diff недоступен")
    files = []
    seen = set()
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            files.append({"status": parts[0], "path": parts[1]})
            seen.add(parts[1])
    for path in _untracked(copy):
        if path not in seen:
            files.append({"status": "A", "path": path})
    return files


def job_copy_diff(copy: JobCopy, *, max_bytes: int = MAX_DIFF_BYTES) -> dict[str, Any]:
    """Diff рабочей копии от базового коммита; секретоподобный текст редактируется."""
    _validate_copy(copy)
    files = _changed_files(copy)
    result = _git(
        copy.path,
        ["diff", "--no-ext-diff", "--no-color", "--src-prefix=a/", "--dst-prefix=b/", copy.base_sha, "--"],
        check=False,
    )
    if result.returncode != 0:
        raise _error(ErrorCode.dependency_unavailable, "git diff недоступен")
    chunks = [result.stdout]
    for relative in _untracked(copy):
        absolute = os.path.join(copy.path, relative)
        if os.path.islink(absolute) or not os.path.isfile(absolute):
            continue
        extra = _git(
            copy.path,
            ["diff", "--no-index", "--no-color", "--", "/dev/null", relative],
            check=False,
        )
        if extra.stdout:
            chunks.append(extra.stdout)
    raw = "".join(chunks)
    truncated = len(raw) > max_bytes
    text = raw[:max_bytes]
    text, kinds = redact_text(text)
    return {
        "job_id": copy.job_id,
        "branch": copy.branch,
        "base_sha": copy.base_sha,
        "files": files,
        "diff": text,
        "diff_stat": job_copy_diff_stat(copy),
        "truncated": truncated,
        "redacted": bool(kinds),
        "redacted_kinds": sorted(set(kinds)),
    }


def job_copy_status(copy: JobCopy) -> dict[str, Any]:
    _validate_copy(copy)
    result = _git(copy.path, ["status", "--porcelain=v1", "--untracked-files=all"], check=False)
    if result.returncode != 0:
        raise _error(ErrorCode.dependency_unavailable, "git status недоступен")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    return {
        "job_id": copy.job_id,
        "branch": copy.branch,
        "dirty": bool(lines),
        "changed": _changed_files(copy),
        "untracked": [line[3:] for line in lines if line.startswith("?? ")],
    }


def _count_untracked_lines(path: str) -> tuple[int, bool]:
    """Возвращает (число строк, двоичный ли файл) для untracked-файла без следования ссылкам."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            return 0, False
        if info.st_size > MAX_DIFF_BYTES:
            return 0, True
        data = Path(path).read_bytes()
    except OSError:
        return 0, False
    if b"\x00" in data:
        return 0, True
    return (data.count(b"\n") + (0 if data.endswith(b"\n") else 1)) if data else 0, False


def job_copy_diff_stat(copy: JobCopy) -> dict[str, Any]:
    """Машиночитаемая статистика diff копии от базового коммита (для result задачи)."""
    _validate_copy(copy)
    result = _git(copy.path, ["diff", "--numstat", "--no-renames", copy.base_sha, "--"], check=False)
    if result.returncode != 0:
        raise _error(ErrorCode.dependency_unavailable, "git diff недоступен")
    insertions = 0
    deletions = 0
    files: list[str] = []
    binary: list[str] = []
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, removed, path = parts
        files.append(path)
        if added == "-" or removed == "-":
            binary.append(path)
            continue
        insertions += int(added or 0)
        deletions += int(removed or 0)
    seen = set(files)
    for path in _untracked(copy):
        if path in seen:
            continue
        files.append(path)
        seen.add(path)
        lines, is_binary = _count_untracked_lines(os.path.join(copy.path, path))
        if is_binary:
            binary.append(path)
        insertions += lines
    files.sort()
    binary.sort()
    summary = f"{len(files)} files changed, {insertions} insertions(+), {deletions} deletions(-)"
    if binary:
        summary += f", {len(binary)} binary"
    return {
        "files_changed": len(files),
        "insertions": insertions,
        "deletions": deletions,
        "files": files,
        "binary": binary,
        "stat": summary,
    }


def job_copy_result(
    copy: JobCopy,
    *,
    outcome: str = "completed",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Результат задачи для `POST /api/roy/jobs/{id}/complete`: branch + diff_stat."""
    _validate_copy(copy)
    return {
        **(extra or {}),
        "job_id": copy.job_id,
        "outcome": outcome,
        "branch": copy.branch,
        "base_sha": copy.base_sha,
        "diff_stat": job_copy_diff_stat(copy),
    }


def dirty_tree_result(job_id: str | None = None, branch: str | None = None) -> dict[str, Any]:
    """Готовый result для провалившейся задачи: failed + dirty_tree."""
    result = DirtyTreeError().as_result(job_id=job_id)
    if branch is not None:
        result["branch"] = branch
    return result


def _target_status(target: JobCopy | str | os.PathLike[str]) -> tuple[str, bool, dict[str, Any]]:
    if isinstance(target, JobCopy):
        status = job_copy_status(target)
        return target.path, status["dirty"], {"branch": target.branch, "untracked": status["untracked"]}
    path = _repo_root(target)
    result = _git(path, ["status", "--porcelain=v1", "--untracked-files=all"], check=False)
    if result.returncode != 0:
        raise _error(ErrorCode.dependency_unavailable, "git status недоступен")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    untracked = [line[3:] for line in lines if line.startswith("?? ")]
    return path, bool(lines), {"untracked": untracked}


def merge_precheck(target: JobCopy | str | os.PathLike[str]) -> dict[str, Any]:
    """Проверка перед мержем: ok либо failed/dirty_tree. Ничего не меняет."""
    _path, dirty, extra = _target_status(target)
    if dirty:
        return {**DirtyTreeError().as_result(), **extra}
    return {"status": "ok", "outcome": "clean", "reason": None, **extra}


def require_clean_for_merge(target: JobCopy | str | os.PathLike[str]) -> dict[str, Any]:
    """Как `merge_precheck`, но грязное дерево — исключение `DirtyTreeError`."""
    result = merge_precheck(target)
    if result["status"] != "ok":
        error = DirtyTreeError()
        error.precheck = result
        raise error
    return result


def _open_dir_fd(path: str) -> int:
    flags = getattr(os, "O_PATH", None)
    if flags is None:
        raise _error(ErrorCode.dependency_unavailable)
    try:
        fd = os.open(path, flags | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise _error(ErrorCode.dependency_unavailable) from exc
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        raise _error(ErrorCode.dependency_unavailable)
    return fd


def _open_parent_create(root_fd: int, parts: list[str]) -> tuple[int, str]:
    """Как `open_parent_at`, но создаёт отсутствующие каталоги (без следования ссылкам)."""
    current = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(
                    part,
                    getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=current,
                )
            except FileNotFoundError:
                os.mkdir(part, 0o755, dir_fd=current)
                next_fd = os.open(
                    part,
                    getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=current,
                )
            except OSError as exc:
                raise GuardViolation("B10", "путь выходит за копию задачи", code="forbidden") from exc
            opened = os.fstat(next_fd)
            if not stat.S_ISDIR(opened.st_mode):
                os.close(next_fd)
                raise GuardViolation("B10", "путь выходит за копию задачи", code="forbidden")
            os.close(current)
            current = next_fd
        return current, parts[-1]
    except BaseException:
        os.close(current)
        raise


def write_copy_file(copy: JobCopy, relative_name: str, content: str | bytes) -> dict[str, Any]:
    """Пишет файл внутри копии; секретные имена, `.git` и выход за копию запрещены."""
    _validate_copy(copy)
    try:
        safe_name = safe_relative_name(relative_name)
        guard.assert_roy_editable(safe_name)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    data = content.encode("utf-8") if isinstance(content, str) else content
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_WRITE_BYTES:
        raise _error(ErrorCode.payload_too_large)
    root_fd = _open_dir_fd(copy.path)
    try:
        parent_fd, basename = _open_parent_create(root_fd, safe_name.split("/"))
        try:
            fd = os.open(
                basename,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o644,
                dir_fd=parent_fd,
            )
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise GuardViolation("B10", "не удалось записать файл", code="forbidden") from exc
        finally:
            os.close(parent_fd)
    finally:
        os.close(root_fd)
    target = os.path.join(copy.path, safe_name)
    return {"path": safe_name, "bytes": len(data), "written": True, "absolute_path": target}


def commit_job_copy(copy: JobCopy, message: str) -> str:
    """Коммит всех правок копии. Возвращает SHA; при отсутствии правок — текущий HEAD."""
    _validate_copy(copy)
    if not isinstance(message, str) or not message.strip() or len(message) > 2000:
        raise _error(ErrorCode.validation_error)
    status = _git(copy.path, ["status", "--porcelain=v1"], check=False)
    if status.returncode != 0:
        raise _error(ErrorCode.dependency_unavailable)
    if not status.stdout.strip():
        return _git(copy.path, ["rev-parse", "HEAD"]).stdout.strip()
    _git(copy.path, ["add", "-A"])
    result = _git(
        copy.path,
        [
            "-c", "user.name=roy",
            "-c", "user.email=roy@localhost",
            "commit", "--no-gpg-sign", "-m", message.strip(),
        ],
        check=False,
    )
    if result.returncode != 0:
        raise _error(ErrorCode.state_conflict, "не удалось закоммитить правки")
    return _git(copy.path, ["rev-parse", "HEAD"]).stdout.strip()


def remove_job_copy(
    copy: JobCopy,
    *,
    copy_root: str | os.PathLike[str] | None = None,
    delete_branch: bool = True,
) -> None:
    """Удаляет worktree и (по умолчанию) ветку задачи. Прод-ветку не трогает."""
    _validate_copy(copy)
    root = _copy_root(copy_root or copy.copy_root)
    if copy.branch in {"main", "master"}:
        raise _error(ErrorCode.forbidden, "прод-ветку удалять нельзя")
    result = _git(copy.repo, ["worktree", "remove", "--force", copy.path], check=False)
    if result.returncode != 0 and os.path.exists(copy.path):
        # worktree уже мог быть удалён вручную; не оставляем мусор вне репозитория
        shutil.rmtree(copy.path, ignore_errors=False)
    _git(copy.repo, ["worktree", "prune"], check=False)
    if delete_branch:
        _git(copy.repo, ["branch", "-D", copy.branch], check=False)
    meta = _meta_path(root, copy.job_id)
    try:
        os.unlink(meta)
    except FileNotFoundError:
        pass


def redact_diff_text(text: str) -> str:
    redacted, _kinds = redact_text(text)
    return redacted if redacted else REDACTED


def utc_now() -> datetime:
    return datetime.now(UTC)


def temporary_job_id() -> str:
    return uuid.uuid4().hex[:32]