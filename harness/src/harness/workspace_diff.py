"""S136-04: что успел изменить запуск — `git diff` рабочей папки в артефакт сессии при фатальной остановке.

SWE-agent на выходе без submit делает автосабмит (`git add -A` + `git diff --cached`). Здесь индекс
не трогается: изменения отслеживаемых файлов даёт `git diff HEAD`, а новые (untracked) файлы —
по одному `git diff --no-index /dev/null <файл>`. Рабочая папка не в git-репозитории — честная
пометка, что диффа нет; git не ответил или не уложился — тоже пометка, а не пустой «успешный» дифф.

Текст артефакта проходит редакцию секретов (`Session.save_artifact`); файлы секретных путей и
символические ссылки в дифф не включаются. Каждый вызов git ограничен по времени и убивается
группой процессов (`harness.execution.run_bounded`, S136-06). Никаких лимитов размера (A20):
если новые файлы не уместились в бюджет сбора, это сказано в самом артефакте.
"""

from __future__ import annotations

import os
import stat
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from harness.execution import run_bounded
from harness.secret_paths import is_secret_read_denied

if TYPE_CHECKING:
    from harness.session import Session

GIT_TIMEOUT_S = 10.0
# Сбор диффа не должен надолго задерживать отчёт: новые файлы сверх бюджета перечисляются по именам.
MAX_NEW_FILE_SECTIONS = 200
NEW_FILES_BUDGET_S = 20.0
# Внешние diff-драйверы и textconv из конфига репозитория не запускаются: артефакт детерминирован.
DIFF_FLAGS = ("--no-color", "--no-ext-diff", "--no-textconv")

COLLECTED = "collected"
EMPTY = "empty"
NOT_A_GIT_REPO = "not_a_git_repo"
FAILED = "failed"

Runner = Callable[..., subprocess.CompletedProcess]
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE",
                 "GIT_COMMON_DIR", "GIT_ALTERNATE_OBJECT_DIRECTORIES")


@dataclass(frozen=True)
class DiffArtifact:
    """Итог сбора. `path` — относительно каталога сессии (`artifacts/<файл>`), только для `collected`."""

    status: str
    path: str = ""
    reason: str = ""
    changed: int = 0      # отслеживаемые файлы с изменениями относительно HEAD
    new_files: int = 0    # новые (untracked, не игнорируемые) файлы
    new_included: int = 0  # из них вошли в дифф с содержимым
    skipped: int = 0      # не включены: секретный путь, ссылка, не обычный файл

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "path": self.path, "reason": self.reason, "changed": self.changed,
                "new_files": self.new_files, "new_included": self.new_included, "skipped": self.skipped}

    @property
    def note(self) -> str:
        """Строка для отчёта: где дифф лежит или почему его нет."""
        if self.status == COLLECTED:
            tail = f", новых {self.new_files}" if self.new_files else ""
            if self.new_files and self.new_included < self.new_files:
                tail += f" (с содержимым {self.new_included}, остальные — только имена)"
            return f"Дифф рабочей папки: {self.path} (изменено {self.changed}{tail})."
        if self.status == EMPTY:
            return "Дифф рабочей папки пуст: изменений относительно HEAD нет."
        if self.status == NOT_A_GIT_REPO:
            return "Дифф рабочей папки не собран: рабочая папка не в git-репозитории."
        return f"Дифф рабочей папки не собран: git не ответил ({self.reason})."


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_ENV_DROP}
    env["GIT_OPTIONAL_LOCKS"] = "0"  # не обновлять индекс попутно
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(root: Path | str, *args: str, timeout: float = GIT_TIMEOUT_S) -> subprocess.CompletedProcess:
    return run_bounded(["git", "-c", "core.quotePath=false", "-C", os.fspath(root), *args],
                       timeout=timeout, env=_git_env())


def _reason(exc: BaseException) -> str:
    return "timeout" if isinstance(exc, subprocess.TimeoutExpired) else exc.__class__.__name__


def collect_workspace_diff(workspace: Path | str, session: Session, *, reason: str = "",
                           runner: Runner | None = None, timeout_s: float = GIT_TIMEOUT_S,
                           budget_s: float = NEW_FILES_BUDGET_S, max_new_sections: int = MAX_NEW_FILE_SECTIONS,
                           clock: Callable[[], float] = time.monotonic) -> DiffArtifact:
    """Собрать дифф рабочей папки в артефакт сессии. Никогда не бросает: любой сбой — `DiffArtifact(FAILED)`.

    ``reason`` — причина остановки запуска, попадает в шапку артефакта. ``runner`` — заменяемый
    вызов git вида ``runner(root, *args, timeout=…) -> CompletedProcess`` (как в ``execution_base``).
    """
    try:
        return _collect(Path(workspace), session, reason, runner or _git, timeout_s, budget_s, max_new_sections, clock)
    except (OSError, subprocess.SubprocessError) as exc:
        return DiffArtifact(FAILED, reason=_reason(exc))
    except Exception as exc:  # noqa: BLE001 — сбой сбора диффа не должен ломать отчёт об остановке
        return DiffArtifact(FAILED, reason=exc.__class__.__name__)


