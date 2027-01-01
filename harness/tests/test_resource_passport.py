"""P021: resource observations report measured/unknown facts without project writes."""

import errno
import io
import math
from dataclasses import replace
from pathlib import Path

import pytest

from sqwidix import resource_passport as resources


@pytest.fixture
def observed(tmp_path, monkeypatch):
    workspace, temporary = tmp_path / "work", tmp_path / "temp"
    workspace.mkdir()
    temporary.mkdir()
    read_text = Path.read_text

    def memory(path, *args, **kwargs):
        if path == Path("/proc/meminfo"):
            return "MemTotal: 8192 kB\nMemAvailable: 4096 kB\nSwapTotal: 2048 kB\nSwapFree: 1024 kB\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", memory)
    monkeypatch.setattr(resources.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(resources.os, "getloadavg", lambda: (0.5, 1.0, 1.5))
    monkeypatch.setattr(resources.time, "time", lambda: 100.0)
    return workspace, temporary, resources.measure_resources(workspace, temp_dir=temporary)


def test_collector_reports_ram_swap_cpu_space_and_bounded_write(observed):
    workspace, temporary, passport = observed
    assert passport.ram_total_bytes == 8192 * 1024
    assert passport.ram_available_bytes == 4096 * 1024
    assert passport.swap_total_bytes == 2048 * 1024
    assert passport.swap_free_bytes == 1024 * 1024
    assert passport.cpu_count == 4 and passport.load1 == 0.5
    assert passport.project_free_bytes > 0 and passport.temp_free_bytes > 0
    assert passport.temp_write_status == "ok"
    assert list(workspace.iterdir()) == list(temporary.iterdir()) == []
    assert passport.to_dict(now=101)["project_write_tested"] is False


@pytest.mark.parametrize("now", [99.0, 115.001, math.nan, math.inf, True, "105"])
def test_invalid_or_old_passport_is_never_launch_capacity(observed, now):
    passport = observed[2]
    assert not passport.is_fresh(now)
    assert passport.launch_blocker(now) == "resource_observation_stale"


@pytest.mark.parametrize("stamp", [True, "100", None, math.inf, math.nan, -1])
def test_invalid_observation_timestamp_cannot_crash_or_approve_a_launch(observed, stamp):
    passport = replace(observed[2], observed_at=stamp)
    assert not passport.is_fresh(100)
    assert passport.launch_blocker(100) == "resource_observation_stale"


def test_explicit_temp_selection_never_uses_a_hidden_fallback_probe(observed, monkeypatch):
    workspace, temporary, _ = observed
    monkeypatch.setenv("TMPDIR", str(temporary))
    monkeypatch.setattr(resources.tempfile, "tempdir", None)
    hidden_probes = []
    monkeypatch.setattr(resources.tempfile, "gettempdir", lambda: hidden_probes.append(True) or str(temporary))
    monkeypatch.setattr(resources.tempfile, "TemporaryFile", lambda **_kwargs: (_ for _ in ()).throw(OSError(errno.EDQUOT, "fixture quota")))
    passport = resources.measure_resources(workspace)
    assert hidden_probes == []
    assert passport.temp_write_status == "EDQUOT"
    assert passport.launch_blocker(100) == "temporary_quota_exceeded"


def test_explicit_temp_environment_wins_over_a_prior_fallback_cache(observed, monkeypatch):
    workspace, healthy, _ = observed
    exhausted = healthy.parent / "quota-temp"
    exhausted.mkdir()
    probe = resources.tempfile.TemporaryFile
    monkeypatch.setenv("TMPDIR", str(exhausted))
    monkeypatch.setattr(resources.tempfile, "tempdir", str(healthy))

    def selected(*args, **kwargs):
        if Path(kwargs["dir"]) == exhausted:
            raise OSError(errno.EDQUOT, "synthetic explicit TMPDIR quota")
        return probe(*args, **kwargs)

    monkeypatch.setattr(resources.tempfile, "TemporaryFile", selected)
    passport = resources.measure_resources(workspace)
    assert passport.temp_write_status == "EDQUOT"
    assert passport.launch_blocker(100) == "temporary_quota_exceeded"
    assert list(exhausted.iterdir()) == list(healthy.iterdir()) == []


def test_temp_path_inside_workspace_is_not_probed(observed, monkeypatch):
    workspace, _, _ = observed
    touched = []
    monkeypatch.setattr(resources.tempfile, "TemporaryFile", lambda **kwargs: touched.append(kwargs))
    passport = resources.measure_resources(workspace, temp_dir=workspace)
    assert touched == []
    assert passport.temp_write_status == "not_probed_workspace"
    assert passport.launch_blocker(100) == "temporary_write_unavailable"
    assert list(workspace.iterdir()) == []


def test_unknown_space_is_not_reported_as_available_capacity(observed, monkeypatch):
    workspace, temporary, _ = observed
    monkeypatch.setattr(resources.os, "statvfs", lambda _path: (_ for _ in ()).throw(OSError(errno.EIO, "fixture")))
    passport = resources.measure_resources(workspace, temp_dir=temporary)
    assert passport.project_free_bytes is None and passport.temp_free_bytes is None
    assert passport.to_dict(now=100)["launch_blocker"] == "resource_measurement_unavailable"


def test_flush_quota_failure_is_not_confused_with_free_disk(observed, monkeypatch):
    workspace, temporary, _ = observed

    class QuotaAtFlush(io.BytesIO):
        def flush(self):
            raise OSError(errno.EDQUOT, "synthetic flush quota")

    monkeypatch.setattr(resources.tempfile, "TemporaryFile", lambda **_kwargs: QuotaAtFlush())
    passport = resources.measure_resources(workspace, temp_dir=temporary)
    assert passport.temp_free_bytes > 0 and passport.temp_write_status == "EDQUOT"
    assert passport.launch_blocker(100) == "temporary_quota_exceeded"


def test_exhausted_space_or_inodes_is_not_launch_capacity(observed):
    passport = observed[2]
    for field, reason in [("project_free_bytes", "project_space_exhausted"),
                          ("project_free_inodes", "project_space_exhausted"),
                          ("temp_free_bytes", "temporary_space_exhausted"),
                          ("temp_free_inodes", "temporary_space_exhausted")]:
        assert replace(passport, **{field: 0}).launch_blocker(100) == reason


def test_inconsistent_memory_readings_stay_unknown(observed, monkeypatch):
    workspace, temporary, _ = observed
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: "MemTotal: 10 kB\nMemAvailable: 20 kB\nSwapTotal: 10 kB\nSwapFree: 20 kB\n")
    passport = resources.measure_resources(workspace, temp_dir=temporary)
    assert passport.ram_available_bytes is None and passport.swap_free_bytes is None
