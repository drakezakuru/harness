"""F-01: чистый merge-план зоны — argv без shell, проверка владения и откат.

Модуль не исполняет git: он строит argv, проверяет ``changed_files`` по манифесту
владения и уже слитым файлам, фиксирует pre/post SHA и возвращает план отката.
Исполнитель (B1-R) запускает команды через ``subprocess.run(argv, shell=False)``.

Правила раздела 4.3.8:

* ``changed_files`` берётся из ``git diff --name-only <base_sha>..<zone_sha>``;
* любой чужой файл — ``ownership_violation``, зона отклоняется до merge;
* merge только ``--no-ff --no-edit`` в integration-worktree, без shell;
* конфликт — ``merge --abort``; красные проверки — ``reset --hard <pre_merge_sha>``;
* push и fast-forward в owner-ветку здесь не существуют.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .zone_plan import Zone, normalize_ownership_path, ownership_covers

_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_REF_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
_FORBIDDEN_REF_PARTS = ("..", "@{", "//", "\\")
_MERGE_REASONS = frozenset({
    "merge_conflict",
    "check_failed",
    "acceptance_open",
    "merge_failed",
    "blocked_secret",
    "protected_unconfirmed",
})
_DIFF_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{30,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
)


def scan_diff_for_secrets(diff_text: str) -> tuple[bool, str | None]:
    """Scan added lines in a unified diff for likely leaked secrets."""
    for line in (diff_text or "").splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for pat in _DIFF_SECRET_PATTERNS:
            if pat.search(line):
                return (False, "blocked_secret")
    return (True, None)


def validate_owned_paths_fail_closed(
    zones_owned: Sequence[Sequence[str]],
) -> tuple[bool, str | None]:
    """Fail-closed check before launching parallel workers: non-empty, valid, non-overlapping."""
    seen: list[str] = []
    for idx, paths in enumerate(zones_owned):
        if not paths:
            return (False, f"zone_{idx}_empty_owned_paths")
        normed: list[str] = []
        for raw in paths:
            norm = normalize_ownership_path(raw)
            if norm is None:
                return (False, f"zone_{idx}_invalid_owned_path:{raw}")
            if ownership_covers(norm, seen) or any(ownership_covers(prev, (norm,)) for prev in seen):
                return (False, f"zone_{idx}_overlapping_owned_path:{norm}")
            normed.append(norm)
        seen.extend(normed)
    return (True, None)


def check_merge_gates(
    *,
    diff_text: str,
    touches_protected: bool = False,
    protected_confirmed: bool = False,
) -> tuple[bool, str | None]:
    """Pre-merge safety gate: diff secret scan (`blocked_secret`) + `protected_confirmed`."""
    ok, reason = scan_diff_for_secrets(diff_text)
    if not ok:
        return (False, reason)
    if touches_protected and not protected_confirmed:
        return (False, "protected_unconfirmed")
    return (True, None)


class ZoneMergeError(ValueError):
    """Ошибка merge-плана: ``ownership_violation``, ``invalid_sha``, ``invalid_ref``…"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details)

    def __str__(self) -> str:
        if not self.details:
            return self.message
        facts = ", ".join(f"{key}={value!r}" for key, value in sorted(self.details.items()))
        return f"{self.message} ({facts})"