def _collect(workspace: Path, session: Session, reason: str, run: Runner, timeout_s: float, budget_s: float,
             max_new_sections: int, clock: Callable[[], float]) -> DiffArtifact:
    def git(*args: str) -> subprocess.CompletedProcess:
        return run(str(workspace), *args, timeout=timeout_s)

    def failed(step: str, done: subprocess.CompletedProcess) -> DiffArtifact:
        return DiffArtifact(FAILED, reason=f"{step}_exit_{done.returncode}")

    inside = git("rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return DiffArtifact(NOT_A_GIT_REPO)
    head = git("rev-parse", "--verify", "--quiet", "HEAD")
    head_sha = head.stdout.strip() if head.returncode == 0 and head.stdout.strip() else ""
    if head_sha:
        tracked = git("diff", *DIFF_FLAGS, "--name-status", "HEAD", "--", ".")
        patch = git("diff", *DIFF_FLAGS, "HEAD", "--", ".")
    else:
        # Без коммитов HEAD нет: индекс сравнивается с пустым деревом, рабочая папка — с индексом.
        tracked = git("diff", *DIFF_FLAGS, "--cached", "--name-status", "--", ".")
        staged = git("diff", *DIFF_FLAGS, "--cached", "--", ".")
        unstaged = git("diff", *DIFF_FLAGS, "--", ".")
        if unstaged.returncode != 0:
            return failed("git_diff", unstaged)
        patch = subprocess.CompletedProcess(staged.args, staged.returncode, staged.stdout + unstaged.stdout, staged.stderr)
    if tracked.returncode != 0:
        return failed("git_diff", tracked)
    if patch.returncode != 0:
        return failed("git_diff", patch)
    changed = sum(1 for line in tracked.stdout.splitlines() if line.strip())

    listed = git("ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    if listed.returncode != 0:
        return failed("git_ls_files", listed)
    untracked = sorted(item for item in listed.stdout.split("\0") if item)

    sections: list[str] = []
    skipped: list[str] = []
    rest: list[str] = []
    included = 0
    started = clock()
    for rel in untracked:
        if is_secret_read_denied(rel) or not _is_plain_file(workspace / rel):
            skipped.append(rel)
            continue
        if included >= max_new_sections or clock() - started > budget_s:
            rest.append(rel)
            continue
        piece = git("diff", *DIFF_FLAGS, "--no-index", "--", os.devnull, rel)
        if piece.returncode not in (0, 1):
            return failed("git_diff_no_index", piece)
        included += 1
        if piece.stdout:
            sections.append(piece.stdout if piece.stdout.endswith("\n") else piece.stdout + "\n")

    if not patch.stdout.strip() and not untracked:
        return DiffArtifact(EMPTY)
    text = _render(reason, head_sha, changed, len(untracked), included, skipped, rest, patch.stdout, sections)
    path = session.save_artifact("workspace-diff", text, suffix=".patch")
    return DiffArtifact(COLLECTED, path=session.artifact_ref(path), changed=changed, new_files=len(untracked),
                        new_included=included, skipped=len(skipped))


def _is_plain_file(path: Path) -> bool:
    """Обычный файл (не ссылка, не каталог, не устройство): дифф не читает ничего вне рабочей папки."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _render(reason: str, head_sha: str, changed: int, new_files: int, included: int, skipped: list[str],
            rest: list[str], tracked_patch: str, sections: list[str]) -> str:
    lines = [
        "# workspace diff (S136-04): собран при остановке без finish" + (f" — {reason}" if reason else ""),
        "# изменения относительно HEAD (включая всё незакоммиченное до запуска); индекс не менялся",
        f"# HEAD: {head_sha or 'нет коммитов'}",
        f"# изменено отслеживаемых: {changed}; новых файлов: {new_files}"
        + (f" (с содержимым {included})" if included < new_files else ""),
    ]
    if skipped:
        lines.append("# не включены (секретный путь или не обычный файл): " + ", ".join(skipped))
    if rest:
        lines.append(f"# только имена (предел сбора {included} файлов с содержимым): " + ", ".join(rest))
    body = tracked_patch if tracked_patch.endswith("\n") or not tracked_patch else tracked_patch + "\n"
    return "\n".join(lines) + "\n" + body + "".join(sections)
