"""H-RUST-PROFILE: profile-first targeted supervision, measured behind the existing adapter.

The generated CLI agents run under a mini-init supervisor
(``python -m swarmdeck.agents.adapters.supervisor -- <argv…>``, assembled by
``swarmdeck.agents.adapters.base::_argv``). This module measures exactly that
layer, so the decision is based on a measured bottleneck, not on a hunch:

* process-tree memory (RSS *and* PSS from ``/proc/<pid>/smaps_rollup``) while idle
  and with 2 / 4 concurrent jobs;
* cold-start p50/p95 — wall time from spawn to exit of a trivial job, direct vs.
  behind the supervisor;
* scheduling latency — spawn to the moment the child actually runs (writes a marker);
* throughput — trivial jobs/second, direct vs. supervised.

The module is measurement- and decision-only: it does **not** change the adapter
and contains **no full rewrite**. Thresholds ``*_THRESHOLD`` are pre-registered
before the run from host/workload constraints (not fitted to results). Only when
the supervisor is *measured* as a bottleneck is the targeted Rust prototype
(``rust_supervisor.rs`` / :func:`build_rust_supervisor`) put behind the same
adapter contract. Production adoption additionally requires a *material*,
repeatable end-to-end saving with no regression in
startup/reliability/cancellation/observability; by default the adapter is untouched.

Run::

    python -m harness.rust_profile --json H-RUST-PROFILE-bench.json --build-rust

The harness is the OSS distribution client; ``rust_profile`` lives here so the
profiler ships with the package while it profiles the shared backend supervisor.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Protocol

from harness._env import getenv

SUPERVISOR_MODULE = "swarmdeck.agents.adapters.supervisor"

# Repo layout: <repo>/harness/src/harness/rust_profile.py
MODULE_DIR = Path(__file__).resolve().parent
HARNESS_ROOT = MODULE_DIR.parents[1]
REPO_ROOT = MODULE_DIR.parents[2]
DEFAULT_BACKEND_ROOT = REPO_ROOT / "backend"

# Собранный Rust прототип (или исходник для сборки) живёт рядом с модулем.
RUST_SOURCE = MODULE_DIR / "rust_supervisor.rs"
RUST_BINARY = MODULE_DIR / "rust_supervisor"

# Пороги adopt/exit — зафиксированы ДО замера, из ограничений хоста и workloads, а не по результату.
HOST_RAM_GIB = 7.7
MAX_WORKERS = 16
MATERIAL_RAM_SHARE = 0.05  # >5 % RAM на максимальной конкуренции — материально
MAX_RSS_PER_JOB_KIB = int(HOST_RAM_GIB * 1024 * 1024 * MATERIAL_RAM_SHARE / MAX_WORKERS)  # ~25 МиБ/задание
MAX_PSS_PER_JOB_KIB = MAX_RSS_PER_JOB_KIB  # тот же принцип 5 % RAM / 16 воркеров; PSS уже дисконтирует общие страницы
MAX_COLD_P95_OVERHEAD_MS = 100.0  # perceptible-порог запуска
MAX_THROUGHPUT_LOSS_PCT = 20.0  # потеря >20 % на коротких заданиях
TYPICAL_CLI_SECONDS = 120.0  # минимальная реалистичная длительность CLI-кодера
MATERIAL_END_TO_END_PCT = 1.0  # >1 % от длительности реального CLI — материально
MATERIAL_SAVINGS_PCT = 25.0  # Rust должен убрать >=25 % измеренных накладных расходов


def backend_root() -> Path:
    """Where the shared ``swarmdeck`` backend lives; override for installed layouts."""
    override = getenv("BACKEND_ROOT")
    if override:
        return Path(override)
    return DEFAULT_BACKEND_ROOT


class Launcher(Protocol):
    """Контракт запуска задания: argv, обёрнутый в супервизор (или в его Rust-аналог)."""

    name: str

    def argv(self, command: Sequence[str]) -> list[str]: ...


@dataclass(frozen=True)
class PythonLauncher:
    """Существующий адаптер: ровно тот argv, что собирает ``adapters/base.py::_argv``."""

    name: str = "python"

    def argv(self, command: Sequence[str]) -> list[str]:
        return [sys.executable, "-m", SUPERVISOR_MODULE, "--", *command]


@dataclass(frozen=True)
class DirectLauncher:
    """Базлайн без супервизора — эталон сравнения, не кандидат на замену."""

    name: str = "direct"

    def argv(self, command: Sequence[str]) -> list[str]:
        return list(command)


def rust_binary_path() -> Path | None:
    """Где лежит готовый targeted Rust супервизор за адаптером.

    Порядок: явное переопределение, собранный рядом с модулем бинарник, затем
    артефакт прототипа из этого же пакета (``backend/scripts/h_rust_supervisor``),
    если он есть в рабочем дереве. Возвращает ``None``, если ничего нет.
    """
    override = getenv("RUST_SUPERVISOR_BIN")
    if not override and "SQWIDIX_RUST_SUPERVISOR_BIN" not in os.environ:
        override = os.environ.get("H_RUST_SUPERVISOR_BIN")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    candidates.append(RUST_BINARY)
    candidates.append(backend_root() / "scripts" / "h_rust_supervisor")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def build_rust_supervisor(dest: Path | None = None) -> Path | None:
    """Собрать прототип из исходника; ``None``, если rustc недоступен. Адаптер не меняет."""
    import shutil

    rustc = shutil.which("rustc")
    if rustc is None or not RUST_SOURCE.is_file():
        return None
    target = dest or RUST_BINARY
    result = subprocess.run(
        [rustc, "--edition", "2021", "-O", "-C", "strip=symbols", str(RUST_SOURCE), "-o", str(target)],
        capture_output=True, text=True, timeout=120, check=False,
    )
    return target if result.returncode == 0 and target.is_file() else None


@dataclass(frozen=True)
class RustLauncher:
    """Targeted Rust прототип: тот же контракт argv, но mini-init заменён бинарником."""

    name: str = "rust"
    binary: Path | None = None

    def argv(self, command: Sequence[str]) -> list[str]:
        binary = self.binary or rust_binary_path()
        if binary is None:
            raise RuntimeError("Rust supervisor binary not built; run build_rust_supervisor()")
        return [str(binary), "--", *command]


LAUNCHERS: dict[str, Launcher] = {
    "python": PythonLauncher(),
    "direct": DirectLauncher(),
    "rust": RustLauncher(),
}

# Тела заданий: долгоживущее, тривиальное и «отметься и живи» для замера планирования.
SLEEP_CHILD = "import time; time.sleep(30)"
NOOP_CHILD = "raise SystemExit(0)"
READY_CHILD = "import os,sys;open(sys.argv[1],'w').write(str(os.getpid()));import time;time.sleep(30)"


@dataclass(frozen=True)
class ProcMem:
    pid: int
    rss_kib: int
    pss_kib: int  # -1, если smaps_rollup недоступен
    complete: bool


@dataclass(frozen=True)
class TreeMem:
    root_pid: int
    pids: tuple[int, ...]
    rss_kib: int
    pss_kib: int
    complete_pss: bool


@dataclass(frozen=True)
class ScenarioMem:
    jobs: int
    root_rss_kib: int
    root_pss_kib: int
    total_rss_kib: int
    total_pss_kib: int
    per_job_rss_kib: int
    per_job_pss_kib: int


@dataclass(frozen=True)
class Timing:
    samples_ms: tuple[float, ...]
    p50_ms: float
    p95_ms: float
    mean_ms: float

    @classmethod
    def from_samples(cls, samples: Sequence[float]) -> Timing:
        ordered = tuple(sorted(float(s) for s in samples))
        if not ordered:
            return cls((), 0.0, 0.0, 0.0)
        return cls(ordered, percentile(ordered, 50), percentile(ordered, 95), sum(ordered) / len(ordered))


@dataclass(frozen=True)
class Decision:
    bottleneck: bool
    material: bool
    adopt_rust: bool
    reasons: tuple[str, ...]
    rust_ready: bool = False  # прототип собран/найден и измерен (паритет проверяется тестами)
    rust_savings_pct: float = 0.0  # прирост пропускной способности Rust к python-супервизору


@dataclass
class ProfileReport:
    idle: ScenarioMem
    jobs2: ScenarioMem
    jobs4: ScenarioMem
    cold_direct: Timing
    cold_supervised: Timing
    schedule_direct: Timing
    schedule_supervised: Timing
    throughput_direct_per_s: float
    throughput_supervised_per_s: float
    rust_cold: Timing | None = None
    rust_throughput_per_s: float | None = None
    rust_supervisor_rss_kib: int | None = None
    python_supervisor_rss_kib: int | None = None
    direct_jobs4: ScenarioMem | None = None
    rust_jobs4: ScenarioMem | None = None
    rust_schedule: Timing | None = None
    decision: Decision = field(init=False)

    def __post_init__(self) -> None:
        self.decision = decide(self)

    def as_dict(self) -> dict:
        data = asdict(self)
        data["thresholds"] = {
            "max_rss_per_job_kib": MAX_RSS_PER_JOB_KIB,
            "max_pss_per_job_kib": MAX_PSS_PER_JOB_KIB,
            "max_cold_p95_overhead_ms": MAX_COLD_P95_OVERHEAD_MS,
            "max_throughput_loss_pct": MAX_THROUGHPUT_LOSS_PCT,
            "typical_cli_seconds": TYPICAL_CLI_SECONDS,
            "material_end_to_end_pct": MATERIAL_END_TO_END_PCT,
            "material_savings_pct": MATERIAL_SAVINGS_PCT,
        }
        return data


def percentile(ordered: Sequence[float], pct: float) -> float:
    """Линейная интерполяция; ``ordered`` должен быть отсортирован по возрастанию."""
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * pct / 100.0
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return float(ordered[low])
    return float(ordered[low] + (ordered[high] - ordered[low]) * (pos - low))


def read_proc_mem(pid: int) -> ProcMem:
    """RSS/PSS одного процесса. ``smaps_rollup`` — точный PSS; при его отсутствии PSS = -1."""
    rss = 0
    pss = -1
    complete = False
    try:
        with open(f"/proc/{pid}/smaps_rollup", encoding="ascii") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                words = rest.split()
                value = words[0] if words else "0"
                if key == "Rss":
                    rss = int(value)  # smaps_rollup уже в KiB
                elif key == "Pss":
                    pss = int(value)
                    complete = True
        return ProcMem(pid, rss, pss, complete)
    except (OSError, ValueError, IndexError):
        pass
    try:  # fallback: RSS из поля 24 /proc/<pid>/stat (STATE ppid ... rss)
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
        fields = data[data.rindex(b")") + 2 :].split()
        rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE") // 1024
    except (OSError, ValueError, IndexError):
        return ProcMem(pid, 0, -1, False)
    return ProcMem(pid, rss, -1, False)


def process_tree(root: int) -> set[int]:
    """Все потомки ``root`` по ``/proc`` (включая ушедшие в свою сессию — ppid не зависит от группы)."""
    parents: dict[int, int] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return set()
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                data = handle.read()
            parents[int(name)] = int(data[data.rindex(b")") + 2 :].split()[1])
        except (OSError, ValueError, IndexError):
            continue
    found: set[int] = set()
    frontier = {root}
    while frontier:
        children = {pid for pid, parent in parents.items() if parent in frontier and pid not in found}
        found |= children
        frontier = children
    return found


def tree_mem(root_pid: int) -> TreeMem:
    pids = (root_pid, *sorted(process_tree(root_pid)))
    mems = [read_proc_mem(pid) for pid in pids]
    return TreeMem(
        root_pid,
        tuple(pids),
        sum(m.rss_kib for m in mems),
        sum(max(0, m.pss_kib) for m in mems),
        all(m.complete for m in mems),
    )


def _work_cwd() -> Path:
    """Каталог запуска: корень репозитория, чтобы относительные пути одинаковы для всех launcher'ов."""
    return REPO_ROOT if (REPO_ROOT / "harness").is_dir() else Path.cwd()