def _sha(value: str, *, name: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise ZoneMergeError("invalid_sha", f"{name}: ожидался git SHA", name=name, value=value)
    return value.lower()


def _ref(value: str, *, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or not _REF_RE.fullmatch(value)
        or any(part in value for part in _FORBIDDEN_REF_PARTS)
    ):
        raise ZoneMergeError("invalid_ref", f"{name}: недопустимое имя ref", name=name, value=value)
    return value


def _worktree(value: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ZoneMergeError("invalid_worktree", "worktree: ожидался непустой путь")
    return value


def git_argv(worktree: str, *args: str) -> tuple[str, ...]:
    """Безопасный argv git: список аргументов, никакой оболочки и склейки строк."""
    return ("git", "-C", _worktree(worktree), *args)


def diff_argv(worktree: str, base_sha: str, zone_sha: str) -> tuple[str, ...]:
    return git_argv(
        worktree,
        "diff",
        "--name-only",
        f"{_sha(base_sha, name='base_sha')}..{_sha(zone_sha, name='zone_sha')}",
    )


def head_argv(worktree: str) -> tuple[str, ...]:
    return git_argv(worktree, "rev-parse", "HEAD")


def merge_argv(worktree: str, zone_branch: str) -> tuple[str, ...]:
    return git_argv(worktree, "merge", "--no-ff", "--no-edit", _ref(zone_branch, name="zone_branch"))


def abort_argv(worktree: str) -> tuple[str, ...]:
    return git_argv(worktree, "merge", "--abort")


def reset_argv(worktree: str, pre_merge_sha: str) -> tuple[str, ...]:
    return git_argv(worktree, "reset", "--hard", _sha(pre_merge_sha, name="pre_merge_sha"))


def parse_changed_files(output: str, *, strict: bool = True) -> tuple[str, ...]:
    """Разобрать вывод ``git diff --name-only``: пустые строки, дубли и ``./`` убираются."""
    found: list[str] = []
    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        path = normalize_ownership_path(line)
        if path is None:
            if strict:
                raise ZoneMergeError(
                    "invalid_changed_path",
                    "git вернул путь вне workspace или секретный путь",
                    path=line,
                )
            continue
        found.append(path)
    return tuple(dict.fromkeys(found))


def changed_files(output: str, *, strict: bool = True) -> tuple[str, ...]:
    """Псевдоним ``parse_changed_files`` под имя из раздела 4.3.8."""
    return parse_changed_files(output, strict=strict)


@dataclass(frozen=True)
class OwnershipConflict:
    path: str
    reason: str  # not_owned | already_merged

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason}


def ownership_conflicts(
    changed_files: Sequence[str],
    owned: Sequence[str],
    already_merged: Sequence[str] = (),
) -> tuple[OwnershipConflict, ...]:
    """Чужие и уже слитые файлы: любое сомнение — конфликт, merge не выполняется."""
    conflicts: list[OwnershipConflict] = []
    for raw in changed_files:
        path = normalize_ownership_path(raw)
        if path is None:
            conflicts.append(OwnershipConflict(str(raw), "not_owned"))
            continue
        if not ownership_covers(path, owned):
            conflicts.append(OwnershipConflict(path, "not_owned"))
            continue
        if ownership_covers(path, already_merged):
            conflicts.append(OwnershipConflict(path, "already_merged"))
    return tuple(conflicts)


@dataclass(frozen=True)
class CheckOutcome:
    """Результат проверки после merge; ``pass`` — единственный зелёный статус."""

    id: str
    status: str
    step: int | None = None

    @property
    def passed(self) -> bool:
        return self.status == "pass"

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "status": self.status, "step": self.step}


@dataclass(frozen=True)
class CommandStep:
    """Один шаг отката/проверки: имя и argv без shell."""

    name: str
    argv: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "argv": list(self.argv)}


@dataclass(frozen=True)
class MergeCommands:
    """Все команды merge-плана; исполнитель запускает их как список аргументов."""

    diff: tuple[str, ...]
    head: tuple[str, ...]
    merge: tuple[str, ...]
    abort: tuple[str, ...]
    reset: tuple[str, ...]

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "diff": list(self.diff),
            "head": list(self.head),
            "merge": list(self.merge),
            "abort": list(self.abort),
            "reset": list(self.reset),
        }


@dataclass(frozen=True)
class RollbackPlan:
    """План отката: ``abort`` до коммита merge, ``reset --hard`` после него."""

    reason: str
    worktree: str
    pre_merge_sha: str
    steps: tuple[CommandStep, ...]

    @property
    def empty(self) -> bool:
        return not self.steps

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "worktree": self.worktree,
            "pre_merge_sha": self.pre_merge_sha,
            "steps": [step.to_dict() for step in self.steps],
        }


@dataclass(frozen=True)
class MergePlan:
    """Проверенный merge-план зоны: владение, команды, pre/post SHA."""

    zone_id: str
    zone_branch: str
    integration_branch: str
    worktree: str
    base_sha: str
    zone_sha: str
    pre_merge_sha: str
    changed_files: tuple[str, ...]
    owned_files: tuple[str, ...]
    commands: MergeCommands
    shell: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "zone_branch": self.zone_branch,
            "integration_branch": self.integration_branch,
            "worktree": self.worktree,
            "base_sha": self.base_sha,
            "zone_sha": self.zone_sha,
            "pre_merge_sha": self.pre_merge_sha,
            "changed_files": list(self.changed_files),
            "owned_files": list(self.owned_files),
            "commands": self.commands.to_dict(),
            "shell": self.shell,
        }


@dataclass(frozen=True)
class MergeOutcome:
    """Итог merge: ``merged`` или ``rejected`` с причиной и планом отката."""

    zone_id: str
    status: str
    pre_merge_sha: str
    merge_sha: str | None
    changed_files: tuple[str, ...]
    checks: tuple[CheckOutcome, ...]
    reason: str | None
    rollback: RollbackPlan | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "status": self.status,
            "pre_merge_sha": self.pre_merge_sha,
            "merge_sha": self.merge_sha,
            "changed_files": list(self.changed_files),
            "checks": [check.to_dict() for check in self.checks],
            "reason": self.reason,
            "rollback": self.rollback.to_dict() if self.rollback else None,
        }


