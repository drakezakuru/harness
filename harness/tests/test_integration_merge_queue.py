"""RS-MERGE-QUEUE: мост политик слияния в общий прогон harness-тестов.

Основные проверки живут в `deploy/harness-autopilot/test_integration.py`; здесь
проверяется, что та же политиka импортируется и работает из стека harness.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

POLICY = (
    Path(__file__).resolve().parents[2]
    / "deploy"
    / "harness-autopilot"
    / "integration_policy.py"
)

spec = importlib.util.spec_from_file_location("integration_policy", POLICY)
assert spec is not None and spec.loader is not None
policy = importlib.util.module_from_spec(spec)
sys.modules["integration_policy"] = policy
spec.loader.exec_module(policy)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def scenario(tmp_path: Path, kind: str) -> Path:
    repo = tmp_path / kind
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "master")
    git(repo, "config", "user.email", "mq@example.test")
    git(repo, "config", "user.name", "mq-test")
    (repo / "f.txt").write_text("a\nb\nc\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    git(repo, "checkout", "-qb", "autopilot/TEST")
    if kind == "clean":
        (repo / "extra.txt").write_text("extra", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "clean")
    elif kind == "conflict":
        (repo / "f.txt").write_text("a\nBRANCH\nc\n", encoding="utf-8")
        git(repo, "commit", "-qam", "conflict")
        git(repo, "checkout", "-q", "master")
        (repo / "f.txt").write_text("a\nMASTER\nc\n", encoding="utf-8")
        git(repo, "commit", "-qam", "master")
    elif kind == "rename":
        (repo / "f.txt").write_text("a\nEDIT\nc\n", encoding="utf-8")
        git(repo, "commit", "-qam", "edit")
        git(repo, "checkout", "-q", "master")
        git(repo, "mv", "f.txt", "renamed.txt")
        git(repo, "commit", "-qm", "rename")
    else:
        raise ValueError(kind)
    git(repo, "checkout", "-q", "master")
    return repo


def test_harness_stack_preflight_clean(tmp_path: Path):
    repo = scenario(tmp_path, "clean")
    result = policy.preflight(repo, "master", "autopilot/TEST")
    assert (result.code, result.files) == (0, ())
    assert policy.status_clean(repo)


def test_harness_stack_preflight_conflict(tmp_path: Path):
    repo = scenario(tmp_path, "conflict")
    result = policy.preflight(repo, "master", "autopilot/TEST")
    assert (result.code, result.files) == (1, ("f.txt",))
    assert policy.status_clean(repo)


def test_harness_stack_preflight_rename(tmp_path: Path):
    repo = scenario(tmp_path, "rename")
    result = policy.preflight(repo, "master", "autopilot/TEST")
    assert (result.code, result.files) == (0, ())
    assert policy.status_clean(repo)
