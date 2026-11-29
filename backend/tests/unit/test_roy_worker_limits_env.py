"""L8-ROY-ENV: лимиты воркера из окружения и плотный профиль на снапшоте 8 ГБ.

Сеть и процессы не поднимаются: только чистые функции гейта и разбор env. PG не нужен.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from swarmdeck.services import roy_worker
from swarmdeck.services.roy_worker import (
    ResourceSnapshot,
    Worker,
    WorkerConfig,
    WorkerError,
    WorkerLimits,
)

DENSE_ENV = {
    "SWARMDECK_ROY_RAM_PER_AGENT_MB": "1024",
    "SWARMDECK_ROY_RAM_RESERVE_MB": "512",
    "SWARMDECK_ROY_HARD_CAP": "10",
}


def snapshot(**kw):
    base = dict(ram_total_mb=8192, ram_free_mb=7000, load1=0.2, cpu_count=4, disk_free_gb=300.0)
    base.update(kw)
    return ResourceSnapshot(**base)


def config(tmp_path, **kw):
    base = dict(
        api_base="http://127.0.0.1:8000",
        node_name="chi1",
        node_id=None,
        token_file=None,
        zones=("swarmdeck",),
        work_root=str(tmp_path),
        base_dir=str(tmp_path / "roy-base"),
        dirprefix=str(tmp_path / "roy-"),
        roy_bin=str(tmp_path / "roy"),
        use_cgroups=False,
    )
    base.update(kw)
    return WorkerConfig(**base)


def test_limits_from_env_empty_gives_dataclass_defaults():
    assert WorkerLimits.from_env({}) == WorkerLimits()
    assert WorkerLimits.from_env({"SWARMDECK_ROY_RAM_PER_AGENT_MB": "  "}) == WorkerLimits()


def test_limits_from_env_reads_dense_profile():
    limits = WorkerLimits.from_env(DENSE_ENV)
    assert limits.ram_per_agent_mb == 1024
    assert limits.ram_reserve_mb == 512
    assert limits.hard_cap == 10
    assert limits.cpu_per_agent == 1.0 and limits.disk_per_agent_gb == 5.0


def test_limits_from_env_reads_every_field():
    limits = WorkerLimits.from_env(
        {
            "SWARMDECK_ROY_RAM_PER_AGENT_MB": "1024",
            "SWARMDECK_ROY_RAM_RESERVE_MB": "512",
            "SWARMDECK_ROY_CPU_PER_AGENT": "0.25",
            "SWARMDECK_ROY_CPU_RESERVE": "0.5",
            "SWARMDECK_ROY_DISK_PER_AGENT_GB": "2.5",
            "SWARMDECK_ROY_DISK_RESERVE_GB": "5",
            "SWARMDECK_ROY_LOAD_HEADROOM": "2.0",
            "SWARMDECK_ROY_HARD_CAP": "10",
            "SWARMDECK_ROY_MIN_AGENTS": "2",
        }
    )
    assert limits == WorkerLimits(
        ram_per_agent_mb=1024,
        ram_reserve_mb=512,
        cpu_per_agent=0.25,
        cpu_reserve=0.5,
        disk_per_agent_gb=2.5,
        disk_reserve_gb=5.0,
        load_headroom=2.0,
        hard_cap=10,
        min_agents=2,
    )


def test_limits_from_env_short_alias_and_canonical_precedence():
    assert WorkerLimits.from_env({"ROY_HARD_CAP": "9"}).hard_cap == 9
    assert WorkerLimits.from_env({"ROY_RAM_RESERVE_MB": "256"}).ram_reserve_mb == 256
    assert WorkerLimits.from_env({"ROY_DISK_PER_AGENT_GB": "1.5"}).disk_per_agent_gb == 1.5
    both = WorkerLimits.from_env({"SWARMDECK_ROY_HARD_CAP": "10", "ROY_HARD_CAP": "9"})
    assert both.hard_cap == 10


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SWARMDECK_ROY_RAM_PER_AGENT_MB", "abc"),
        ("SWARMDECK_ROY_RAM_PER_AGENT_MB", "1024.5"),
        ("SWARMDECK_ROY_RAM_RESERVE_MB", "много"),
        ("SWARMDECK_ROY_HARD_CAP", "6.5"),
        ("SWARMDECK_ROY_CPU_PER_AGENT", "nan"),
        ("SWARMDECK_ROY_DISK_PER_AGENT_GB", "inf"),
        ("ROY_HARD_CAP", "-inf"),
    ],
)
def test_limits_from_env_rejects_non_numbers_with_variable_name(name, value):
    with pytest.raises(WorkerError, match=name):
        WorkerLimits.from_env({name: value})


@pytest.mark.parametrize(
    "env",
    [
        {"SWARMDECK_ROY_RAM_PER_AGENT_MB": "128"},
        {"SWARMDECK_ROY_RAM_RESERVE_MB": "-1"},
        {"SWARMDECK_ROY_CPU_PER_AGENT": "0"},
        {"SWARMDECK_ROY_CPU_RESERVE": "-0.5"},
        {"SWARMDECK_ROY_DISK_PER_AGENT_GB": "0"},
        {"SWARMDECK_ROY_DISK_RESERVE_GB": "-1"},
        {"SWARMDECK_ROY_LOAD_HEADROOM": "0"},
        {"SWARMDECK_ROY_HARD_CAP": "0"},
        {"SWARMDECK_ROY_HARD_CAP": "65"},
        {"SWARMDECK_ROY_HARD_CAP": "3", "SWARMDECK_ROY_MIN_AGENTS": "4"},
        {"SWARMDECK_ROY_MIN_AGENTS": "0"},
    ],
)
def test_limits_from_env_rejects_out_of_range(env):
    with pytest.raises(WorkerError):
        WorkerLimits.from_env(env)


def test_dense_profile_gate_passes_on_8gb_snapshot():
    limits = WorkerLimits.from_env(DENSE_ENV)
    gate = roy_worker.resource_gate(snapshot(), 0, limits)
    assert gate.ok and gate.reason == "ok"
    assert 1 <= gate.max_agents <= limits.hard_cap

    dense = roy_worker.resource_gate(snapshot(), 0, limits, configured_max=10)
    assert dense.ok and dense.max_agents == 10 and dense.free_slots == 10
    ninth = roy_worker.resource_gate(snapshot(), 9, limits, configured_max=10)
    assert ninth.ok and ninth.free_slots == 1
    tenth = roy_worker.resource_gate(snapshot(), 10, limits, configured_max=10)
    assert not tenth.ok and tenth.reason == "slots_full"


def test_dense_profile_gate_still_checks_free_ram_and_disk():
    limits = WorkerLimits.from_env(DENSE_ENV)
    low_ram = roy_worker.resource_gate(snapshot(ram_free_mb=1500), 0, limits, configured_max=10)
    assert not low_ram.ok and low_ram.reason == "low_ram"
    ok_ram = roy_worker.resource_gate(snapshot(ram_free_mb=1536), 0, limits, configured_max=10)
    assert ok_ram.ok
    low_disk = roy_worker.resource_gate(snapshot(disk_free_gb=24), 0, limits, configured_max=10)
    assert not low_disk.ok and low_disk.reason == "low_disk"


def test_dense_auto_max_is_ram_bound_and_hard_cap_bounds_it():
    limits = WorkerLimits.from_env(
        {
            **DENSE_ENV,
            "SWARMDECK_ROY_CPU_PER_AGENT": "0.25",
            "SWARMDECK_ROY_CPU_RESERVE": "0.5",
            "SWARMDECK_ROY_DISK_PER_AGENT_GB": "2",
            "SWARMDECK_ROY_DISK_RESERVE_GB": "5",
        }
    )
    assert roy_worker.auto_max_agents(snapshot(), limits) == 7
    big = snapshot(ram_total_mb=65536, ram_free_mb=60000, cpu_count=32, disk_free_gb=1000.0)
    assert roy_worker.auto_max_agents(big, limits) == 10


def test_worker_and_config_pick_up_env_limits(tmp_path, monkeypatch):
    for name, value in {
        **DENSE_ENV,
        "SWARMDECK_ROY_CPU_PER_AGENT": "0.25",
        "SWARMDECK_ROY_MAX_AGENTS": "10",
    }.items():
        monkeypatch.setenv(name, value)
    cfg = WorkerConfig.from_env(require_token=False)
    assert cfg.memory_max == "1024M" and cfg.cpu_quota == "25%"
    worker = Worker(config(tmp_path))
    assert worker.limits.ram_per_agent_mb == 1024
    assert worker.limits.ram_reserve_mb == 512
    assert worker.limits.hard_cap == 10
    gate = roy_worker.resource_gate(
        snapshot(), 0, worker.limits, configured_max=cfg.configured_max_agents
    )
    assert gate.ok and gate.max_agents == 10


def test_memory_max_defaults_unchanged_and_explicit_override_wins():
    cfg = WorkerConfig.from_env({}, require_token=False)
    assert cfg.memory_max == "3072M" and cfg.cpu_quota == "100%"
    overridden = WorkerConfig.from_env(
        {**DENSE_ENV, "SWARMDECK_ROY_MEMORY_MAX": "2048M", "SWARMDECK_ROY_CPU_QUOTA": "50%"},
        require_token=False,
    )
    assert overridden.memory_max == "2048M" and overridden.cpu_quota == "50%"


def test_config_from_env_rejects_invalid_limits():
    with pytest.raises(WorkerError):
        WorkerConfig.from_env({"SWARMDECK_ROY_HARD_CAP": "0"}, require_token=False)
    with pytest.raises(WorkerError, match="SWARMDECK_ROY_RAM_PER_AGENT_MB"):
        WorkerConfig.from_env({"SWARMDECK_ROY_RAM_PER_AGENT_MB": "abc"}, require_token=False)


def test_dry_run_reports_env_limits(tmp_path, monkeypatch):
    for name, value in DENSE_ENV.items():
        monkeypatch.setenv(name, value)
    cfg = WorkerConfig.from_env(
        {
            **DENSE_ENV,
            "SWARMDECK_ROY_WORK_ROOT": str(tmp_path),
            "SWARMDECK_ROY_DIRPREFIX": str(tmp_path / "roy-"),
            "SWARMDECK_ROY_BASE": str(tmp_path / "roy-base"),
        },
        require_token=False,
    )
    result = roy_worker.dry_run(cfg)
    assert result["limits"]["ram_per_agent_mb"] == 1024
    assert result["limits"]["ram_reserve_mb"] == 512
    assert result["limits"]["hard_cap"] == 10
    assert result["gate"]["max_agents"] <= 10
    assert result["memory_max"] == "1024M"


BOUNDED_DENSE_ENV = {
    **DENSE_ENV,
    "SWARMDECK_ROY_REQUIRE_CGROUPS": "1",
    "SWARMDECK_ROY_MEMORY_MAX": "704M",
    "SWARMDECK_ROY_CPU_PER_AGENT": "0.25",
    "SWARMDECK_ROY_CPU_RESERVE": "0.5",
    "SWARMDECK_ROY_DISK_PER_AGENT_GB": "2",
    "SWARMDECK_ROY_DISK_RESERVE_GB": "5",
}


def test_bounded_dense_profile_auto_capacity_and_admission(monkeypatch):
    limits = WorkerLimits.from_env(BOUNDED_DENSE_ENV)
    cfg = WorkerConfig.from_env(BOUNDED_DENSE_ENV, require_token=False)
    monkeypatch.setattr(roy_worker, "measure_resources", lambda _: snapshot())
    assert cfg.configured_max_agents == 0
    assert roy_worker.dry_run(cfg, limits)["gate"] == {"ok": True, "reason": "ok", "max_agents": 10}

    def gate(node, running=0, **kwargs):
        return roy_worker.resource_gate(
            node, running, limits, memory_ceiling_mb=cfg.memory_ceiling_mb(), **kwargs,
        )

    assert gate(snapshot(), 9).free_slots == 1
    assert gate(snapshot(), 9).ok
    assert gate(snapshot(), 10).reason == "slots_full"
    assert gate(snapshot(ram_free_mb=1535)).reason == "low_ram"
    assert gate(snapshot(ram_total_mb=7000, ram_free_mb=6500), configured_max=10).max_agents == 9
    assert gate(snapshot(cpu_count=2), configured_max=10).max_agents == 6
    assert gate(snapshot(disk_free_gb=10), configured_max=10).max_agents == 2
    assert gate(snapshot(disk_free_gb=6)).reason == "insufficient_capacity"
    assert gate(snapshot(), job={"requires": {"ram_mb": 705}}).reason == "requires_ram"


def test_bounded_dense_uses_one_env_snapshot_for_launcher_and_gate(monkeypatch):
    monkeypatch.setenv("SWARMDECK_ROY_HARD_CAP", "broken")
    cfg = WorkerConfig.from_env(BOUNDED_DENSE_ENV, require_token=False)
    worker = Worker(cfg)
    # Девять scope под потолком, ещё 320 MiB заняты другими процессами.
    node = snapshot(ram_free_mb=8192 - 9 * 704 - 320, disk_free_gb=25)
    monkeypatch.setattr(roy_worker, "measure_resources", lambda _: node)
    assert worker.limits == WorkerLimits.from_env(BOUNDED_DENSE_ENV)
    assert cfg.memory_ceiling_mb() == 704 and cfg.cpu_ceiling() == 0.25
    assert roy_worker.dry_run(cfg)["gate"] == {"ok": True, "reason": "ok", "max_agents": 10}
    gate = roy_worker.resource_gate(
        node, 9, worker.limits, memory_ceiling_mb=cfg.memory_ceiling_mb(), cpu_ceiling=cfg.cpu_ceiling(),
    )
    assert gate.ok and gate.free_slots == 1


def test_bounded_dense_charges_actual_cpu_quota(monkeypatch):
    env = {**BOUNDED_DENSE_ENV, "SWARMDECK_ROY_CPU_QUOTA": "100%"}
    limits = WorkerLimits.from_env(env)
    cfg = WorkerConfig.from_env(env, require_token=False)
    monkeypatch.setattr(roy_worker, "measure_resources", lambda _: snapshot())
    assert roy_worker.dry_run(cfg, limits)["gate"]["max_agents"] == 3

    cfg = WorkerConfig.from_env(BOUNDED_DENSE_ENV, require_token=False)
    gate = roy_worker.resource_gate(
        snapshot(), 0, limits, memory_ceiling_mb=cfg.memory_ceiling_mb(),
        cpu_ceiling=cfg.cpu_ceiling(), job={"requires": {"cpu_millicores": 251}},
    )
    assert not gate.ok and gate.reason == "requires_cpu"


def test_fractional_limits_do_not_undercount_or_overflow():
    node = snapshot(cpu_count=2)
    cpu_bound = snapshot(cpu_count=2, ram_total_mb=65536)
    assert roy_worker.auto_max_agents(cpu_bound, WorkerLimits(cpu_per_agent=0.1, hard_cap=10)) == 10
    assert roy_worker.auto_max_agents(node, WorkerLimits(disk_per_agent_gb=1e-310)) == 1
    assert roy_worker.auto_max_agents(node, WorkerLimits(cpu_per_agent=1e-310)) == 2
    cfg = WorkerConfig.from_env({"SWARMDECK_ROY_CPU_PER_AGENT": "0.001"}, require_token=False)
    assert cfg.cpu_quota == "1%"
    with pytest.raises(WorkerError, match="SWARMDECK_ROY_CPU_PER_AGENT"):
        WorkerConfig.from_env({"SWARMDECK_ROY_CPU_PER_AGENT": "1e308"}, require_token=False)


def test_print_config_reports_effective_default_model(tmp_path, monkeypatch, capsys):
    registry = tmp_path / "models.json"
    monkeypatch.setenv("ROY_MODELS_FILE", str(registry))
    monkeypatch.delenv("SWARMDECK_ROY_MODEL", raising=False)
    assert roy_worker.main(["--print-config"]) == 0
    assert json.loads(capsys.readouterr().out)["model_default"] == "own/gpt-6.1-sol"

    registry.write_text('{"default":"zb/sonnet-5.5"}', encoding="utf-8")
    assert roy_worker.main(["--print-config"]) == 0
    assert json.loads(capsys.readouterr().out)["model_default"] == "zb/sonnet-5.5"

    monkeypatch.setenv("SWARMDECK_ROY_MODEL", "own/gpt-6.1-sol")
    assert roy_worker.main(["--print-config"]) == 0
    assert json.loads(capsys.readouterr().out)["model_default"] == "own/gpt-6.1-sol"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SWARMDECK_ROY_REQUIRE_CGROUPS", "typo"),
        ("SWARMDECK_ROY_CGROUPS", "0"),
        ("SWARMDECK_ROY_CGROUPS", "typo"),
        ("SWARMDECK_ROY_CGROUP_USER", "typo"),
        ("SWARMDECK_ROY_MEMORY_MAX", "infinity"),
        ("SWARMDECK_ROY_MEMORY_MAX", "0M"),
        ("SWARMDECK_ROY_CPU_QUOTA", "0%"),
        ("SWARMDECK_ROY_CPU_QUOTA", "infinity"),
    ],
)
def test_bounded_dense_rejects_missing_memory_enforcement(name, value):
    with pytest.raises(WorkerError, match=name):
        WorkerConfig.from_env({**BOUNDED_DENSE_ENV, name: value}, require_token=False)


def test_required_cgroups_never_fall_back_to_unbounded_launch(tmp_path, monkeypatch):
    cfg = config(tmp_path, use_cgroups=True, require_cgroups=True, memory_max="704M", cpu_quota="25%")
    launcher = tmp_path / "roy"
    launcher.touch()
    job = SimpleNamespace(
        pid_file=tmp_path / "roy.pid", agent_dir=tmp_path / "roy-example",
        reasoning=None, agent_name="example", prompt_file=tmp_path / "prompt", model="test",
    )
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(roy_worker.subprocess, "run", run)
    monkeypatch.setattr(roy_worker, "wait_for_pid", lambda *args, **kwargs: None)
    with pytest.raises(WorkerError, match="без ограничения отключён"):
        Worker(cfg, limits=WorkerLimits())._launch(job)
    assert len(calls) == 1
    assert calls[0][0] == "systemd-run"
    assert "--scope" in calls[0] and "--no-block" not in calls[0]
    assert "MemoryMax=704M" in calls[0]
    assert "CPUQuota=25%" in calls[0]
