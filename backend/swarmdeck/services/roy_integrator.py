"""Волна 5 «Integrator»: слияние веток `roy/<job-id>`, конфликты зон и откат при красных тестах.

Правила (план МАСТЕР-РОЙ, решения 37/43/44/45/89/104):
- сливает только ветки задач в рабочую ветку; deploy не делает и наружу не публикует;
- одна зона — один агент: вторая заявка той же зоны ждёт (`deferred_zone`);
- пересечение файлов между заявками — конфликт (`deferred_files`), «кто раньше, тот первый»;
- перед merge — secret scan diff; найден секрет — ветка не сливается;
- merge выполняется с `--no-commit`, тесты идут на слитом дереве;
- красные тесты — `git merge --abort` + `git reset --hard` к состоянию до merge;
- зелёные — коммит слияния. Никакого push и никаких команд в прод.

Сервис не знает БД: очередь заявок и статусы хранит `roy_queue`/`integrator_queue`.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from dontdo.guards.base import GuardViolation
from dontdo.guards.process_group import capture_owned_session, terminate_owned
from dontdo.guards.secrets import scan_lines
from swarmdeck.services import swarm_scratch
from swarmdeck.services.roy_files import git_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

DEFAULT_TEST_TIMEOUT = 1800
TIMEOUT_DRAIN_SECONDS = 2.0
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")
MAX_OUTPUT_CHARS = 64_000
MERGE_FAILED = "merge_failed"
DEFERRED_ZONE = "deferred_zone"
DEFERRED_FILES = "deferred_files"
BLOCKED_SECRET = "blocked_secret"
FORBIDDEN = "forbidden"
CONFLICT = "conflict"
ROLLED_BACK = "rolled_back"
MERGED = "merged"
SKIPPED_TESTS = "skipped_tests"
DRY_RUN_MERGEABLE = "mergeable"
DRY_RUN_TESTS_FAILED = "tests_failed"
# Псевдонимы для читателей протокола dry-run (значения — те же строки).
MERGEABLE = DRY_RUN_MERGEABLE
TESTS_FAILED = DRY_RUN_TESTS_FAILED


@dataclass(frozen=True)
class BranchCandidate:
    """Заявка на слияние. `files` — зоны файлов из отчёта; пусто — вычислим из diff."""

    job_id: str
    branch: str
    zone: str = ""
    files: tuple[str, ...] = ()
    priority: int = 0
    submitted_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    tests_passed: bool | None = None
    # Явное подтверждение owner/интегратора на защищённые пути (точные пути из diff).
    protected_confirmed: tuple[str, ...] = ()


@dataclass(frozen=True)
class TestCommand:
    """Команда проверки без shell. `argv` — список аргументов."""

    argv: tuple[str, ...]
    timeout: int = DEFAULT_TEST_TIMEOUT

    def __post_init__(self) -> None:
        if not self.argv or any(not isinstance(part, str) or not part for part in self.argv):
            raise SwarmError(ErrorCode.validation_error)
        if isinstance(self.timeout, bool) or not 1 <= self.timeout <= 86_400:
            raise SwarmError(ErrorCode.validation_error)


def _command(value: TestCommand | Sequence[str]) -> TestCommand:
    if isinstance(value, TestCommand):
        return value
    return TestCommand(tuple(value))


@dataclass(frozen=True)
class MergeOutcome:
    job_id: str
    status: str
    detail: str = ""
    merge_sha: str | None = None
    conflict_files: tuple[str, ...] = ()
    secret_kinds: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()
    tests: tuple[dict[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "detail": self.detail,
            "merge_sha": self.merge_sha,
            "conflict_files": list(self.conflict_files),
            "secret_kinds": list(self.secret_kinds),
            "protected_paths": list(self.protected_paths),
            "tests": [dict(test) for test in self.tests],
        }


@dataclass(frozen=True)
class IntegrateResult:
    target_branch: str
    before_sha: str
    after_sha: str
    outcomes: tuple[MergeOutcome, ...]
    dry_run: bool = False

    @property
    def merged(self) -> tuple[MergeOutcome, ...]:
        return tuple(outcome for outcome in self.outcomes if outcome.status == MERGED)

    @property
    def mergeable(self) -> tuple[MergeOutcome, ...]:
        """В dry-run — заявки, которые слились бы без конфликта и с зелёными тестами."""
        return tuple(outcome for outcome in self.outcomes if outcome.status == DRY_RUN_MERGEABLE)

    @property
    def all_ok(self) -> bool:
        if self.dry_run:
            return all(
                outcome.status in (DRY_RUN_MERGEABLE, DEFERRED_ZONE, DEFERRED_FILES)
                for outcome in self.outcomes
            )
        return all(outcome.status == MERGED for outcome in self.outcomes)

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_branch": self.target_branch,
            "before_sha": self.before_sha,
            "after_sha": self.after_sha,
            "dry_run": self.dry_run,
            "merged": [outcome.as_dict() for outcome in self.merged],
            "mergeable": [outcome.as_dict() for outcome in self.mergeable],
            "outcomes": [outcome.as_dict() for outcome in self.outcomes],
            "all_ok": self.all_ok,
        }


def _git(cwd: str, args: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return git_run(cwd, args, **kwargs)


def _repo(repo: str) -> str:
    path = os.path.realpath(repo)
    result = _git(path, ["rev-parse", "--show-toplevel"], check=False)
    if result.returncode != 0 or os.path.realpath(result.stdout.strip()) != path:
        raise SwarmError(ErrorCode.validation_error, "нужен корень git-репозитория")
    return path


def _validate_branch(branch: str) -> str:
    if not isinstance(branch, str) or not _BRANCH_RE.fullmatch(branch) or ".." in branch or branch.endswith("/"):
        raise SwarmError(ErrorCode.validation_error, "некорректное имя ветки")
    return branch


def _branch_exists(repo: str, branch: str) -> bool:
    return _git(repo, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], check=False).returncode == 0


def _head(repo: str) -> str:
    return _git(repo, ["rev-parse", "HEAD"]).stdout.strip()


def _current_branch(repo: str) -> str:
    return _git(repo, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()


def _dirty(repo: str) -> bool:
    """Грязное дерево или чужие untracked-файлы: слияние запрещено, откат не тронет работу владельца."""
    result = _git(repo, ["status", "--porcelain=v1", "--untracked-files=all"], check=False)
    return result.returncode != 0 or bool(result.stdout.strip())


def _diff_files(repo: str, base: str, branch: str) -> tuple[str, ...]:
    result = _git(repo, ["diff", "--name-only", "--no-renames", f"{base}...{branch}"], check=False)
    if result.returncode != 0:
        return ()
    return tuple(line for line in result.stdout.splitlines() if line)


def _branch_diff(repo: str, base: str, branch: str) -> str:
    result = _git(repo, ["diff", "--no-ext-diff", "--no-color", f"{base}...{branch}"], check=False)
    return result.stdout if result.returncode == 0 else ""


def _redact(value: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    from dontdo.guards.secrets import redact_text

    text, _kinds = redact_text(value)
    return text[:limit]


def _expand_env(repo: str, env: dict[str, str] | None) -> dict[str, str]:
    """`{repo}` в значениях окружения → фактический каталог прогона.

    Нужно dry-run: тесты идут во временном worktree, а не в основном дереве, поэтому
    статический PYTHONPATH указывал бы на несмёрженный код.
    """
    return {key: value.replace("{repo}", repo) for key, value in (env or {}).items()}


def _run_tests(
    repo: str,
    commands: Sequence[TestCommand],
    *,
    env: dict[str, str] | None = None,
    scratch_root: Path | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    base_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8", **_expand_env(repo, env)}
    for command in commands:
        try:
            workspace = Path(repo)
            scratch = swarm_scratch.allocate(workspace, root=scratch_root, operation="integration-test")
            command_env = scratch.namespace_env(base_env)
            argv = scratch.namespace_argv(list(command.argv), cwd=workspace)
        except Exception as exc:
            results.append(
                {
                    "argv": list(command.argv),
                    "returncode": None,
                    "passed": False,
                    "stdout": "",
                    "stderr": _redact(f"scratch: {type(exc).__name__}: {exc}"),
                    "timed_out": False,
                }
            )
            continue
        session = None
        try:
            proc = subprocess.Popen(
                argv,
                cwd=repo,
                env=command_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                session = capture_owned_session(proc.pid, workspace=workspace)
            except Exception:
                session = None
            stdout, stderr = proc.communicate(timeout=command.timeout)
            results.append(
                {
                    "argv": list(command.argv),
                    "returncode": proc.returncode,
                    "passed": proc.returncode == 0,
                    "stdout": _redact(stdout),
                    "stderr": _redact(stderr),
                    "timed_out": False,
                }
            )
        except subprocess.TimeoutExpired as exc:
            cleanup_note = ""
            try:
                if session is None:
                    raise RuntimeError("launcher identity unavailable")
                cleanup = terminate_owned(
                    proc.pid, expected_start_ticks=session.leader.start_ticks, workspace=workspace, session=session
                )
                if not cleanup.get("confirmed"):
                    cleanup_note = "; остановка дерева процессов не подтверждена"
            except Exception as cleanup_exc:
                cleanup_note = f"; остановка дерева процессов не подтверждена: {type(cleanup_exc).__name__}"
            stdout = exc.stdout if isinstance(exc.stdout, str) else ""
            try:
                drained_stdout, _ = proc.communicate(timeout=TIMEOUT_DRAIN_SECONDS)
                stdout = drained_stdout or stdout
            except subprocess.TimeoutExpired:
                for pipe in (proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
                cleanup_note += "; вывод после таймаута не дочитан"
            results.append(
                {
                    "argv": list(command.argv),
                    "returncode": None,
                    "passed": False,
                    "stdout": _redact(stdout),
                    "stderr": "timeout" + cleanup_note,
                    "timed_out": True,
                }
            )
        except OSError:
            results.append(
                {
                    "argv": list(command.argv),
                    "returncode": None,
                    "passed": False,
                    "stdout": "",
                    "stderr": "не удалось запустить проверку",
                    "timed_out": False,
                }
            )
        finally:
            if session is not None:
                session.close()
    return results


def _tests_passed(tests: Iterable[dict[str, Any]]) -> bool:
    return all(bool(test["passed"]) for test in tests)


def _secret_findings(diff: str) -> tuple[str, ...]:
    return tuple(sorted({kind for _line, kind in scan_lines(diff.splitlines())}))


_PROTECTED_SECRET_DIRS = frozenset({"secrets", ".secrets"})
_PROTECTED_SECRET_NAMES = frozenset(
    {
        ".netrc", ".pgpass", ".npmrc", ".pypirc", ".htpasswd", ".session",
        "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
        "credentials.json", "secrets.json", "secrets.yaml", "secrets.yml", "secrets.toml",
        "service-account.json",
    }
)
_PROTECTED_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".session")


def _normalize_protected_path(path: str) -> str:
    value = str(path).replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return value


def protected_reason(path: str) -> str | None:
    """Категория защищённого пути или None.

    Защищены: `.env`/`.env.*`, `/etc` и `etc/`, `dontdo/`, миграции
    (`alembic/versions/`, `migrations/`), каталоги/файлы секретов и ключей.
    """
    value = _normalize_protected_path(path)
    if not value:
        return None
    if value == "/etc" or value.startswith("/etc/") or value == "etc" or value.startswith("etc/"):
        return "etc"
    parts = tuple(part for part in value.split("/") if part not in ("", "."))
    if not parts:
        return None
    if ".." in parts:
        return "traversal"
    base = parts[-1].lower()
    if base == ".env" or base.startswith(".env."):
        return "env"
    if "dontdo" in (part.lower() for part in parts):
        return "dontdo"
    for index, part in enumerate(parts[:-1]):
        if part.lower() == "alembic" and index + 1 < len(parts) and parts[index + 1].lower() == "versions":
            return "migrations"
    if "migrations" in (part.lower() for part in parts[:-1]):
        return "migrations"
    if any(part.lower() in _PROTECTED_SECRET_DIRS for part in parts[:-1]):
        return "secrets"
    if base in _PROTECTED_SECRET_NAMES or base.endswith(_PROTECTED_SECRET_SUFFIXES):
        return "secrets"
    return None


def protected_paths(files: Iterable[str]) -> tuple[str, ...]:
    """Отсортированный список защищённых путей среди изменённых файлов."""
    return tuple(sorted({_normalize_protected_path(path) for path in files if protected_reason(path)}))


def order_candidates(candidates: Iterable[BranchCandidate]) -> list[BranchCandidate]:
    """Priority DESC, затем FIFO по `submitted_at` и `job_id` (детерминированно)."""
    return sorted(
        candidates,
        key=lambda candidate: (-candidate.priority, candidate.submitted_at, candidate.job_id),
    )


def plan_merge(
    candidates: Iterable[BranchCandidate],
    *,
    active_zones: Iterable[str] = (),
    active_files: Iterable[str] = (),
    enforce_zone_exclusivity: bool = True,
    enforce_file_exclusivity: bool = True,
) -> tuple[list[BranchCandidate], list[tuple[BranchCandidate, str, tuple[str, ...]]]]:
    """Делит заявки на «можно сливать» и отложенные с причиной.

    Возвращает `(accepted, deferred)`, где deferred — `(кандидат, код, пересечённые файлы)`.
    """
    zones = {zone for zone in active_zones if zone}
    files = set(active_files)
    accepted: list[BranchCandidate] = []
    deferred: list[tuple[BranchCandidate, str, tuple[str, ...]]] = []
    for candidate in order_candidates(candidates):
        shared = tuple(sorted(files & set(candidate.files)))
        if enforce_file_exclusivity and shared:
            deferred.append((candidate, DEFERRED_FILES, shared))
            continue
        if enforce_zone_exclusivity and candidate.zone and candidate.zone in zones:
            deferred.append((candidate, DEFERRED_ZONE, ()))
            continue
        accepted.append(candidate)
        files.update(candidate.files)
        if candidate.zone:
            zones.add(candidate.zone)
    return accepted, deferred


def _checkout_target(repo: str, target_branch: str) -> str:
    if not _branch_exists(repo, target_branch):
        raise SwarmError(ErrorCode.not_found, "рабочая ветка не найдена")
    current = _current_branch(repo)
    if current != target_branch:
        result = _git(repo, ["checkout", target_branch], check=False)
        if result.returncode != 0:
            raise SwarmError(ErrorCode.state_conflict, "не удалось переключиться на рабочую ветку")
    return _head(repo)


def _abort_merge(repo: str) -> None:
    _git(repo, ["merge", "--abort"], check=False)


def _rollback(repo: str, sha: str) -> None:
    _git(repo, ["reset", "--hard", sha], check=False)
    _git(repo, ["clean", "-fdq"], check=False)


def _conflict_files(repo: str) -> tuple[str, ...]:
    result = _git(repo, ["diff", "--name-only", "--diff-filter=U"], check=False)
    return tuple(line for line in result.stdout.splitlines() if line) if result.returncode == 0 else ()


def _enrich(path: str, target_branch: str, candidates: Iterable[BranchCandidate]) -> list[BranchCandidate]:
    """Заявки с зонами файлов: явные из отчёта, иначе вычисленные из diff ветки."""
    enriched: list[BranchCandidate] = []
    for candidate in candidates:
        files = candidate.files or _diff_files(path, target_branch, candidate.branch)
        enriched.append(replace(candidate, files=tuple(files)))
    return enriched


def _dry_run_branches(
    path: str,
    target_branch: str,
    candidates: Iterable[BranchCandidate],
    commands: Sequence[TestCommand],
    *,
    before_sha: str | None,
    enforce_zone_exclusivity: bool,
    test_env: dict[str, str] | None,
) -> IntegrateResult:
    """Пробный прогон в отдельном worktree: HEAD основного дерева и ветки не меняются.

    Слияние, тесты и (для следующих заявок) коммит делаются только в одноразовом worktree.
    Основное дерево не переключается и не сбрасывается; после прогона worktree удаляется.
    """
    if not _branch_exists(path, target_branch):
        raise SwarmError(ErrorCode.not_found, "рабочая ветка не найдена")
    start = _head(path)
    target_sha = _git(path, ["rev-parse", target_branch]).stdout.strip()
    if before_sha is not None and before_sha != target_sha:
        raise SwarmError(ErrorCode.stale_revision, "рабочая ветка уже сдвинулась")

    accepted, deferred = plan_merge(
        _enrich(path, target_branch, candidates),
        enforce_zone_exclusivity=enforce_zone_exclusivity,
        enforce_file_exclusivity=False,
    )
    outcomes: list[MergeOutcome] = [
        MergeOutcome(candidate.job_id, status, detail=status, conflict_files=files)
        for candidate, status, files in deferred
    ]

    scratch = swarm_scratch.allocate(Path(path), operation="integration-copy")
    worktree = tempfile.mkdtemp(prefix="roy-dry-run-", dir=scratch.tests)
    try:
        added = _git(path, ["worktree", "add", "--detach", worktree, target_branch], check=False)
        if added.returncode != 0:
            raise SwarmError(ErrorCode.state_conflict, "dry-run: не удалось создать временное дерево")
        for candidate in accepted:
            _validate_branch(candidate.branch)
            if candidate.tests_passed is False:
                outcomes.append(MergeOutcome(candidate.job_id, SKIPPED_TESTS, detail="тесты ветки красные"))
                continue
            if not _branch_exists(path, candidate.branch):
                outcomes.append(MergeOutcome(candidate.job_id, MERGE_FAILED, detail="ветка не найдена"))
                continue
            if candidate.branch == target_branch:
                outcomes.append(MergeOutcome(candidate.job_id, MERGE_FAILED, detail="нельзя слить ветку в себя"))
                continue
            findings = _secret_findings(_branch_diff(path, target_branch, candidate.branch))
            if findings:
                outcomes.append(
                    MergeOutcome(
                        candidate.job_id, BLOCKED_SECRET, detail="в diff найден секрет", secret_kinds=findings
                    )
                )
                continue

            before_merge = _head(worktree)
            merge = _git(
                worktree,
                ["merge", "--no-ff", "--no-commit", "-m", f"Dry-run {candidate.job_id}", candidate.branch],
                check=False,
            )
            if merge.returncode != 0:
                conflicts = _conflict_files(worktree)
                _abort_merge(worktree)
                _rollback(worktree, before_merge)
                outcomes.append(
                    MergeOutcome(candidate.job_id, CONFLICT, detail="конфликт слияния", conflict_files=conflicts)
                )
                continue

            tests = _run_tests(worktree, commands, env=test_env, scratch_root=scratch.root / "runs")
            if commands and not _tests_passed(tests):
                _abort_merge(worktree)
                _rollback(worktree, before_merge)
                outcomes.append(
                    MergeOutcome(candidate.job_id, DRY_RUN_TESTS_FAILED, detail="красные тесты", tests=tuple(tests))
                )
                continue
            committed = _git(
                worktree, ["commit", "--no-gpg-sign", "-m", f"Dry-run {candidate.job_id}"], check=False
            )
            if committed.returncode != 0:
                _abort_merge(worktree)
                _rollback(worktree, before_merge)
                outcomes.append(MergeOutcome(candidate.job_id, MERGE_FAILED, detail="не удалось закоммитить пробное слияние"))
                continue
            outcomes.append(
                MergeOutcome(
                    candidate.job_id,
                    DRY_RUN_MERGEABLE,
                    detail="сливается без конфликта",
                    merge_sha=_head(worktree),
                    tests=tuple(tests),
                )
            )
    finally:
        _git(path, ["worktree", "remove", "--force", worktree], check=False)
        _git(path, ["worktree", "prune"], check=False)

    return IntegrateResult(
        target_branch=target_branch,
        before_sha=start,
        after_sha=_head(path),
        outcomes=tuple(outcomes),
        dry_run=True,
    )


def integrate_branches(
    repo: str,
    target_branch: str,
    candidates: Iterable[BranchCandidate],
    test_commands: Sequence[TestCommand | Sequence[str]] = (),
    *,
    before_sha: str | None = None,
    enforce_zone_exclusivity: bool = False,
    test_env: dict[str, str] | None = None,
    commit_prefix: str = "Integrate",
    confirm_protected_paths: Iterable[str] = (),
    dry_run: bool = False,
) -> IntegrateResult:
    """Сливает заявки по одной. Возвращает полный протокол; прод не меняет.

    `dry_run=True` — пробный прогон в одноразовом worktree: HEAD и рабочая ветка основного
    дерева не меняются, наружу возвращаются mergeable/conflict и результаты тестов.
    Пустой список проверок в боевом режиме блокирует мерж: в main без тестового гейта нельзя.
    """
    path = _repo(repo)
    _validate_branch(target_branch)
    if _dirty(path):
        raise SwarmError(ErrorCode.state_conflict, "рабочее дерево грязное: слияние запрещено")
    commands = [_command(command) for command in test_commands]
    # заявленным файлам не доверяем: защищённый путь может быть скрыт в diff
    enriched: list[BranchCandidate] = []
    for candidate in candidates:
        actual = _diff_files(path, target_branch, candidate.branch)
        files = tuple(dict.fromkeys((*candidate.files, *actual)))
        enriched.append(replace(candidate, files=files))

    if dry_run:
        return _dry_run_branches(
            path,
            target_branch,
            enriched,
            commands,
            before_sha=before_sha,
            enforce_zone_exclusivity=enforce_zone_exclusivity,
            test_env=test_env,
        )
    start = _checkout_target(path, target_branch)
    if before_sha is not None and before_sha != start:
        raise SwarmError(ErrorCode.stale_revision, "рабочая ветка уже сдвинулась")
    globally_confirmed = {_normalize_protected_path(item) for item in confirm_protected_paths}
    accepted, deferred = plan_merge(
        enriched,
        enforce_zone_exclusivity=enforce_zone_exclusivity,
        enforce_file_exclusivity=False,
    )
    outcomes: list[MergeOutcome] = [
        MergeOutcome(candidate.job_id, status, detail=status, conflict_files=files)
        for candidate, status, files in deferred
    ]

    for candidate in accepted:
        _validate_branch(candidate.branch)
        if candidate.tests_passed is False:
            outcomes.append(MergeOutcome(candidate.job_id, SKIPPED_TESTS, detail="тесты ветки красные"))
            continue
        if not _branch_exists(path, candidate.branch):
            outcomes.append(MergeOutcome(candidate.job_id, MERGE_FAILED, detail="ветка не найдена"))
            continue
        if candidate.branch == target_branch:
            outcomes.append(MergeOutcome(candidate.job_id, MERGE_FAILED, detail="нельзя слить ветку в себя"))
            continue
        if not commands:
            outcomes.append(
                MergeOutcome(candidate.job_id, SKIPPED_TESTS, detail="тестовый гейт не задан: мерж в main запрещён")
            )
            continue

        protected = protected_paths(candidate.files)
        confirmed = globally_confirmed | {
            _normalize_protected_path(approved) for approved in candidate.protected_confirmed
        }
        unconfirmed = tuple(item for item in protected if _normalize_protected_path(item) not in confirmed)
        if unconfirmed:
            outcomes.append(
                MergeOutcome(
                    candidate.job_id,
                    FORBIDDEN,
                    detail="protected path: защищённый путь без отдельного подтверждения: " + ", ".join(unconfirmed),
                    protected_paths=unconfirmed,
                )
            )
            continue

        findings = _secret_findings(_branch_diff(path, target_branch, candidate.branch))
        if findings:
            outcomes.append(
                MergeOutcome(candidate.job_id, BLOCKED_SECRET, detail="в diff найден секрет", secret_kinds=findings)
            )
            continue

        before_merge = _head(path)
        merge = _git(
            path,
            ["merge", "--no-ff", "--no-commit", "-m", f"{commit_prefix} {candidate.job_id}", candidate.branch],
            check=False,
        )
        if merge.returncode != 0:
            conflicts = _conflict_files(path)
            _abort_merge(path)
            _rollback(path, before_merge)
            outcomes.append(
                MergeOutcome(candidate.job_id, CONFLICT, detail="конфликт слияния", conflict_files=conflicts)
            )
            continue

        tests = _run_tests(path, commands, env=test_env)
        if commands and not _tests_passed(tests):
            _abort_merge(path)
            _rollback(path, before_merge)
            outcomes.append(
                MergeOutcome(candidate.job_id, ROLLED_BACK, detail="красные тесты", tests=tuple(tests))
            )
            continue

        committed = _git(path, ["commit", "--no-gpg-sign", "-m", f"{commit_prefix} {candidate.job_id}"], check=False)
        if committed.returncode != 0:
            _abort_merge(path)
            _rollback(path, before_merge)
            outcomes.append(MergeOutcome(candidate.job_id, MERGE_FAILED, detail="не удалось закоммитить слияние"))
            continue
        outcomes.append(
            MergeOutcome(candidate.job_id, MERGED, merge_sha=_head(path), tests=tuple(tests))
        )

    return IntegrateResult(
        target_branch=target_branch,
        before_sha=start,
        after_sha=_head(path),
        outcomes=tuple(outcomes),
    )


def rollback_working_branch(repo: str, sha: str) -> None:
    """Откат рабочей ветки к SHA (только локально, без push)."""
    path = _repo(repo)
    _rollback(path, sha)


def test_commands_from_config(commands: Iterable[Sequence[str] | str], *, timeout: int = DEFAULT_TEST_TIMEOUT) -> list[TestCommand]:
    """JSON-настройка → список проверок. Строка трактуется как один аргумент, не shell."""
    result: list[TestCommand] = []
    for item in commands:
        argv = (item,) if isinstance(item, str) else tuple(item)
        result.append(TestCommand(argv, timeout=timeout))
    return result


def guard_violation_to_error(violation: GuardViolation) -> SwarmError:
    return SwarmError(ErrorCode.forbidden, violation.message)