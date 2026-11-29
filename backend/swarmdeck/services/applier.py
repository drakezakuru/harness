"""applier: механически применяет патч из REPORT.md в отдельную git-ветку.

Роль отделена от автора отчёта (решение владельца 2026-10-19, P37): приём отчёта —
это не разрешение на прод. Applier умеет только:

- достать unified diff из fenced-блоков ` ```diff ` / ` ```patch ` отчёта;
- проверить пути и секреты тем же стражем, что и предложение патча;
- создать ветку от указанной базы, наложить diff через `git apply --index` и зафиксировать
  его локальным коммитом (без hooks и GPG) — изменения не остаются «висеть» в индексе.

Запрещено: `push`, `merge`, `deploy`, чтение секретов и запись в `/srv/swarmdeck/app`.
Для проверки импорта перед рестартом — `import_preflight` / `guarded_restart` и
`deploy/import-preflight.sh` (точка подключения — `deploy/update-server.sh` и
`deploy/swarmdeck.service`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from dontdo.guards.base import GuardViolation
from dontdo.guards.patches import assert_patch_allowed
from dontdo.guards.secrets import redact_text
from swarmdeck.services import patch_check

ROLE = "applier"
# Только механика: чтение отчёта, ветка, наложение и прогон проверок в песочнице.
# Нет tools./browser./feeds./deploy/секретов — applier не ходит в сеть и не трогает прод.
ROLE_CAPABILITIES = frozenset(
    {"task.control", "artifact.read", "artifact.write", "journal.read", "llm.free", "sandbox.exec"}
)
SUBROLES: frozenset[str] = frozenset()
DEFAULT_MODEL = "deepseek-v4.1-flash"

MAX_REPORT_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_CHARS = 2000
MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")
# Applier работает только с копией: прод-дерево и его секреты вне его прав (граница B10).
FORBIDDEN_REPO_ROOTS: tuple[str, ...] = ("/srv/swarmdeck",)
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*([^\s`]*)")


class ApplierError(Exception):
    """Ожидаемый отказ applier: код + безопасное (без секретов) описание."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class PatchBlock:
    index: int
    text: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class ApplyResult:
    branch: str
    base_ref: str
    base_sha: str
    commit_sha: str
    files: tuple[str, ...]
    blocks: int
    bytes: int

    def as_dict(self) -> dict[str, object]:
        return {
            "branch": self.branch,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "commit_sha": self.commit_sha,
            "files": list(self.files),
            "blocks": self.blocks,
            "bytes": self.bytes,
        }


@dataclass(frozen=True)
class ImportCheck:
    ok: bool
    module: str
    exit_code: int | None
    detail: str
    timed_out: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "module": self.module,
            "exit_code": self.exit_code,
            "detail": self.detail,
            "timed_out": self.timed_out,
        }


@dataclass(frozen=True)
class RestartResult:
    restarted: bool
    check: ImportCheck

    def as_dict(self) -> dict[str, object]:
        return {"restarted": self.restarted, "check": self.check.as_dict()}


def _redact(text: str) -> str:
    safe, _kinds = redact_text(text)
    return safe.strip()[-MAX_OUTPUT_CHARS:]


def _fenced_blocks(report: str) -> tuple[tuple[int, str], ...]:
    """Все fenced-блоки отчёта с меткой `diff`/`patch` (без учёта регистра)."""
    lines = report.splitlines(keepends=True)
    blocks: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        match = _FENCE_RE.match(lines[i])
        if match is None:
            i += 1
            continue
        fence, info = match.group(1), match.group(2).lower()
        body: list[str] = []
        i += 1
        while i < len(lines) and not lines[i].lstrip().startswith(fence):
            body.append(lines[i])
            i += 1
        i += 1  # закрывающая рамка (если её нет — блок до конца отчёта)
        if info == "diff" or info == "patch" or info.startswith(("diff-", "patch-")):
            blocks.append((len(blocks), "".join(body)))
    return tuple(blocks)


def extract_patch_blocks(report: str) -> tuple[PatchBlock, ...]:
    """Достаёт и проверяет diff-блоки; отказ, если блоков нет или путь/секрет недопустим."""
    if not isinstance(report, str):
        raise ApplierError("invalid_report", "отчёт должен быть текстом")
    if len(report.encode("utf-8", errors="replace")) > MAX_REPORT_BYTES:
        raise ApplierError("report_too_large", "отчёт больше 2 МиБ")
    raw = _fenced_blocks(report)
    if not raw:
        raise ApplierError("no_patch", "в отчёте нет блока ```diff или ```patch")
    result: list[PatchBlock] = []
    for index, text in raw:
        if not text.strip():
            continue
        if "\x00" in text or "GIT binary patch" in text or text.startswith("Binary files "):
            raise ApplierError("unsafe_patch", "бинарный diff не поддерживается")
        paths = _diff_paths(text)
        try:
            assert_patch_allowed(text, paths)
        except GuardViolation as violation:
            raise ApplierError("unsafe_patch", _redact(violation.message)) from violation
        result.append(PatchBlock(index=index, text=text, files=paths))
    if not result:
        raise ApplierError("no_patch", "в отчёте нет непустого diff-блока")
    return tuple(result)