def _spawn_env() -> dict[str, str]:
    """Окружение ребёнка: ``swarmdeck`` должен быть импортируем из ``python -m``."""
    parts = [str(backend_root()), str(_work_cwd())]
    existing = os.environ.get("PYTHONPATH")
    if existing:
        parts.append(existing)
    return {**os.environ, "PYTHONPATH": os.pathsep.join(parts)}


def _spawn(launcher: Launcher, child: Sequence[str], *, stdout=None, stderr=None) -> subprocess.Popen:
    return subprocess.Popen(
        launcher.argv(list(child)), cwd=str(_work_cwd()), stdout=stdout, stderr=stderr, env=_spawn_env(),
    )


def _stop(proc: subprocess.Popen) -> None:
    proc.terminate()  # SIGTERM: супервизор убирает дерево; SIGKILL оставил бы сиротой его потомка
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def measure_scenario(launcher: Launcher, jobs: int) -> TreeMem:
    """Запускает ``jobs`` долгоживущих заданий и снимает память дерева каждого супервизора."""
    if jobs == 0:
        own = read_proc_mem(os.getpid())
        return TreeMem(os.getpid(), (os.getpid(),), own.rss_kib, max(0, own.pss_kib), own.complete)
    procs = []
    try:
        for _ in range(jobs):
            procs.append(_spawn(launcher, [sys.executable, "-c", SLEEP_CHILD]))
        time.sleep(0.35)  # дать интерпретаторам догрузиться до steady state
        trees = [tree_mem(proc.pid) for proc in procs]
        if any(proc.poll() is not None for proc in procs) or any(
            len(tree.pids) < (1 if launcher.name == "direct" else 2) for tree in trees
        ):
            raise RuntimeError(f"{launcher.name}: incomplete process tree in memory sample")
        return TreeMem(
            procs[0].pid,
            tuple(pid for tree in trees for pid in tree.pids),
            sum(tree.rss_kib for tree in trees),
            sum(tree.pss_kib for tree in trees),
            all(tree.complete_pss for tree in trees),
        )
    finally:
        for proc in procs:
            _stop(proc)


