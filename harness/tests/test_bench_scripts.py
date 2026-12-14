"""Contract tests for the bench scripts: dry-run/print-plan and exit codes.

The tests never touch the network: `--dry-run` and `--print-plan` stop before
the health gate and before any provider call.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUN_CORPUS = ROOT / "checks" / "run_corpus.sh"
MATRIX = ROOT / "scripts" / "run-bench-matrix.sh"


def _source_tree(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    (source / "harness").mkdir(parents=True)
    (source / "checks" / "corpus").mkdir(parents=True)
    shutil.copy(ROOT / "checks" / "corpus.py", source / "checks" / "corpus.py")
    shutil.copy(ROOT / "checks" / "run_can.sh", source / "checks" / "run_can.sh")
    shutil.copy(ROOT / "checks" / "corpus" / "can-corpus.json", source / "checks" / "corpus" / "can-corpus.json")
    return source


def _profile(tmp_path: Path) -> Path:
    path = tmp_path / "profile.toml"
    path.write_text(
        '[model]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "test/model"\nkey_file = "%s"\n'
        % (tmp_path / "key"), encoding="utf-8")
    (tmp_path / "key").write_text("test-key\n", encoding="utf-8")
    return path


def test_scripts_parse():
    for script in (RUN_CORPUS, MATRIX, ROOT / "checks" / "run_can.sh"):
        result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr


def test_run_corpus_dry_run_prints_the_full_plan(tmp_path):
    source = _source_tree(tmp_path)
    profile = _profile(tmp_path)
    out = tmp_path / "out"
    result = subprocess.run(
        ["bash", str(RUN_CORPUS), str(source), str(profile), str(out), "--dry-run"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "cases:    6" in result.stdout
    assert "limits:   seconds=240 steps=8" in result.stdout
    assert result.stdout.count("    - model ") + result.stdout.count("    - model+mini ") == 6
    assert not out.exists()


def test_run_corpus_dry_run_honours_profile_and_scenario_filters(tmp_path):
    source = _source_tree(tmp_path)
    profile = _profile(tmp_path)
    result = subprocess.run(
        ["bash", str(RUN_CORPUS), str(source), str(profile), str(tmp_path / "out"),
         "--profile", "model", "--scenario", "CAN-02", "--dry-run"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "cases:    1" in result.stdout
    assert "model CAN-02" in result.stdout


@pytest.mark.parametrize(("args", "message"), [
    (["--profile", "bogus"], "unknown profile"),
    (["--scenario", "CAN-09"], "unknown scenario"),
    (["--nope"], "unknown argument"),
])
def test_run_corpus_rejects_bad_arguments_with_exit_2(tmp_path, args, message):
    source = _source_tree(tmp_path)
    profile = _profile(tmp_path)
    result = subprocess.run(
        ["bash", str(RUN_CORPUS), str(source), str(profile), str(tmp_path / "out"), *args],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert message in result.stderr


def test_run_corpus_rejects_a_missing_profile_with_exit_2(tmp_path):
    source = _source_tree(tmp_path)
    result = subprocess.run(
        ["bash", str(RUN_CORPUS), str(source), str(tmp_path / "missing.toml"), str(tmp_path / "out"), "--dry-run"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert "no key profile" in result.stderr


def test_matrix_print_plan_lists_suites_and_writes_nothing(tmp_path):
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=False)
    if head.returncode != 0:
        pytest.skip("not a git checkout")
    work = tmp_path / "matrix"
    result = subprocess.run(
        ["bash", str(MATRIX), str(work), "--sha", head.stdout.strip(), "--print-plan"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    expected_suites = ("core", "wheel", "server", "backend", "pg_roundtrip",
                       "frontend", "desktop_engine", "electron")
    for suite in expected_suites:
        assert suite in result.stdout
    suites_line = next(line for line in result.stdout.splitlines() if line.strip().startswith("suites:"))
    assert suites_line.split("suites:", 1)[1].split() == list(expected_suites)
    assert "tauri" not in result.stdout.lower()
    assert "TMPDIR=" in result.stdout and str(work / "tmp") in result.stdout
    assert not work.exists()


def test_matrix_rejects_a_unknown_sha(tmp_path):
    result = subprocess.run(
        ["bash", str(MATRIX), str(tmp_path / "matrix"), "--sha", "0" * 40, "--print-plan"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert "unknown commit" in result.stderr