def _diff_paths(diff: str) -> tuple[str, ...]:
    """Пути обеих сторон diff: то, что реально увидит git apply, а не только заголовок `+++`."""
    paths: set[str] = set()
    for item in patch_check.parse_files(diff):
        for path in (item.old_path, item.new_path):
            if path and path != "/dev/null":
                paths.add(path)
    if not paths:
        raise ApplierError("no_patch", "в diff нет файлов")
    return tuple(sorted(paths))


def _git_env() -> dict[str, str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    env.pop("GIT_ASKPASS", None)
    return env


def _git(
    repo: Path, args: list[str], *, input_text: str | None = None, timeout: float = 60.0
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=repo,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_git_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ApplierError("git_failed", f"git не запустился: {type(exc).__name__}") from exc


def _repo_root(repo: str | os.PathLike[str]) -> Path:
    path = Path(repo).expanduser()
    if not path.is_dir():
        raise ApplierError("not_found", "репозиторий не найден")
    real = path.resolve()
    for forbidden in FORBIDDEN_REPO_ROOTS:
        root = Path(forbidden).resolve()
        if real == root or root in real.parents:
            raise ApplierError("prod_forbidden", "applier не работает в прод-дереве и с его секретами")
    result = _git(real, ["rev-parse", "--show-toplevel"])
    if result.returncode != 0 or Path(result.stdout.strip()).resolve() != real:
        raise ApplierError("validation_error", "нужен корень git-репозитория")
    return real


def _validate_branch(branch: str) -> str:
    if (
        not isinstance(branch, str)
        or not BRANCH_RE.fullmatch(branch)
        or ".." in branch
        or branch.startswith("-")
        or branch.endswith(("/", ".", ".lock"))
    ):
        raise ApplierError("validation_error", "некорректное имя ветки")
    return branch


def _resolve_commit(repo: Path, ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip() or ref.startswith("-"):
        raise ApplierError("validation_error", "некорректная база ветки")
    result = _git(repo, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    if result.returncode != 0:
        raise ApplierError("not_found", "база ветки не найдена")
    return result.stdout.strip()


def _current_ref(repo: Path) -> str | None:
    result = _git(repo, ["symbolic-ref", "--short", "-q", "HEAD"])
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _dirty(repo: Path) -> bool:
    result = _git(repo, ["status", "--porcelain=v1", "--untracked-files=all"])
    return result.returncode != 0 or bool(result.stdout.strip())


def _rollback_branch(repo: Path, branch: str, base_sha: str, original: str | None, original_head: str) -> None:
    """Лучшее усилие: вернуть исходную ветку и удалить созданную; чужие правки не трогаются."""
    _git(repo, ["reset", "--hard", base_sha])
    if original is not None:
        _git(repo, ["checkout", original])
    else:
        _git(repo, ["checkout", "--detach", original_head])
    _git(repo, ["branch", "-D", branch])


def apply_report(
    report: str,
    *,
    repo: str | os.PathLike[str],
    branch: str,
    base_ref: str = "HEAD",
    require_clean: bool = True,
) -> ApplyResult:
    """Накладывает diff-блоки отчёта на новую ветку. Не коммитит, не push'ит, прод не трогает."""
    blocks = extract_patch_blocks(report)
    root = _repo_root(repo)
    _validate_branch(branch)
    base_sha = _resolve_commit(root, base_ref)
    if require_clean and _dirty(root):
        raise ApplierError("dirty_worktree", "рабочее дерево грязное: применение запрещено")
    exists = _git(root, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"])
    if exists.returncode == 0:
        raise ApplierError("branch_exists", "ветка applier уже существует")

    combined = "\n".join(block.text if block.text.endswith("\n") else block.text + "\n" for block in blocks)
    all_paths = tuple(sorted({path for block in blocks for path in block.files}))
    try:
        assert_patch_allowed(combined, all_paths)
    except GuardViolation as violation:
        raise ApplierError("unsafe_patch", _redact(violation.message)) from violation

    check = _git(root, ["apply", "--check", "--whitespace=nowarn", "-"], input_text=combined)
    if check.returncode != 0:
        raise ApplierError("patch_conflict", f"патч не ложится: {_redact(check.stderr)}")

    original = _current_ref(root)
    original_head = _git(root, ["rev-parse", "HEAD"]).stdout.strip()
    created = _git(root, ["checkout", "-b", branch, base_sha])
    if created.returncode != 0:
        raise ApplierError("git_failed", f"не удалось создать ветку: {_redact(created.stderr)}")
    applied = _git(root, ["apply", "--index", "--whitespace=nowarn", "-"], input_text=combined)
    if applied.returncode != 0:
        _rollback_branch(root, branch, base_sha, original, original_head)
        raise ApplierError("patch_conflict", f"патч не применился: {_redact(applied.stderr)}")
    committed = _git(
        root,
        [
            "-c", "user.name=swarmdeck-applier",
            "-c", "user.email=applier@swarmdeck.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "--no-verify", "-m", f"applier: применить отчёт ({len(all_paths)} файл(ов))",
        ],
    )
    if committed.returncode != 0:
        _rollback_branch(root, branch, base_sha, original, original_head)
        raise ApplierError("git_failed", f"коммит не создан: {_redact(committed.stderr)}")
    commit_sha = _git(root, ["rev-parse", "HEAD"]).stdout.strip()
    return ApplyResult(
        branch=branch,
        base_ref=base_ref,
        base_sha=base_sha,
        commit_sha=commit_sha,
        files=all_paths,
        blocks=len(blocks),
        bytes=len(combined.encode("utf-8")),
    )


def apply_report_file(
    report_path: str | os.PathLike[str],
    *,
    repo: str | os.PathLike[str],
    branch: str,
    base_ref: str = "HEAD",
    require_clean: bool = True,
) -> ApplyResult:
    path = Path(report_path)
    try:
        if path.stat().st_size > MAX_REPORT_BYTES:
            raise ApplierError("report_too_large", "отчёт больше 2 МиБ")
        report = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ApplierError("not_found", f"отчёт не прочитан: {type(exc).__name__}") from exc
    return apply_report(report, repo=repo, branch=branch, base_ref=base_ref, require_clean=require_clean)


def import_preflight(
    *,
    python: str | os.PathLike[str],
    backend_dir: str | os.PathLike[str],
    module: str = "swarmdeck.serve",
    timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
) -> ImportCheck:
    """`python -c "import <module>"` в каталоге backend до любого рестарта. Секреты в ответ не попадают."""
    if not isinstance(module, str) or MODULE_RE.fullmatch(module) is None:
        raise ApplierError("validation_error", "некорректное имя модуля")
    cwd = Path(backend_dir)
    if not cwd.is_dir():
        return ImportCheck(False, module, None, "каталог backend не найден")
    python_path = Path(python)
    if not python_path.exists():
        return ImportCheck(False, module, None, "интерпретатор не найден")
    child_env = {**os.environ, **dict(env or {})}
    old_pythonpath = child_env.get("PYTHONPATH")
    child_env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(cwd), old_pythonpath)))
    try:
        proc = subprocess.run(
            [str(python_path), "-c", f"import {module}"],
            cwd=cwd,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ImportCheck(False, module, None, f"таймаут импорта {timeout:.0f}s", timed_out=True)
    except OSError as exc:
        return ImportCheck(False, module, None, f"запуск не удался: {type(exc).__name__}")
    detail = _redact("\n".join(part for part in (proc.stdout, proc.stderr) if part))
    return ImportCheck(proc.returncode == 0, module, proc.returncode, detail)


def guarded_restart(
    *,
    python: str | os.PathLike[str],
    backend_dir: str | os.PathLike[str],
    restart: Callable[[], object],
    module: str = "swarmdeck.serve",
    timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
) -> RestartResult:
    """Рестарт только после успешного импорта: битый импорт не доходит до `systemctl restart`."""
    check = import_preflight(
        python=python, backend_dir=backend_dir, module=module, timeout=timeout, env=env
    )
    if not check.ok:
        return RestartResult(False, check)
    restart()
    return RestartResult(True, check)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI для механического применения: `python -m swarmdeck.services.applier REPORT --repo . --branch applier/x`."""
    parser = argparse.ArgumentParser(prog="swarmdeck-applier", description="применить diff из REPORT в отдельную ветку")
    parser.add_argument("report", help="путь к REPORT.md с блоками ```diff/```patch")
    parser.add_argument("--repo", required=True, help="корень git-копии (не /srv/swarmdeck)")
    parser.add_argument("--branch", required=True, help="имя новой ветки")
    parser.add_argument("--base", default="HEAD", help="база ветки (по умолчанию HEAD)")
    parser.add_argument("--allow-dirty", action="store_true", help="разрешить грязное рабочее дерево")
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code or 0)
    try:
        result = apply_report_file(
            args.report,
            repo=args.repo,
            branch=args.branch,
            base_ref=args.base,
            require_clean=not args.allow_dirty,
        )
    except ApplierError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, **result.as_dict()}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ApplierError",
    "ApplyResult",
    "DEFAULT_MODEL",
    "ImportCheck",
    "PatchBlock",
    "ROLE",
    "ROLE_CAPABILITIES",
    "RestartResult",
    "SUBROLES",
    "apply_report",
    "apply_report_file",
    "extract_patch_blocks",
    "guarded_restart",
    "import_preflight",
    "main",
]