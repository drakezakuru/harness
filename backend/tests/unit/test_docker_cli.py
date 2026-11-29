"""DockerCli на поддельном `docker` (скрипт в tmp): ссылки, состояния, лимиты вывода, срок ожидания, чистка секретов в логах."""

import json
import stat
import sys

import pytest

from swarmdeck.runtime.containers import (
    ContainerCommandTimeout,
    ContainerRuntimeError,
    ContainerState,
    DockerCli,
)

REF = "a" * 64


def fake_docker(tmp_path, script: str) -> str:
    path = tmp_path / "docker"
    path.write_text(f"#!{sys.executable}\nimport sys, json, time\nargs = sys.argv[1:]\n{script}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def state(status="running", exit_code=0, oom=False):
    return json.dumps({"Status": status, "ExitCode": exit_code, "OOMKilled": oom})


def cli(tmp_path, script, **kw):
    return DockerCli(binary=fake_docker(tmp_path, script), **kw)


async def test_inspect_maps_every_state_and_oom_to_the_internal_vocabulary(tmp_path):
    for payload, expected in (
        (state("running"), ContainerState("running")), (state("created"), ContainerState("created")),
        (state("exited", 3), ContainerState("exited", 3)), (state("dead", 137), ContainerState("exited", 137)),
        (state("exited", 137, oom=True), ContainerState("oom", 137)),
    ):
        runtime = cli(tmp_path, f"print({payload!r})")
        assert await runtime.inspect(REF) == expected


async def test_inspect_of_a_missing_container_is_missing_and_any_other_failure_is_an_error(tmp_path):
    missing = cli(tmp_path, "sys.stderr.write('Error: No such container: x'); sys.exit(1)")
    assert await missing.inspect(REF) == ContainerState("missing")
    broken = cli(tmp_path, "sys.stderr.write('daemon down secret-detail'); sys.exit(1)")
    with pytest.raises(ContainerRuntimeError) as error:
        await broken.inspect(REF)
    assert "secret-detail" not in str(error.value)  # вывод docker наружу не попадает


@pytest.mark.parametrize("payload", ["not json", json.dumps({"Status": "paused", "ExitCode": 0}), json.dumps({"ExitCode": 0}),
                                     json.dumps({"Status": "exited", "ExitCode": "1"}), json.dumps({"Status": "exited", "ExitCode": True})])
async def test_a_garbled_or_unknown_state_is_refused(tmp_path, payload):
    with pytest.raises(ContainerRuntimeError):
        await cli(tmp_path, f"print({payload!r})").inspect(REF)


async def test_unsafe_references_and_labels_never_reach_the_cli(tmp_path):
    marker = tmp_path / "called"
    runtime = cli(tmp_path, f"open({str(marker)!r}, 'w').close(); print('x')")
    for bad in ("../etc", "a b", "", "x;rm -rf /", "-h"):
        with pytest.raises(ContainerRuntimeError):
            await runtime.inspect(bad)
        with pytest.raises(ContainerRuntimeError):
            await runtime.logs_tail(bad, 100)
    for bad in ("a b", "x;y", "label=a=b c", ""):
        with pytest.raises(ContainerRuntimeError):
            await runtime.list_by_label(bad)
    assert not marker.exists()


async def test_kill_stops_a_running_container_and_reports_only_what_the_second_inspect_shows(tmp_path):
    log = tmp_path / "log"
    script = f"""
open({str(log)!r}, 'a').write(' '.join(args) + chr(10))
if args[:2] == ['container', 'inspect']:
    stopped = 'kill' in open({str(log)!r}).read()
    print({state("exited", 137)!r} if stopped else {state("running")!r})
"""
    assert await cli(tmp_path, script).kill(REF) is True
    assert "kill " + REF in log.read_text()
    idle = cli(tmp_path / "idle" if (tmp_path / "idle").mkdir() is None else tmp_path, f"print({state('exited', 0)!r})")
    assert await idle.kill(REF) is True  # уже остановлен: ничего не убивает


async def test_remove_is_true_only_when_the_container_is_really_gone(tmp_path):
    log = tmp_path / "log"
    gone = f"""
open({str(log)!r}, 'a').write(' '.join(args) + chr(10))
removed = 'rm -f' in open({str(log)!r}).read()
if args[:2] == ['container', 'inspect']:
    if removed:
        sys.stderr.write('No such object'); sys.exit(1)
    print({state("exited")!r})
"""
    assert await cli(tmp_path, gone).remove(REF) is True
    stubborn = cli(tmp_path / "s" if (tmp_path / "s").mkdir() is None else tmp_path, f"print({state('exited')!r})")
    assert await stubborn.remove(REF) is False  # rm прошёл, но контейнер на месте


async def test_the_inventory_by_label_returns_run_ids_and_refuses_a_garbled_line(tmp_path):
    rows = [{"ID": REF, "Labels": "swarmdeck.run_id=run-1,other=x"}, {"ID": "b" * 64, "Labels": ""}]
    listed = await cli(tmp_path, "\n".join(f"print({json.dumps(r)!r})" for r in rows)).list_by_label("swarmdeck.run_id")
    assert [(i.physical_ref, i.run_id) for i in listed] == [(REF, "run-1"), ("b" * 64, None)]
    with pytest.raises(ContainerRuntimeError):
        await cli(tmp_path, "print('{\"ID\": \"short\"}')").list_by_label("swarmdeck.run_id")


async def test_start_returns_the_container_id_and_refuses_anything_else(tmp_path):
    from swarmdeck.runtime import containers

    spec_args = ["run", "-d"]
    async def start_with(output):
        runtime = cli(tmp_path, f"print({output!r})")
        original = containers.docker_run_argv
        containers.docker_run_argv = lambda spec: spec_args
        try:
            return await runtime.start(object())
        finally:
            containers.docker_run_argv = original

    assert await start_with(REF) == REF
    with pytest.raises(ContainerRuntimeError):
        await start_with("not-an-id")


async def test_logs_are_tailed_redacted_and_bounded(tmp_path):
    secret = "sk-" + "Ab3dE6gH" * 5
    runtime = cli(tmp_path, f"print('начало ' * 50); print('ключ {secret}'); sys.stderr.write('конец')")
    text = await runtime.logs_tail(REF, 120)  # лог заметно больше лимита: возвращается хвост, а не ошибка
    assert secret not in text and len(text.encode()) <= 120 and text.endswith("конец")
    short = cli(tmp_path, f"print('первая'); print('ключ {secret}'); sys.stderr.write('конец')")
    assert "…redacted…" in await short.logs_tail(REF, 1000)
    assert await runtime.logs_tail(REF, 0) == ""
    for bad in (-1, True, "10"):
        with pytest.raises(ValueError):
            await runtime.logs_tail(REF, bad)


async def test_a_slow_cli_times_out_and_an_oversized_output_is_refused(tmp_path):
    with pytest.raises(ContainerCommandTimeout):
        await cli(tmp_path, "time.sleep(30)", timeout_s=0.3).inspect(REF)
    with pytest.raises(ContainerRuntimeError):
        await cli(tmp_path, "print('x' * 100000)", output_limit=1000).inspect(REF)
    with pytest.raises(ContainerRuntimeError):
        await DockerCli(binary=str(tmp_path / "нет-такого-docker")).inspect(REF)