def plan_merge(
    zone: Zone,
    *,
    worktree: str,
    integration_branch: str,
    base_sha: str,
    zone_sha: str,
    pre_merge_sha: str,
    changed_files: Sequence[str],
    already_merged: Sequence[str] = (),
    zone_branch: str | None = None,
) -> MergePlan:
    """Построить merge-план или ``ownership_violation`` до запуска merge."""
    worktree_path = _worktree(worktree)
    integration = _ref(integration_branch, name="integration_branch")
    if zone_branch is None:
        prefix, suffix = "zones/", "/integration"
        if not (integration.startswith(prefix) and integration.endswith(suffix)):
            raise ZoneMergeError(
                "invalid_ref",
                "integration_branch должен иметь вид zones/<run_id>/integration",
                value=integration,
            )
        run_id = integration[len(prefix):-len(suffix)]
        branch = _ref(f"zones/{run_id}/{zone.id}", name="zone_branch")
    else:
        branch = _ref(zone_branch, name="zone_branch")
    base = _sha(base_sha, name="base_sha")
    zone_rev = _sha(zone_sha, name="zone_sha")
    pre = _sha(pre_merge_sha, name="pre_merge_sha")
    changed_list: list[str] = []
    if isinstance(changed_files, str):
        changed_list.extend(parse_changed_files(changed_files))
    else:
        for item in changed_files:
            changed_list.extend(parse_changed_files(str(item)))
    changed = tuple(dict.fromkeys(changed_list))
    merged_paths: list[str] = []
    for raw in already_merged:
        normalized = normalize_ownership_path(raw)
        if normalized is not None:
            merged_paths.append(normalized)
    conflicts = ownership_conflicts(changed, zone.files, tuple(merged_paths))
    if conflicts:
        raise ZoneMergeError(
            "ownership_violation",
            f"зона {zone.id}: изменены чужие или уже слитые файлы",
            zone=zone.id,
            items=tuple(zone.items),
            files=tuple(conflict.path for conflict in conflicts),
            reasons=tuple(conflict.reason for conflict in conflicts),
        )
    commands = MergeCommands(
        diff=diff_argv(worktree_path, base, zone_rev),
        head=head_argv(worktree_path),
        merge=merge_argv(worktree_path, branch),
        abort=abort_argv(worktree_path),
        reset=reset_argv(worktree_path, pre),
    )
    return MergePlan(
        zone_id=zone.id,
        zone_branch=branch,
        integration_branch=integration,
        worktree=worktree_path,
        base_sha=base,
        zone_sha=zone_rev,
        pre_merge_sha=pre,
        changed_files=changed,
        owned_files=tuple(zone.files),
        commands=commands,
    )


def rollback_plan(plan: MergePlan, reason: str) -> RollbackPlan:
    """План отката только в integration-worktree: abort до merge, reset после."""
    normalized_reason = str(reason)
    if normalized_reason == "ownership_violation":
        return RollbackPlan(normalized_reason, plan.worktree, plan.pre_merge_sha, ())
    if normalized_reason == "merge_conflict":
        steps = (CommandStep("abort", plan.commands.abort),)
    elif normalized_reason in _MERGE_REASONS:
        steps = (CommandStep("reset", plan.commands.reset),)
    else:
        # Неизвестная причина — консервативно откатываем integration-worktree.
        steps = (CommandStep("reset", plan.commands.reset),)
    return RollbackPlan(normalized_reason, plan.worktree, plan.pre_merge_sha, steps)


def reject_merge(
    plan: MergePlan,
    reason: str,
    *,
    checks: Sequence[CheckOutcome] = (),
    post_merge_sha: str | None = None,
) -> MergeOutcome:
    """Отклонить зону и приложить план отката; зона не мержится."""
    rollback = rollback_plan(plan, reason)
    return MergeOutcome(
        zone_id=plan.zone_id,
        status="rejected",
        pre_merge_sha=plan.pre_merge_sha,
        merge_sha=post_merge_sha,
        changed_files=plan.changed_files,
        checks=tuple(checks),
        reason=reason,
        rollback=rollback,
    )


def evaluate_merge(
    plan: MergePlan,
    *,
    post_merge_sha: str,
    checks: Sequence[CheckOutcome],
) -> MergeOutcome:
    """Оценить merge: новый SHA и зелёные проверки → ``merged``, иначе откат."""
    post = _sha(post_merge_sha, name="post_merge_sha")
    outcomes = tuple(checks)
    if post == plan.pre_merge_sha:
        return reject_merge(plan, "merge_failed", checks=outcomes, post_merge_sha=post)
    failed = tuple(check for check in outcomes if not check.passed)
    if failed:
        return reject_merge(plan, "check_failed", checks=outcomes, post_merge_sha=post)
    return MergeOutcome(
        zone_id=plan.zone_id,
        status="merged",
        pre_merge_sha=plan.pre_merge_sha,
        merge_sha=post,
        changed_files=plan.changed_files,
        checks=outcomes,
        reason=None,
        rollback=None,
    )
