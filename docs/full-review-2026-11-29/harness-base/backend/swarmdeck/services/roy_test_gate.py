"""Тестовый гейт волны: unit + integration, красный прогон блокирует мерж и метит волну `failed`.

Гейт — тонкая обвязка над `roy_integrator.integrate_branches` и `roy_master`:

- команды по умолчанию — pytest по `backend/tests/unit` и `backend/tests/integration`;
- тесты запускаются на слитом дереве внутри `integrate_branches`; красный результат откатывает
  merge и не даёт закоммитить;
- SHA до/после мержа сохраняются в волне (`roy_master.record_merge_point`) — это точка отката;
- красный результат переводит живую волну в `failed` (`roy_master.fail_wave`).

Dry-run идёт тем же путём, но в одноразовом worktree: волну не трогает и SHA не пишет.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from swarmdeck.services import roy_integrator, roy_master

UNIT_TESTS = "backend/tests/unit"
INTEGRATION_TESTS = "backend/tests/integration"
DEFAULT_PYTHON = "/opt/testvenv/bin/python"


def test_python(explicit: str | None = None) -> str:
    return explicit or os.environ.get("SWARMDECK_TEST_PYTHON", "").strip() or DEFAULT_PYTHON


def gate_commands(python: str | None = None, *, timeout: int = roy_integrator.DEFAULT_TEST_TIMEOUT) -> list[roy_integrator.TestCommand]:
    """Unit, затем integration; отдельный disk scratch и namespace выделяет интегратор."""
    interpreter = test_python(python)
    return [
        roy_integrator.TestCommand((interpreter, "-m", "pytest", UNIT_TESTS, "-q"), timeout=timeout),
        roy_integrator.TestCommand((interpreter, "-m", "pytest", INTEGRATION_TESTS, "-q"), timeout=timeout),
    ]


def gate_env() -> dict[str, str]:
    """PYTHONPATH под фактическое дерево: `{repo}` подставляет `roy_integrator` (важно для dry-run)."""
    return {"PYTHONPATH": "{repo}/backend:{repo}"}


def failed_jobs(outcomes: Iterable[roy_integrator.MergeOutcome]) -> tuple[str, ...]:
    """Заявки, которые гейт остановил: красные тесты или откат по красным тестам."""
    return tuple(
        outcome.job_id
        for outcome in outcomes
        if outcome.status in (roy_integrator.ROLLED_BACK, roy_integrator.SKIPPED_TESTS)
        or outcome.status == roy_integrator.DRY_RUN_TESTS_FAILED
        or any(not bool(test.get("passed")) for test in outcome.tests)
    )


def integrate_with_gate(
    state_dir: Path,
    wave_id: str,
    repo: str,
    target_branch: str,
    candidates: Iterable[roy_integrator.BranchCandidate],
    *,
    python: str | None = None,
    dry_run: bool = False,
    timeout: int = roy_integrator.DEFAULT_TEST_TIMEOUT,
    enforce_zone_exclusivity: bool = False,
    before_sha: str | None = None,
    commit_prefix: str = "Integrate",
    commands: Sequence[roy_integrator.TestCommand | Sequence[str]] | None = None,
) -> roy_integrator.IntegrateResult:
    """Мерж с unit+integration гейтом; красный тест блокирует мерж и переводит волну в `failed`.

    `commands` — явная замена гейта (тесты интегратора); по умолчанию unit + integration.
    """
    gate = list(commands) if commands is not None else gate_commands(python, timeout=timeout)
    result = roy_integrator.integrate_branches(
        repo,
        target_branch,
        candidates,
        gate,
        before_sha=before_sha,
        enforce_zone_exclusivity=enforce_zone_exclusivity,
        test_env=gate_env(),
        commit_prefix=commit_prefix,
        dry_run=dry_run,
    )
    if dry_run:
        return result

    red = failed_jobs(result.outcomes)
    if result.outcomes and (result.after_sha != result.before_sha or red):
        roy_master.record_merge_point(
            state_dir,
            wave_id,
            base_sha=result.before_sha,
            head_sha=result.after_sha,
            target_branch=target_branch,
        )
    if red:
        wave = roy_master.get_wave(roy_master.load_chain(state_dir), wave_id)
        if wave.status in (roy_master.PENDING, roy_master.RUNNING, roy_master.COLLECTED):
            roy_master.fail_wave(
                state_dir,
                wave_id,
                reason=("тестовый гейт красный: " + ", ".join(red))[: roy_master.MAX_REASON_CHARS],
            )
    return result


def as_report(result: roy_integrator.IntegrateResult) -> dict[str, Any]:
    """JSON-представление протокола гейта (для CLI/API)."""
    return result.as_dict()


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m swarmdeck.services.roy_test_gate --repo ... --wave ...` — dry-run по умолчанию."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="roy-wave-gate", description="Dry-run мержа волны с тестовым гейтом")
    parser.add_argument("--repo", required=True, help="корень git-репозитория")
    parser.add_argument("--state-dir", required=True, type=Path, help="каталог roy-chain.json")
    parser.add_argument("--wave", required=True, help="wave_id")
    parser.add_argument("--target", default="main", help="целевая ветка (по умолчанию main)")
    parser.add_argument("--branch", action="append", default=[], help="ветка заявки; можно несколько")
    parser.add_argument("--job", action="append", default=[], help="job_id; по умолчанию имя ветки без roy/")
    parser.add_argument("--apply", action="store_true", help="выполнить мерж; без флага — dry-run")
    args = parser.parse_args(list(argv) if argv is not None else None)
    candidates = []
    for index, branch in enumerate(args.branch):
        job_id = args.job[index] if index < len(args.job) else branch.removeprefix("roy/").replace("/", "-")
        candidates.append(roy_integrator.BranchCandidate(job_id=job_id, branch=branch))
    result = integrate_with_gate(
        args.state_dir,
        args.wave,
        args.repo,
        args.target,
        candidates,
        dry_run=not args.apply,
    )
    print(json.dumps(as_report(result), ensure_ascii=False, sort_keys=True))
    return 0 if result.all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))