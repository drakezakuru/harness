"""AGENT-06 (T06-A…E) на подставных CLI: последовательный fallback, результат обязателен, окружение без секретов, отмена дерева."""

import asyncio
import os
import sys
import textwrap
from pathlib import Path

import pytest

from swarmdeck.agents.adapters.base import CliSpec, ExitKind, build_env, run_chain, run_cli
from swarmdeck.agents.adapters.registry import parse_chain
from swarmdeck.wire.errors import SwarmError

PY = sys.executable


def script(tmp_path: Path, name: str, body: str) -> CliSpec:
    path = tmp_path / f"{name}.py"
    path.write_text(textwrap.dedent(body))
    return CliSpec(name, (PY, str(path)), timeout_s=20.0)


@pytest.fixture
def work(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    goal = workdir / "goal.md"
    goal.write_text("цель")
    return workdir, goal


def env_for(workdir, **extra):
    return build_env(extra, base={"PATH": os.environ.get("PATH", ""), "SECRET_TOKEN": "must-not-leak", "OPENAI_API_KEY": "sk-leak"}, workdir=workdir)


async def test_a_failed_first_cli_hands_over_to_the_next_only_after_its_tree_is_gone(tmp_path, work):
    workdir, goal = work
    first = script(tmp_path, "first", f"""
        import os, subprocess, sys, time
        child = subprocess.Popen([{PY!r}, "-c", "import time; time.sleep(60)"])
        open({str(workdir / 'child.pid')!r}, "w").write(str(child.pid))
        sys.exit(3)
    """)
    second = script(tmp_path, "second", f"""
        import os
        # писатель один: потомок первого уже не существует
        pid = int(open({str(workdir / 'child.pid')!r}).read())
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        open({str(workdir / 'out.txt')!r}, "w").write("alive" if alive else "gone")
    """)
    second = CliSpec(second.name, second.argv, 20.0, ("out.txt",))
    report = await run_chain([first, second], workdir=workdir, goal_file=goal, env=env_for(workdir))
    assert [r.kind for r in report.results] == [ExitKind.nonzero, ExitKind.ok] and report.outcome == "completed"
    assert (workdir / "out.txt").read_text() == "gone" and all(r.descendants_gone for r in report.results)


async def test_an_unresolved_external_effect_stops_the_chain_for_reconciliation(tmp_path, work):
    workdir, goal = work
    first = script(tmp_path, "first", "import sys; sys.exit(1)")
    second = script(tmp_path, "second", f"open({str(workdir / 'second.ran')!r}, 'w').write('x')")

    async def unresolved():
        return True

    report = await run_chain([first, second], workdir=workdir, goal_file=goal, env=env_for(workdir), unresolved_effects=unresolved)
    assert report.outcome == "waiting_reconcile" and len(report.results) == 1 and not (workdir / "second.ran").exists()


async def test_exit_zero_without_the_required_result_is_partial_not_completed(tmp_path, work):
    workdir, goal = work
    spec = script(tmp_path, "quiet", "pass")
    spec = CliSpec(spec.name, spec.argv, 20.0, ("report.md",))
    report = await run_chain([spec, spec], workdir=workdir, goal_file=goal, env=env_for(workdir))
    assert report.outcome == "partial" and len(report.results) == 1 and report.results[0].outputs_missing == ("report.md",)
    (workdir / "outside.txt").write_text("x")
    (workdir / "report.md").symlink_to(workdir.parent / "nothing")  # ссылка в никуда результатом не считается
    again = await run_cli(spec, workdir=workdir, goal_file=goal, env=env_for(workdir))
    assert again.outputs_missing == ("report.md",)


async def test_the_environment_has_no_server_secrets_and_the_output_tail_has_no_keys(tmp_path, work):
    workdir, goal = work
    spec = script(tmp_path, "probe", """
        import os
        print("SECRET_TOKEN=" + str(os.environ.get("SECRET_TOKEN")), "OPENAI=" + str(os.environ.get("OPENAI_API_KEY")))
        print("scoped=" + os.environ["SWARMDECK_RUN_TOKEN"], "home=" + os.environ["HOME"])
        print("leak sk-" + "a1B2" * 8)
    """)
    result = await run_cli(spec, workdir=workdir, goal_file=goal, env=env_for(workdir, SWARMDECK_RUN_TOKEN="scoped-" + "run-token"))
    assert result.kind is ExitKind.ok
    assert "SECRET_TOKEN=None" in result.tail and "OPENAI=None" in result.tail and "must-not-leak" not in result.tail
    assert "scoped=scoped-run-token" in result.tail and f"home={workdir}" in result.tail
    assert "a1B2a1B2" not in result.tail and "…redacted…" in result.tail


async def test_cancel_stops_the_cli_and_every_descendant(tmp_path, work):
    workdir, goal = work
    spec = script(tmp_path, "hang", f"""
        import subprocess, time
        child = subprocess.Popen([{PY!r}, "-c", "import time; time.sleep(120)"])
        grand = subprocess.Popen(["sleep", "120"])
        open({str(workdir / 'pids')!r}, "w").write(f"{{child.pid}} {{grand.pid}}")
        time.sleep(120)
    """)
    cancel = asyncio.Event()
    task = asyncio.create_task(run_cli(spec, workdir=workdir, goal_file=goal, env=env_for(workdir), cancel=cancel))
    for _ in range(100):
        if (workdir / "pids").exists() and (workdir / "pids").read_text().count(" "):
            break
        await asyncio.sleep(0.05)
    cancel.set()
    result = await asyncio.wait_for(task, 20)
    assert result.kind is ExitKind.cancelled and result.descendants_gone
    for pid in map(int, (workdir / "pids").read_text().split()):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


async def test_a_timeout_kills_the_tree_and_a_missing_binary_is_a_spawn_failure(tmp_path, work):
    workdir, goal = work
    slow = script(tmp_path, "slow", "import time; time.sleep(60)")
    slow = CliSpec(slow.name, slow.argv, 0.5)
    assert (await run_cli(slow, workdir=workdir, goal_file=goal, env=env_for(workdir))).kind is ExitKind.timeout
    nothing = CliSpec("ghost", (str(tmp_path / "no-such-binary"),))
    assert (await run_cli(nothing, workdir=workdir, goal_file=goal, env=env_for(workdir))).kind is ExitKind.spawn_failed
    report = await run_chain([nothing, slow], workdir=workdir, goal_file=goal, env=env_for(workdir), cancel=asyncio.Event())
    assert [r.kind for r in report.results] == [ExitKind.spawn_failed, ExitKind.timeout] and report.outcome == "failed"


def test_the_chain_config_is_parsed_strictly_in_the_owners_order():
    good = {"zcode": {"argv": ["/bin/zcode", "{goal_file}"]}, "opencode": {"argv": ["opencode", "run"], "timeout_s": 60, "required_outputs": ["report.md"]}}
    specs = parse_chain(good)
    assert [s.name for s in specs] == ["opencode", "zcode"] and specs[0].required_outputs == ("report.md",)
    for bad in (
        {"claude": {"argv": ["x"]}}, {"opencode": {"argv": []}}, {"opencode": {"argv": "opencode run"}}, {"opencode": {"argv": ["x"], "shell": True}},
        {"opencode": {"argv": ["x"], "timeout_s": 0}}, {"opencode": {"argv": ["x"], "required_outputs": ["../etc/passwd"]}},
        {"opencode": {"argv": ["x"], "required_outputs": ["/abs"]}}, {"opencode": {"argv": ["a\x00b"]}},
    ):
        with pytest.raises(SwarmError):
            parse_chain(bad)


async def test_a_child_that_left_for_its_own_session_does_not_outlive_the_cli(tmp_path, work):
    workdir, goal = work
    spec = script(tmp_path, "detach", f"""
        import subprocess, sys
        child = subprocess.Popen([{PY!r}, "-c", "import time; time.sleep(120)"], start_new_session=True)
        open({str(workdir / 'detached.pid')!r}, "w").write(str(child.pid))
        sys.exit(2)
    """)
    result = await run_cli(spec, workdir=workdir, goal_file=goal, env=env_for(workdir))
    assert result.kind is ExitKind.nonzero and result.code == 2 and result.descendants_gone
    pid = int((workdir / "detached.pid").read_text())
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_cancelling_the_coroutine_itself_stops_the_cli_and_its_tree(tmp_path, work):
    workdir, goal = work
    spec = script(tmp_path, "hang2", f"""
        import subprocess, time
        child = subprocess.Popen([{PY!r}, "-c", "import time; time.sleep(120)"])
        open({str(workdir / 'pids2')!r}, "w").write(f"{{child.pid}}")
        time.sleep(120)
    """)
    task = asyncio.create_task(run_cli(spec, workdir=workdir, goal_file=goal, env=env_for(workdir)))
    for _ in range(100):
        if (workdir / "pids2").exists() and (workdir / "pids2").read_text():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pid = int((workdir / "pids2").read_text())
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_a_chain_written_by_the_owner_cannot_start_a_shell_or_a_generic_interpreter():
    import pytest

    from swarmdeck.agents.adapters.registry import forbid_generic_programs, parse_chain
    from swarmdeck.wire.errors import SwarmError

    for program in ("sh", "/bin/bash", "python3", "/usr/bin/env", "perl", "NODE"):
        with pytest.raises(SwarmError):
            forbid_generic_programs(parse_chain({"opencode": {"argv": [program, "-c", "id"]}}))
    forbid_generic_programs(parse_chain({"opencode": {"argv": ["swarmdeck-opencode", "kimi-k3", "{goal_file}"]}}))
    parse_chain({"opencode": {"argv": ["python3", "stub.py"]}})  # чтение существующего файла и тестовые заглушки не затронуты