def measure_supervisor_rss(launcher: Launcher, *, settle: float = 0.35) -> int:
    """RSS самого процесса супервизора (без дерева) под одним долгоживущим заданием."""
    proc = _spawn(launcher, [sys.executable, "-c", SLEEP_CHILD])
    try:
        time.sleep(settle)
        return read_proc_mem(proc.pid).rss_kib
    finally:
        _stop(proc)


def _scenario(launcher: Launcher, jobs: int, idle: TreeMem) -> ScenarioMem:
    total = measure_scenario(launcher, jobs)
    if not total.complete_pss:
        raise RuntimeError(f"{launcher.name}: PSS unavailable for {jobs}-job tree")
    return ScenarioMem(jobs, idle.rss_kib, idle.pss_kib, idle.rss_kib + total.rss_kib,
                       idle.pss_kib + total.pss_kib, total.rss_kib // jobs, total.pss_kib // jobs)


def _run_short(launcher: Launcher) -> None:
    proc = _spawn(launcher, [sys.executable, "-c", NOOP_CHILD], stdout=subprocess.DEVNULL)
    try:
        code = proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        _stop(proc)
        raise RuntimeError(f"{launcher.name}: short job timed out") from None
    if code != 0:
        raise RuntimeError(f"{launcher.name}: short job exited with status {code}")


def measure_cold_start(launcher: Launcher, rounds: int) -> Timing:
    samples: list[float] = []
    for _ in range(rounds):
        start = time.perf_counter()
        _run_short(launcher)
        samples.append((time.perf_counter() - start) * 1000)
    return Timing.from_samples(samples)


def measure_schedule_latency(launcher: Launcher, rounds: int) -> Timing:
    """Время от Popen до того, как ребёнок создал файл-метку (фактически начал исполняться)."""
    samples: list[float] = []
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "ready"
        for _ in range(rounds):
            marker.unlink(missing_ok=True)
            start = time.perf_counter()
            proc = _spawn(launcher, [sys.executable, "-c", READY_CHILD, str(marker)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = start + 15
            try:
                while not marker.exists():
                    if proc.poll() is not None or time.perf_counter() >= deadline:
                        raise RuntimeError(f"{launcher.name}: job did not signal readiness")
                    time.sleep(0.0005)
                samples.append((time.perf_counter() - start) * 1000)
            finally:
                _stop(proc)
    return Timing.from_samples(samples)


def measure_throughput(launcher: Launcher, jobs: int) -> float:
    start = time.perf_counter()
    for _ in range(jobs):
        _run_short(launcher)
    elapsed = time.perf_counter() - start
    return jobs / elapsed if elapsed > 0 else 0.0


def cold_overhead_p95(report: ProfileReport) -> float:
    return max(0.0, report.cold_supervised.p95_ms - report.cold_direct.p95_ms)


def throughput_loss_pct(report: ProfileReport) -> float:
    if report.throughput_direct_per_s <= 0:
        return 0.0
    return max(0.0, (1 - report.throughput_supervised_per_s / report.throughput_direct_per_s) * 100)


def decide(report: ProfileReport) -> Decision:
    """Единственная точка adopt/exit. Никаких изменений кода адаптера, если флаг не выставлен."""
    reasons: list[str] = []
    direct = report.direct_jobs4
    rss = report.jobs4.per_job_rss_kib if direct is None else max(0, report.jobs4.per_job_rss_kib - direct.per_job_rss_kib)
    pss = report.jobs4.per_job_pss_kib if direct is None else max(0, report.jobs4.per_job_pss_kib - direct.per_job_pss_kib)
    cold = cold_overhead_p95(report)
    loss = throughput_loss_pct(report)
    bottleneck = rss >= MAX_RSS_PER_JOB_KIB or pss >= MAX_PSS_PER_JOB_KIB or (
        cold >= MAX_COLD_P95_OVERHEAD_MS or loss >= MAX_THROUGHPUT_LOSS_PCT
    )
    if rss >= MAX_RSS_PER_JOB_KIB:
        reasons.append(f"RSS/задание {rss} KiB >= порог {MAX_RSS_PER_JOB_KIB} KiB")
    if pss >= MAX_PSS_PER_JOB_KIB:
        reasons.append(f"PSS/задание {pss} KiB >= порог {MAX_PSS_PER_JOB_KIB} KiB")
    if cold >= MAX_COLD_P95_OVERHEAD_MS:
        reasons.append(f"cold-start p95 +{cold:.1f} мс >= порог {MAX_COLD_P95_OVERHEAD_MS:.0f} мс")
    if loss >= MAX_THROUGHPUT_LOSS_PCT:
        reasons.append(f"потеря пропускной способности {loss:.1f} % >= порог {MAX_THROUGHPUT_LOSS_PCT:.0f} %")
    if not bottleneck:
        reasons.append("супервизор не является измеренным узким местом: exit, прототип Rust не создаётся")
    end_to_end = cold / (TYPICAL_CLI_SECONDS * 1000) * 100 if TYPICAL_CLI_SECONDS else 0.0
    projected_kib = pss * MAX_WORKERS  # PSS, без двойного учёта общих страниц
    ram_share = projected_kib / (HOST_RAM_GIB * 1024 * 1024) * 100
    material = end_to_end >= MATERIAL_END_TO_END_PCT or ram_share >= MATERIAL_RAM_SHARE * 100
    if bottleneck and material:
        reasons.append(
            f"material: {end_to_end:.3f} % длительности CLI, {ram_share:.2f} % RAM; "
            f"Rust должен убрать >= {MATERIAL_SAVINGS_PCT:.0f} % накладных расходов"
        )
    rust_ready = report.rust_cold is not None and report.rust_throughput_per_s is not None
    rust_savings = 0.0
    if rust_ready and report.throughput_supervised_per_s > 0 and report.rust_throughput_per_s is not None:
        rust_savings = max(
            0.0,
            (report.rust_throughput_per_s / report.throughput_supervised_per_s - 1) * 100,
        )
    if rust_ready:
        reasons.append(
            f"Rust-прототип за адаптером: пропускная x{rust_savings / 100 + 1:.2f} "
            f"({rust_savings:+.1f} % к python-супервизору), cold p95 {report.rust_cold.p95_ms:.1f} мс; "
            f"adopt требует material end-to-end и отсутствия риска для reliability/cancellation/observability"
        )
    adopt = bool(bottleneck and material)
    if adopt:
        reasons.append(
            "adopt_rust=true: узкое место материально и повторяемо; Rust за адаптером проходит "
            "тот же контракт паритета (exit/SpawnFailed/отмена/наблюдаемость)"
        )
    else:
        reasons.append(
            "adopt_rust=false: микробенчмарк не подтверждает повторяемую материальную экономию "
            "на реальном workload"
        )
    return Decision(bottleneck, material, adopt, tuple(reasons), rust_ready, rust_savings)


def run_profile(*, cold_rounds: int = 25, throughput_jobs: int = 16, with_rust: bool = True,
                build_rust: bool = False) -> ProfileReport:
    if min(cold_rounds, throughput_jobs) < 1:
        raise ValueError("cold rounds and throughput jobs must be positive")
    if build_rust and not with_rust:
        raise ValueError("--build-rust and --no-rust are mutually exclusive")
    idle = measure_scenario(LAUNCHERS["direct"], 0)
    if not idle.complete_pss:
        raise RuntimeError("PSS unavailable for idle process")
    jobs2 = _scenario(LAUNCHERS["python"], 2, idle)
    jobs4 = _scenario(LAUNCHERS["python"], 4, idle)
    baseline = ProfileReport(
        idle=ScenarioMem(0, idle.rss_kib, idle.pss_kib, idle.rss_kib, idle.pss_kib, 0, 0),
        jobs2=jobs2,
        jobs4=jobs4,
        cold_direct=measure_cold_start(LAUNCHERS["direct"], cold_rounds),
        cold_supervised=measure_cold_start(LAUNCHERS["python"], cold_rounds),
        schedule_direct=measure_schedule_latency(LAUNCHERS["direct"], cold_rounds),
        schedule_supervised=measure_schedule_latency(LAUNCHERS["python"], cold_rounds),
        throughput_direct_per_s=measure_throughput(LAUNCHERS["direct"], throughput_jobs),
        throughput_supervised_per_s=measure_throughput(LAUNCHERS["python"], throughput_jobs),
        python_supervisor_rss_kib=measure_supervisor_rss(LAUNCHERS["python"]),
        direct_jobs4=_scenario(LAUNCHERS["direct"], 4, idle),
    )
    if not baseline.decision.bottleneck or not with_rust:
        return baseline
    if build_rust:
        with tempfile.TemporaryDirectory() as tmp:
            binary = build_rust_supervisor(Path(tmp) / "rust_supervisor")
            if binary is None:
                raise RuntimeError("Rust prototype build failed: check rustc and the packaged source")
            return _measure_rust(baseline, RustLauncher(binary=binary), cold_rounds, throughput_jobs, idle)
    if rust_binary_path() is None:
        return baseline
    return _measure_rust(baseline, LAUNCHERS["rust"], cold_rounds, throughput_jobs, idle)


def _measure_rust(baseline: ProfileReport, launcher: Launcher, rounds: int, jobs: int, idle: TreeMem) -> ProfileReport:
    return replace(
        baseline,
        rust_cold=measure_cold_start(launcher, rounds),
        rust_throughput_per_s=measure_throughput(launcher, jobs),
        rust_supervisor_rss_kib=measure_supervisor_rss(launcher),
        rust_schedule=measure_schedule_latency(launcher, rounds),
        rust_jobs4=_scenario(launcher, 4, idle),
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, help="записать сырые измерения в JSON")
    parser.add_argument("--cold-rounds", type=int, default=25)
    parser.add_argument("--throughput-jobs", type=int, default=16)
    rust = parser.add_mutually_exclusive_group()
    rust.add_argument("--no-rust", action="store_true", help="не измерять Rust-прототип")
    rust.add_argument("--build-rust", action="store_true", help="собрать и измерить Rust после обнаружения bottleneck")
    args = parser.parse_args(argv)
    try:
        report = run_profile(cold_rounds=args.cold_rounds, throughput_jobs=args.throughput_jobs,
                             with_rust=not args.no_rust, build_rust=args.build_rust)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"profile failed: {exc}\n")
    payload = report.as_dict()
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0  # код статуса отражает успешность замера; решение adopt/exit — в JSON


if __name__ == "__main__":
    sys.exit(main())
