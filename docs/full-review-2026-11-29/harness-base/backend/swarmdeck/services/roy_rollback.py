"""Откат волны к сохранённому SHA до мержа.

Точка отката — `base_sha`, записанная гейтом (`roy_test_gate.integrate_with_gate` →
`roy_master.record_merge_point`). Откат локальный: `git reset --hard` без push и без команд в прод.

Защиты:
- нет сохранённого SHA — откат невозможен (не угадываем);
- текущая ветка не та, в которую шла волна, — отказ;
- HEAD уже сдвинулся после мержа (чужая работа) — `stale_revision`, ничего не трогаем;
- грязное дерево — отказ, чтобы не потерять незакоммиченную работу владельца;
- повторный откат той же волны — отказ (`rolled_back_at` уже стоит).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from swarmdeck.services import roy_integrator, roy_master
from swarmdeck.wire.errors import ErrorCode, SwarmError


@dataclass(frozen=True)
class RollbackResult:
    wave_id: str
    target_branch: str
    rollback_sha: str
    head_sha: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "wave_id": self.wave_id,
            "target_branch": self.target_branch,
            "rollback_sha": self.rollback_sha,
            "head_sha": self.head_sha,
        }


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)


def _repo_root(repo: str | Path) -> Path:
    path = Path(repo).resolve()
    if not path.is_dir():
        raise SwarmError(ErrorCode.not_found, "репозиторий не найден")
    result = _git(path, "rev-parse", "--show-toplevel")
    if result.returncode != 0 or Path(result.stdout.strip()).resolve() != path:
        raise SwarmError(ErrorCode.validation_error, "нужен корень git-репозитория")
    return path


def _head(path: Path) -> str:
    result = _git(path, "rev-parse", "HEAD")
    if result.returncode != 0:
        raise SwarmError(ErrorCode.validation_error, "не удалось прочитать HEAD")
    return result.stdout.strip()


def _branch(path: Path) -> str:
    result = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    if result.returncode != 0:
        raise SwarmError(ErrorCode.validation_error, "не удалось прочитать ветку")
    return result.stdout.strip()


def _dirty(path: Path) -> bool:
    result = _git(path, "status", "--porcelain=v1", "--untracked-files=all")
    return result.returncode != 0 or bool(result.stdout.strip())


def _sha_exists(path: Path, sha: str) -> bool:
    return _git(path, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def rollback_wave(
    state_dir: Path,
    wave_id: str,
    *,
    repo: str | Path,
    expected_sha: str | None = None,
) -> RollbackResult:
    """Вернуть рабочую ветку волны к сохранённому SHA и отметить волну как откаченную."""
    path = _repo_root(repo)
    wave = roy_master.get_wave(roy_master.load_chain(state_dir), wave_id)
    if wave.base_sha is None:
        raise SwarmError(
            ErrorCode.state_conflict, "точка отката не сохранена: волна ещё не проходила гейт мержа"
        )
    if wave.rolled_back_at is not None:
        raise SwarmError(ErrorCode.state_conflict, "откат по этой волне уже выполнен")
    if not _sha_exists(path, wave.base_sha):
        raise SwarmError(ErrorCode.validation_error, "сохранённый SHA отсутствует в репозитории")

    current = _head(path)
    if wave.head_sha is not None and current != wave.head_sha:
        raise SwarmError(ErrorCode.stale_revision, "HEAD уже сдвинулся после мержа: откат небезопасен")
    if expected_sha is not None and current != expected_sha:
        raise SwarmError(ErrorCode.stale_revision, "HEAD не совпадает с ожидаемым SHA")
    current_branch = _branch(path)
    if wave.merge_branch is not None and current_branch != wave.merge_branch:
        raise SwarmError(
            ErrorCode.state_conflict,
            f"откат возможен только в ветке волны ({wave.merge_branch}), а сейчас {current_branch}",
        )
    if _dirty(path):
        raise SwarmError(ErrorCode.state_conflict, "рабочее дерево грязное: откат запрещён")

    roy_integrator.rollback_working_branch(str(path), wave.base_sha)
    new_head = _head(path)
    if new_head != wave.base_sha:
        raise SwarmError(ErrorCode.dependency_unavailable, "git reset не вернул ветку к сохранённому SHA")

    roy_master.mark_wave_rolled_back(
        state_dir,
        wave_id,
        sha=wave.base_sha,
        reason=f"откат к SHA {wave.base_sha}",
    )
    return RollbackResult(
        wave_id=wave_id,
        target_branch=wave.merge_branch or current_branch,
        rollback_sha=wave.base_sha,
        head_sha=new_head,
    )