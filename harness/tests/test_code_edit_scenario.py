"""S135-18 (EDIT-01): fixture, prepare/evaluate, second chance, sandbox, diff guard.

No model, network or Docker daemon is required: the CLI is a local fake script
and Docker cases either check the explicit `sandbox_unavailable` path or skip.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from checks import code_edit, corpus

ROOT = Path(__file__).resolve().parents[2]
RUN_CORPUS = ROOT / "checks" / "run_corpus.sh"
REFERENCE = ROOT / "checks" / "fixtures" / "code-edit" / "reference" / "calc.py"

pytestmark = pytest.mark.skipif(not code_edit.git_available(), reason="git is required for EDIT-01")


def _prepare(tmp_path: Path, name: str = "work") -> tuple[Path, dict]:
    work = tmp_path / name
    result = code_edit.prepare(work)
    assert result["passed"] is True, result
    assert result["reason"] == "ok"
    assert result["details"]["tests_initial"]["passed"] is False
    return work, result


def _fake_cli(tmp_path: Path, *, succeed_at: int) -> tuple[list[str], Path, Path]:
    """A local stand-in for `harness run`: copies the reference on one call."""
    state = tmp_path / "fake-state.json"
    state.write_text(json.dumps({
        "calls": 0,
        "prompts": [],
        "succeed_at": succeed_at,
        "solution": str(REFERENCE),
    }), encoding="utf-8")
    script = tmp_path / "fake_cli.py"
    script.write_text(textwrap.dedent("""
        import json
        import pathlib
        import shutil
        import sys

        state_path = pathlib.Path(sys.argv[1])
        state = json.loads(state_path.read_text(encoding="utf-8"))
        args = sys.argv[2:]
        workdir = pathlib.Path(args[args.index("--workdir") + 1])
        state["calls"] += 1
        state["prompts"].append(args[-1])
        if state["calls"] >= state["succeed_at"]:
            shutil.copyfile(state["solution"], workdir / "calc.py")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        raise SystemExit(0)
    """), encoding="utf-8")
    return [sys.executable, str(script), str(state)], state, script


def _state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_fixture_fails_before_and_passes_after_the_reference_edit(tmp_path):
    work, prepared = _prepare(tmp_path)
    shutil.copyfile(REFERENCE, work / "calc.py")
    after = code_edit.run_tests(work)
    assert after["passed"] is True and after["reason"] == "ok"
    assert "Ran 7 tests" in after["details"]["output_tail"]

    guard = code_edit.diff_guard(work, base=prepared["details"]["head"])
    assert guard["passed"] is True
    assert guard["details"]["changed"] == ["calc.py"]
    assert guard["details"]["unexpected"] == []


def test_prepare_rejects_a_non_empty_workdir(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "keep.txt").write_text("x", encoding="utf-8")
    result = code_edit.prepare(work)
    assert result["passed"] is False and result["reason"] == "workdir_not_empty"
    assert (work / "keep.txt").read_text(encoding="utf-8") == "x"


def test_evaluate_reports_the_initial_failure_without_a_second_chance(tmp_path):
    work, _ = _prepare(tmp_path)
    result = code_edit.evaluate(work, second_chance=False)
    details = result["details"]
    assert result["passed"] is False and result["reason"] == "tests_failed"
    assert details["attempts"] == 1
    assert details["tests_initial"]["passed"] is False
    assert details["tests_final"]["passed"] is False
    assert details["follow_up"] is None


def test_second_chance_fail_then_success_uses_the_test_output(tmp_path):
    work, _ = _prepare(tmp_path)
    command, state, _ = _fake_cli(tmp_path, succeed_at=1)
    result = code_edit.evaluate(work, second_chance=True, command=command)
    details = result["details"]
    assert result["passed"] is True and result["reason"] == "ok"
    assert details["attempts"] == 2
    assert details["tests_initial"]["passed"] is False
    assert details["tests_final"]["passed"] is True
    assert details["follow_up"]["passed"] is True
    calls = _state(state)
    assert calls["calls"] == 1
    follow_up = calls["prompts"][0]
    assert code_edit.PROMPT in follow_up
    assert "Тесты не прошли" in follow_up and "NotImplementedError" in follow_up


def test_second_chance_fail_then_fail_stops_after_one_retry(tmp_path):
    work, _ = _prepare(tmp_path)
    command, state, _ = _fake_cli(tmp_path, succeed_at=99)
    result = code_edit.evaluate(work, second_chance=True, command=command)
    details = result["details"]
    assert result["passed"] is False and result["reason"] == "tests_failed"
    assert details["attempts"] == 2
    assert details["tests_final"]["passed"] is False
    assert _state(state)["calls"] == 1


def test_evaluate_skips_the_second_chance_when_tests_are_already_green(tmp_path):
    work, _ = _prepare(tmp_path)
    shutil.copyfile(REFERENCE, work / "calc.py")
    command, state, _ = _fake_cli(tmp_path, succeed_at=1)
    result = code_edit.evaluate(work, second_chance=True, command=command)
    assert result["passed"] is True
    assert result["details"]["attempts"] == 1
    assert _state(state)["calls"] == 0


def test_sandbox_unavailable_is_explicit_without_a_local_fallback(tmp_path):
    missing = str(tmp_path / "no-docker-here")
    work = tmp_path / "work"
    prepared = code_edit.prepare(work, sandbox="docker", docker=missing)
    assert prepared["passed"] is False and prepared["reason"] == "sandbox_unavailable"
    assert not work.exists() or not any(work.iterdir())

    evaluated = code_edit.evaluate(tmp_path / "other", sandbox="docker", docker=missing)
    assert evaluated["passed"] is False and evaluated["reason"] == "sandbox_unavailable"

    ran = code_edit.run(tmp_path / "other", sandbox="docker", docker=missing)
    assert ran["passed"] is False and ran["reason"] == "sandbox_unavailable"


def test_docker_prefix_is_networkless_nonroot_and_readonly(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    mounts = [(tmp_path / "profile.toml", "/run/profile.toml", "ro")]
    command = code_edit._docker_prefix(
        work, docker="docker", image="python:3.14-slim", mounts=mounts,
        env={"PYTHONPATH": "/opt/src"},
    )
    assert command[0] == "docker" and "run" in command
    assert command[command.index("--network") + 1] == "none"
    assert "--read-only" in command and "--pull=never" in command
    user = command[command.index("--user") + 1]
    assert user != "0:0" and all(part.isdigit() for part in user.split(":"))
    assert f"{work}:/work:rw" in command
    assert command[-1] == "python:3.14-slim"
    assert any(item.endswith(":/run/profile.toml:ro") for item in command)


def test_diff_guard_flags_test_edits_even_when_they_are_committed(tmp_path):
    work, prepared = _prepare(tmp_path)
    test_file = work / "test_calc.py"
    test_file.write_text(test_file.read_text(encoding="utf-8") + "\n# sneaky\n", encoding="utf-8")
    code_edit._git(work, "add", "--all")
    code_edit._git(work, "commit", "-q", "-m", "hide a test edit")

    hidden = code_edit.diff_guard(work, base="HEAD")
    assert hidden["passed"] is True and hidden["details"]["changed"] == []

    guarded = code_edit.diff_guard(work, base=prepared["details"]["head"])
    assert guarded["passed"] is False and guarded["reason"] == "unexpected_changes"
    assert guarded["details"]["unexpected"] == ["test_calc.py"]


def test_diff_guard_flags_untracked_files_and_ignores_caches(tmp_path):
    work, _ = _prepare(tmp_path)
    shutil.copyfile(REFERENCE, work / "calc.py")
    (work / "__pycache__").mkdir()
    (work / "__pycache__" / "calc.cpython-314.pyc").write_bytes(b"cache")
    assert code_edit.diff_guard(work)["passed"] is True

    (work / "extra.py").write_text("print('outside the allow-list')\n", encoding="utf-8")
    guard = code_edit.diff_guard(work)
    assert guard["passed"] is False and guard["reason"] == "unexpected_changes"
    assert "extra.py" in guard["details"]["unexpected"]


def test_local_commands_are_offline_and_limits_are_time_and_steps_only(tmp_path):
    work, _ = _prepare(tmp_path)
    command, state, _ = _fake_cli(tmp_path, succeed_at=99)
    result = code_edit.run(work, command=command, prompt="prompt-marker")
    assert result["passed"] is True
    args = result["details"]["command"]
    assert "--offline" in args and "--non-interactive" in args
    assert args[-1] == "prompt-marker"
    assert not any("token" in part.lower() for part in args)
    assert _state(state)["prompts"] == ["prompt-marker"]

    route = {"base_url": "http://127.0.0.1:9/v1", "model": "test/model",
             "key_file": str(tmp_path / "key")}
    text = code_edit.build_profile_text(route, work, tmp_path / "sessions")
    limits = text.split("[limits]", 1)[1]
    assert "seconds = 240" in limits and "steps = 8" in limits
    for forbidden in ("tokens", "max_kb", "context_kb", "max_output_tokens"):
        assert forbidden not in text


def test_generated_profile_parses_with_only_time_and_step_limits(tmp_path):
    from sqwidix.config import load

    route = {
        "base_url": "http://127.0.0.1:9/v1", "model": "test/model",
        "key_file": str(tmp_path / "key"), "timeout": 230.0,
        # A20: a token ceiling from another profile must not reach EDIT-01.
        "max_output_tokens": 4096,
    }
    path = tmp_path / "profile.toml"
    path.write_text(
        code_edit.build_profile_text(route, tmp_path / "work", tmp_path / "sessions"),
        encoding="utf-8")
    cfg = load(path)
    assert (cfg.limits.seconds, cfg.limits.steps) == (240, 8)
    assert cfg.limits.seconds == 240
    assert cfg.limits.steps == 8
    assert cfg.model.timeout == 230.0
    assert str(cfg.workspace.root) == str(tmp_path / "work")


def test_local_mode_makes_no_network_calls(tmp_path, monkeypatch):
    def no_network(*_args, **_kwargs):
        raise AssertionError("local mode must not open a socket")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    work, _ = _prepare(tmp_path)
    command, _, _ = _fake_cli(tmp_path, succeed_at=1)
    result = code_edit.evaluate(work, command=command)
    assert result["passed"] is True


def _run_case_fixture(tmp_path: Path) -> tuple[dict, Path]:
    work = tmp_path / "source"
    (work / "harness" / "src" / "harness").mkdir(parents=True)
    (work / "harness" / "src" / "harness" / "__init__.py").write_text(
        '__version__ = "0.1.5"\n', encoding="utf-8")
    key_file = tmp_path / "key"
    key_file.write_text("synthetic-fixture-marker\n", encoding="utf-8")
    profile = tmp_path / "profile.toml"
    profile.write_text(
        '[model]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "test/model"\n'
        f'key_file = "{key_file}"\n', encoding="utf-8")
    command, state, _ = _fake_cli(tmp_path, succeed_at=2)
    result = code_edit.run_case(
        tmp_path / "case", profile=profile, command=command, source_dir=work,
        test_timeout=60,
    )
    return result, state


def test_run_case_reports_second_chance_through_corpus_json(tmp_path):
    result, state = _run_case_fixture(tmp_path)
    assert result["passed"] is True, result
    assert _state(state)["calls"] == 2

    case = tmp_path / "case"
    report = json.loads((case / "result.json").read_text(encoding="utf-8"))
    assert report["scenario"] == "EDIT-01"
    assert report["attempts"] == 2
    assert report["tests_initial"]["passed"] is False
    assert report["tests_final"]["passed"] is True
    assert report["diff_guard"]["passed"] is True
    assert report["artifact_check"]["passed"] is True
    assert report["artifact"]["path"].endswith("calc.py")
    assert report["artifact"]["sha256"]
    assert report["edit"]["scenario"] == "EDIT-01"
    assert report["limits"] == {"seconds": 240, "steps": 8}

    meta = json.loads((case / "code_edit.json").read_text(encoding="utf-8"))
    assert meta["baseline"] == meta["prepared"]["details"]["head"]
    assert meta["follow_up"]["passed"] is True
    for name in ("code_edit.json", "result.json", "run.json", "profile.toml", "outcome.txt"):
        assert "synthetic-fixture-marker" not in (case / name).read_text(encoding="utf-8")


def test_run_case_records_docker_unavailable_as_an_explicit_status(tmp_path):
    profile = _profile(tmp_path)
    result = code_edit.run_case(
        tmp_path / "case", profile=profile, sandbox="docker",
        docker=str(tmp_path / "no-docker-here"),
    )
    assert result["passed"] is False and result["reason"] == "sandbox_unavailable"
    report = json.loads((tmp_path / "case" / "result.json").read_text(encoding="utf-8"))
    assert report["sandbox"] == "docker"
    assert report["artifact_check"]["reason"] == "sandbox_unavailable"
    assert report["artifact_check"]["passed"] is False


def test_corpus_report_renders_the_edit_artifacts(tmp_path):
    _run_case_fixture(tmp_path)
    result = json.loads((tmp_path / "case" / "result.json").read_text(encoding="utf-8"))
    line = corpus.render_report(result)
    assert "EDIT-01" in line and "attempts=2" in line
    assert "diff_guard=ok" in line and "sandbox=local" in line


def test_corpus_summary_keeps_old_rows_and_reads_the_edit_case(tmp_path):
    _run_case_fixture(tmp_path)
    summary = corpus.collect_summary(tmp_path)
    assert summary["errors"] == []
    row = next(row for row in summary["rows"] if row["case"] == "case")
    assert row["scenario"] == "EDIT-01"
    assert row["artifact_passed"] is True
    assert row["artifact_reason"] == "ok"
    # The legacy journal columns stay exactly as before; edit data is additive.
    assert set(corpus.SUMMARY_FIELDS) == {
        "case", "sha", "scenario", "profile", "variant", "captured_at", "cli_exit",
        "stop_reason", "protocol_errors", "empty_replies", "artifact_passed",
        "artifact_reason", "steps", "input_tokens", "output_tokens", "unknown_usage_calls",
    }


def _source_tree(tmp_path: Path) -> Path:
    source = tmp_path / "source-tree"
    (source / "harness").mkdir(parents=True)
    (source / "checks" / "corpus").mkdir(parents=True)
    for name in ("corpus.py", "run_can.sh", "code_edit.py", "run_corpus.sh"):
        shutil.copy(ROOT / "checks" / name, source / "checks" / name)
    shutil.copy(ROOT / "checks" / "corpus" / "can-corpus.json",
                source / "checks" / "corpus" / "can-corpus.json")
    shutil.copytree(ROOT / "checks" / "fixtures" / "code-edit",
                    source / "checks" / "fixtures" / "code-edit")
    return source


def _profile(tmp_path: Path) -> Path:
    key = tmp_path / "key"
    key.write_text("test-key\n", encoding="utf-8")
    path = tmp_path / "profile.toml"
    path.write_text(
        '[model]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "test/model"\n'
        f'key_file = "{key}"\n', encoding="utf-8")
    return path


def test_run_corpus_dry_run_accepts_edit_01(tmp_path):
    source = _source_tree(tmp_path)
    profile = _profile(tmp_path)
    result = subprocess.run(
        ["bash", str(RUN_CORPUS), str(source), str(profile), str(tmp_path / "out"),
         "--scenario", "EDIT-01", "--dry-run"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "cases:    1" in result.stdout
    assert "model EDIT-01" in result.stdout
    assert "sandbox:  local" in result.stdout
    assert not (tmp_path / "out").exists()


def test_run_corpus_rejects_a_second_profile_for_edit_01(tmp_path):
    source = _source_tree(tmp_path)
    profile = _profile(tmp_path)
    result = subprocess.run(
        ["bash", str(RUN_CORPUS), str(source), str(profile), str(tmp_path / "out"),
         "--scenario", "EDIT-01", "--profile", "model+mini", "--dry-run"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert "EDIT-01 runs once with profile model" in result.stderr


def test_run_corpus_rejects_an_unknown_sandbox(tmp_path):
    source = _source_tree(tmp_path)
    profile = _profile(tmp_path)
    result = subprocess.run(
        ["bash", str(RUN_CORPUS), str(source), str(profile), str(tmp_path / "out"),
         "--scenario", "EDIT-01", "--sandbox", "chroot", "--dry-run"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert "unknown sandbox" in result.stderr


@pytest.mark.skipif(not code_edit.docker_available(), reason="docker daemon not available")
def test_docker_sandbox_runs_the_fixture_when_available(tmp_path):
    work = tmp_path / "work"
    prepared = code_edit.prepare(work, sandbox="docker")
    assert prepared["passed"] is True
    shutil.copyfile(REFERENCE, work / "calc.py")
    assert code_edit.run_tests(work, sandbox="docker")["passed"] is True


def test_block_unexpected_changes_before_evaluation_and_report(tmp_path, monkeypatch):
    case = tmp_path / "case"
    work, prepared = _prepare(case)
    (case / "code_edit.json").write_text(json.dumps({"baseline": prepared["head"]}))
    (work / "README.md").write_text("Updated example\n")
    code_edit._git(work, "add", "README.md")
    code_edit._git(work, "commit", "-qm", "document example")
    real_process = code_edit._run_process

    def git_only(cmd, **kwargs):
        assert cmd[0] == "git", "unexpected changes must stop tests and model retries"
        return real_process(cmd, **kwargs)

    monkeypatch.setattr(code_edit, "_run_process", git_only)
    evaluation = code_edit.evaluate(work, command=["unused"])
    assert evaluation["reason"] == "unexpected_changes"
    assert evaluation["attempts"] == 1 and evaluation["follow_up"] is None
    report = corpus.collect_case(case, "EDIT-01")
    assert report["artifact_check"]["reason"] == "unexpected_changes"
    assert report["diff_guard"]["unexpected"] == ["README.md"]
    assert report["artifact"]["sha256"] is None and report["artifact"]["bytes"] is None


def test_recheck_before_follow_up_and_before_final_tests(tmp_path, monkeypatch):
    work, _ = _prepare(tmp_path)
    original = code_edit.run_tests
    calls = []

    def tests(*args, **kwargs):
        calls.append("test")
        result = original(*args, **kwargs)
        (work / "notes.txt").write_text("example")
        return result

    def retry(*args, **kwargs):
        calls.append("retry")
        (work / "notes.txt").write_text("example")
        return {"passed": True, "reason": "ok"}

    monkeypatch.setattr(code_edit, "run", retry)
    monkeypatch.setattr(code_edit, "run_tests", tests)
    assert code_edit.evaluate(work, command=["unused"])["reason"] == "unexpected_changes"
    assert calls == ["test"]
    (work / "notes.txt").unlink()
    monkeypatch.setattr(code_edit, "run_tests", original)
    result = code_edit.evaluate(work, command=["unused"])
    assert result["reason"] == "unexpected_changes" and result["attempts"] == 2
    assert result["tests_final"]["reason"] == "unexpected_changes"
    assert calls == ["test", "retry"]


def test_missing_local_image_is_not_a_test_failure(tmp_path, monkeypatch):
    calls = []

    def local_probe(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1)

    monkeypatch.setattr(shutil, "which", lambda binary: binary)
    monkeypatch.setattr(subprocess, "run", local_probe)
    result = code_edit.prepare(tmp_path / "work", sandbox="docker", image="fixture:absent")
    assert result["reason"] == "sandbox_unavailable"
    assert len(calls) == 1 and calls[0][1:3] == ["image", "inspect"]
    assert calls[0][-1] == "fixture:absent"
    assert not (tmp_path / "work").exists()


def test_image_disappearing_after_preflight_never_retries(tmp_path, monkeypatch):
    work, _ = _prepare(tmp_path)
    monkeypatch.setattr(code_edit, "docker_available", lambda *args: True)
    real_process = code_edit._run_process
    launches = []

    def local_process(cmd, **kwargs):
        if cmd[0] == "git":
            return real_process(cmd, **kwargs)
        assert cmd[0] == "docker" and "--pull=never" in cmd
        launches.append(cmd)
        return {"command": cmd, "exit_code": 125, "timed_out": False,
                "duration_s": 0.0, "stdout_tail": "", "stderr_tail": "",
                "reason": "exit_nonzero"}

    monkeypatch.setattr(code_edit, "_run_process", local_process)
    result = code_edit.evaluate(work, sandbox="docker", command=["unused"])
    assert result["reason"] == "sandbox_unavailable"
    assert result["attempts"] == 1 and result["follow_up"] is None
    assert len(launches) == 1


def test_corpus_checks_sandbox_before_provider(tmp_path):
    source = _source_tree(tmp_path)
    profile = tmp_path / "empty.toml"
    profile.write_text("")
    tools = tmp_path / "bin"
    tools.mkdir()
    # Only local shell utilities are present. Neither Docker nor a provider can run.
    for name in ("date", "mkdir", "tee", "tr", "cut", "timeout"):
        (tools / name).symlink_to(shutil.which(name))
    out = tmp_path / "out"
    proc = subprocess.run(
        [shutil.which("bash"), str(RUN_CORPUS), str(source), str(profile), str(out),
         "--scenario", "EDIT-01", "--sandbox", "docker", "--python", sys.executable],
        env={"PATH": str(tools), "SQWIDIX_CAN_SHA": "fixture", "SQWIDIX_LLM_HEALTH": "1"},
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 1
    log = (out / "orchestrator.log").read_text()
    assert "reason=sandbox_unavailable" in log
    assert "provider_unavailable" not in log
