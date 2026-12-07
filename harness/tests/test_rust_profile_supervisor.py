"""H-RUST-PROFILE: тесты профилировщика супервизора и паритета launchers.

Паритет: профилируемый ``PythonLauncher`` обязан собирать ровно тот argv, что адаптер
(``adapters/base.py::_argv``), и удовлетворять контракту мини-init (код выхода, отказ запуска,
уничтожение потомков, SIGTERM). Targeted Rust-кандидат регистрируется в ``LAUNCHERS`` и обязан
пройти этот же набор без ослабления тестов. Профилировщик также прогоняется настоящим CLI-путём.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sqwidix import rust_profile as prof

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="нужны /proc и PR_SET_CHILD_SUBREAPER")


@pytest.fixture(scope="module", autouse=True)
def build_rust_supervisor(tmp_path_factory: pytest.TempPathFactory):
    """Собрать Rust-прототип во временный каталог, чтобы тесты не зависели от бинарника в git."""
    if prof.rust_binary_path() is not None or shutil.which("rustc") is None:
        yield
        return
    dest = tmp_path_factory.mktemp("rust_supervisor") / "rust_supervisor"
    built = prof.build_rust_supervisor(dest)
    if built is None:
        yield
        return
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SQWIDIX_RUST_SUPERVISOR_BIN", str(built))
        yield


def _report(**over: object) -> prof.ProfileReport:
    few = prof.Timing.from_samples([10.0, 11.0, 12.0])
    params = {
        "idle": prof.ScenarioMem(0, 18000, 10000, 18000, 10000, 0, 0),
        "jobs2": prof.ScenarioMem(2, 50000, 23000, 50000, 23000, 16000, 6300),
        "jobs4": prof.ScenarioMem(4, 100000, 46000, 100000, 46000, 20500, 8850),
        "cold_direct": few,
        "cold_supervised": few,
        "schedule_direct": few,
        "schedule_supervised": few,
        "throughput_direct_per_s": 30.0,
        "throughput_supervised_per_s": 30.0,
    }
    params.update(over)
    return prof.ProfileReport(**params)


# --- чистые функции ----------------------------------------------------------


def test_percentile_interpolates_and_handles_edges():
    values = [float(i) for i in range(1, 101)]
    assert prof.percentile(values, 50) == pytest.approx(50.5)
    assert prof.percentile(values, 95) == pytest.approx(95.05)
    assert prof.percentile([7.0], 95) == 7.0
    assert prof.percentile([], 95) == 0.0


def test_timing_from_samples_sorts_and_computes():
    timing = prof.Timing.from_samples([30.0, 10.0, 20.0])
    assert timing.samples_ms == (10.0, 20.0, 30.0)
    assert timing.p50_ms == 20.0
    assert timing.p95_ms == pytest.approx(29.0)
    assert timing.mean_ms == pytest.approx(20.0)


def test_read_proc_mem_of_self_is_plausible_and_pss_not_above_rss():
    mem = prof.read_proc_mem(os.getpid())
    assert mem.pid == os.getpid()
    assert mem.rss_kib > 0
    assert mem.complete is True
    assert 0 <= mem.pss_kib <= mem.rss_kib


def test_process_tree_finds_descendants_and_excludes_root_and_unrelated(tmp_path: Path):
    child = subprocess.Popen(["sh", "-c", "sleep 120 & echo $!; wait"], cwd=str(tmp_path),
                             stdout=subprocess.PIPE, text=True)
    grandchild = None
    try:
        grandchild = int(child.stdout.readline())
        tree = prof.process_tree(child.pid)
        assert grandchild in tree  # потомок корня найден
        assert child.pid not in tree  # корень не является своим потомком
        assert os.getpid() not in tree
    finally:
        child.terminate()
        child.wait(timeout=5)
        if grandchild is not None:  # не оставлять осиротевший sleep после теста
            try:
                os.kill(grandchild, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_tree_mem_sums_root_and_descendants(tmp_path: Path):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(tmp_path))
    try:
        time.sleep(0.15)
        measured = prof.tree_mem(child.pid)
        assert child.pid in measured.pids
        assert measured.rss_kib > 0
        assert measured.pss_kib >= 0
        assert measured.complete_pss is True
    finally:
        child.terminate()
        child.wait(timeout=5)


# --- decision gate -----------------------------------------------------------


def test_decision_exit_when_no_bottleneck():
    decision = _report().decision
    assert decision.bottleneck is False
    assert decision.adopt_rust is False
    assert any("exit" in reason for reason in decision.reasons)


def test_decision_exit_when_bottleneck_but_immaterial():
    slow = _report(throughput_supervised_per_s=10.0)
    decision = slow.decision
    assert prof.throughput_loss_pct(slow) == pytest.approx(66.67, abs=0.1)
    assert decision.bottleneck is True
    assert decision.material is False
    assert decision.adopt_rust is False


def test_decision_adopts_only_when_bottleneck_and_material():
    huge = _report(
        jobs4=prof.ScenarioMem(4, 6_000_000, 6_000_000, 6_000_000, 6_000_000, 1_500_000, 1_500_000),
        cold_supervised=prof.Timing.from_samples([110.0] * 10),
    )
    decision = huge.decision
    assert decision.bottleneck is True
    assert decision.material is True
    assert decision.adopt_rust is True


def test_decision_is_pure_for_same_report():
    first = prof.decide(_report(throughput_supervised_per_s=12.0))
    second = prof.decide(_report(throughput_supervised_per_s=12.0))
    assert first == second


def test_thresholds_are_pre_registered_not_fitted_to_latest_run():
    assert prof.MAX_RSS_PER_JOB_KIB == int(prof.HOST_RAM_GIB * 1024 * 1024 * 0.05 / 16)
    assert prof.MAX_PSS_PER_JOB_KIB == prof.MAX_RSS_PER_JOB_KIB
    assert prof.MAX_COLD_P95_OVERHEAD_MS == 100.0
    assert prof.MAX_THROUGHPUT_LOSS_PCT == 20.0
    assert prof.MATERIAL_END_TO_END_PCT == 1.0
    assert prof.MATERIAL_SAVINGS_PCT == 25.0


# --- реальные-life замеры (маленькие, быстрые) ------------------------------


def test_rust_prototype_measured_only_after_measured_bottleneck(monkeypatch: pytest.MonkeyPatch):
    few = prof.Timing.from_samples([10.0, 11.0, 12.0])
    tree = prof.TreeMem(1, (1, 2), 20000, 12000, True)
    small = prof.ScenarioMem(2, 20000, 12000, 20000, 12000, 1000, 1000)
    rust_calls: list[str] = []

    def fake_cold(launcher, rounds):
        if launcher.name == "rust":
            rust_calls.append("cold")
        return few

    def fake_rss(launcher, *, settle=0.35):
        if launcher.name == "rust":
            rust_calls.append("rss")
        return 1000

    monkeypatch.setattr(prof, "rust_binary_path", lambda: Path("/fake/rust_supervisor"))
    monkeypatch.setattr(prof, "measure_scenario", lambda launcher, jobs: tree)
    monkeypatch.setattr(prof, "_scenario", lambda launcher, jobs, idle: small)
    monkeypatch.setattr(prof, "measure_cold_start", fake_cold)
    monkeypatch.setattr(prof, "measure_schedule_latency", lambda launcher, rounds: few)
    monkeypatch.setattr(prof, "measure_supervisor_rss", fake_rss)

    monkeypatch.setattr(prof, "measure_throughput", lambda launcher, jobs: 10.0 if launcher.name == "python" else 30.0)
    bottlenecked = prof.run_profile(cold_rounds=3, throughput_jobs=3)
    assert bottlenecked.decision.bottleneck is True
    assert bottlenecked.decision.adopt_rust is False
    assert bottlenecked.rust_cold is not None
    assert rust_calls

    monkeypatch.setattr(prof, "measure_throughput", lambda launcher, jobs: 30.0)
    rust_calls.clear()
    clean = prof.run_profile(cold_rounds=3, throughput_jobs=3)
    assert clean.decision.bottleneck is False
    assert clean.rust_cold is None
    assert clean.decision.rust_ready is False
    assert not rust_calls


def test_cold_start_supervisor_is_slower_than_direct(tmp_path: Path):
    direct = prof.measure_cold_start(prof.LAUNCHERS["direct"], 5)
    wrapped = prof.measure_cold_start(prof.LAUNCHERS["python"], 5)
    assert len(direct.samples_ms) == len(wrapped.samples_ms) == 5
    assert wrapped.mean_ms > direct.mean_ms  # лишний интерпретатор супервизора измеряем


def test_schedule_latency_and_scenario_return_valid_structures():
    sched = prof.measure_schedule_latency(prof.LAUNCHERS["python"], 3)
    assert len(sched.samples_ms) == 3 and sched.p95_ms >= sched.p50_ms
    measured = prof.measure_scenario(prof.LAUNCHERS["python"], 2)
    assert len(measured.pids) >= 2 and measured.rss_kib > 0 and measured.complete_pss is True


# --- паритет с адаптером и контрактом мини-init ------------------------------


def test_adapter_uses_exactly_the_profiled_launcher():
    from swarmdeck.agents.adapters import base

    spec = base.CliSpec("opencode", ("opencode", "--goal", "{goal_file}"))
    workdir, goal = Path("/tmp/wd"), Path("/tmp/wd/goal.txt")
    actual = base._argv(spec, workdir, goal)
    expected = prof.PythonLauncher().argv(["opencode", "--goal", str(goal)])
    assert actual == expected
    assert actual[:3] == [sys.executable, "-m", prof.SUPERVISOR_MODULE]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != "Z"


def _wait_dead(pid: int, seconds: float = 8.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


@pytest.mark.parametrize("launcher_name", ["python", "rust"])
def test_launcher_parity_contract(launcher_name: str, tmp_path: Path):
    """Контракт, которому обязан удовлетворять любой launcher за адаптером (Rust — в том числе)."""
    if launcher_name == "rust" and prof.rust_binary_path() is None:
        pytest.skip("Rust supervisor binary not built: build_rust_supervisor()")
    launcher = prof.LAUNCHERS[launcher_name]
    env = prof._spawn_env()

    def run(command: list[str]) -> subprocess.Popen:
        return subprocess.Popen(launcher.argv(command), cwd=str(tmp_path), stdout=subprocess.PIPE,
                                text=True, env=env)

    assert run(["sh", "-c", "exit 7"]).wait(timeout=20) == 7
    assert run(["/nonexistent/cli"]).wait(timeout=20) == 253

    orphan = run(["sh", "-c", "setsid sleep 120 </dev/null >/dev/null 2>&1 & echo $!; exit 0"])
    orphan_pid = int(orphan.stdout.readline())
    assert orphan.wait(timeout=30) == 0
    assert _wait_dead(orphan_pid), "осиротевший потомок пережил CLI"

    term = run(["sh", "-c", "sleep 120 & echo $!; wait"])
    term_pid = int(term.stdout.readline())
    assert _alive(term_pid)
    term.send_signal(signal.SIGTERM)
    assert term.wait(timeout=30) == 143
    assert _wait_dead(term_pid)


# --- targeted Rust прототип (собирается и измеряется, в прод не включается) ---


def test_rust_source_ships_with_the_package():
    assert prof.RUST_SOURCE.is_file()
    text = prof.RUST_SOURCE.read_text(encoding="utf-8")
    assert "SPAWN_FAILED" in text and "PR_SET_CHILD_SUBREAPER" in text


def test_rust_prototype_builds_from_source(tmp_path: Path):
    if shutil.which("rustc") is None:
        pytest.skip("rustc недоступен — прототип собирается только при наличии toolchain")
    dest = tmp_path / "rust_supervisor"
    built = prof.build_rust_supervisor(dest)
    assert built == dest
    assert dest.is_file() and dest.stat().st_size > 0


def test_decision_records_rust_evidence():
    measurable = _report(
        throughput_supervised_per_s=10.0,
        rust_cold=prof.Timing.from_samples([10.0] * 10),
        rust_throughput_per_s=30.0,
    )
    assert measurable.decision.bottleneck is True
    assert measurable.decision.material is False
    assert measurable.decision.adopt_rust is False
    assert measurable.decision.rust_ready is True
    assert measurable.decision.rust_savings_pct == pytest.approx(200.0)
    assert any("Rust-прототип" in reason for reason in measurable.decision.reasons)


def test_rust_launcher_eliminates_python_supervisor_tax():
    if prof.rust_binary_path() is None:
        pytest.skip("Rust supervisor binary not built: build_rust_supervisor()")
    python_rate = prof.measure_throughput(prof.LAUNCHERS["python"], 6)
    rust_rate = prof.measure_throughput(prof.LAUNCHERS["rust"], 6)
    assert python_rate > 0
    assert rust_rate > python_rate * 1.2  # лишний интерпретатор убран targeted бинарником


# --- настоящий CLI-путь профилировщика (не только unit) ----------------------


def test_profiler_runs_as_real_cli_and_writes_json(tmp_path: Path):
    out = tmp_path / "bench.json"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(prof.HARNESS_ROOT / "src"), str(prof.backend_root())])}
    result = subprocess.run(
        [sys.executable, "-m", "sqwidix.rust_profile", "--no-rust", "--cold-rounds", "2",
         "--throughput-jobs", "1", "--json", str(out)],
        cwd=str(prof._work_cwd()), env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    for key in ("idle", "jobs2", "jobs4", "cold_direct", "cold_supervised",
                "schedule_direct", "schedule_supervised", "throughput_direct_per_s",
                "throughput_supervised_per_s", "decision", "thresholds"):
        assert key in payload, key
    assert payload["decision"]["bottleneck"] in (True, False)
    assert payload["idle"]["jobs"] == 0
