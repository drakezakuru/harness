"""T-20: pre-commit из tools/release не пропускает маркеры слияния в индексе и не срабатывает на одинокое `=======`."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[3] / "tools" / "release" / "pre-commit"
CHANGELOG = HOOK.parents[2] / "CHANGELOG.md"
CONFLICT = "<<<<<<< HEAD\na\n=======\nb\n>>>>>>> origin/main\n"

pytestmark = pytest.mark.skipif(shutil.which("git") is None or not HOOK.is_file(), reason="нужны git и хук")


def _run(repo: Path, name: str, body: str) -> subprocess.CompletedProcess[str]:
    (repo / name).write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", name], cwd=repo, check=True)
    return subprocess.run(["bash", str(HOOK)], cwd=repo, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


def test_a_staged_conflict_is_refused_and_named(repo):
    result = _run(repo, "CHANGELOG.md", CONFLICT)
    assert result.returncode == 1 and "CHANGELOG.md" in result.stderr


def test_a_markdown_underline_is_not_a_conflict(repo):
    assert _run(repo, "notes.md", "Заголовок\n=======\nтекст\n").returncode == 0


def test_only_one_side_marker_is_not_a_conflict(repo):
    assert _run(repo, "one.txt", "<<<<<<< похоже на маркер, но пары нет\n").returncode == 0


def test_the_committed_changelog_has_no_markers():
    text = CHANGELOG.read_text(encoding="utf-8")
    assert not [ln for ln in text.splitlines() if ln.startswith(("<<<<<<<", ">>>>>>>")) or ln == "======="]
