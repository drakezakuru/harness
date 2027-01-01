"""P022: trusted verification is admitted immediately before every process launch."""

import sys
from pathlib import Path

import pytest

from sqwidix import resource_passport
from sqwidix.verification import VerificationPolicy, VerificationRunner, compute_allowlist_sha256


@pytest.mark.parametrize("memory", [16 * 1024 * 1024, None])
def test_trusted_check_is_not_started_without_measured_owner_headroom(tmp_path, monkeypatch, memory):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = workspace / "build-started"
    checks = {"trusted-build": (sys.executable, "-I", "-B", "-c", "from pathlib import Path; Path('build-started').write_text('one'); print('done')")}
    digest = compute_allowlist_sha256(checks)
    monkeypatch.setattr(resource_passport, "_memory_bytes", lambda: {"MemTotal": 8192 * 1024 * 1024, "MemAvailable": memory} if memory is not None else {})
    from sqwidix import verification
    popen = verification.subprocess.Popen
    launches = []

    def launch(*args, **kwargs):
        launches.append(True)
        return popen(*args, **kwargs)

    monkeypatch.setattr(verification.subprocess, "Popen", launch)
    result = VerificationRunner(workspace, VerificationPolicy(checks, digest), artifacts_dir=tmp_path / "artifacts",
                                trusted_sha256=digest, rerun_flaky=True).run("trusted-build")
    assert launches == [] and not marker.exists(), "a trusted command still needs measured host capacity"
    assert result.status == "infra" and result.exit_code is None
    assert result.error_code == ("resource_ram_headroom" if memory is not None else "resource_measurement_unavailable")
    assert result.to_evidence_dict()["status"] != "pass"


def test_flaky_retry_resamples_before_a_second_trusted_process(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    checks = {"retry-build": (sys.executable, "-I", "-B", "-c", "from pathlib import Path; import sys; p=Path('runs'); p.write_text(p.read_text()+'x' if p.exists() else 'x'); sys.exit(1)")}
    digest = compute_allowlist_sha256(checks)

    def memory():
        available = 16 if (workspace / "runs").exists() else 8192
        return {"MemTotal": 8192 * 1024 * 1024, "MemAvailable": available * 1024 * 1024}

    monkeypatch.setattr(resource_passport, "_memory_bytes", memory)
    result = VerificationRunner(workspace, VerificationPolicy(checks, digest), artifacts_dir=tmp_path / "artifacts",
                                trusted_sha256=digest, rerun_flaky=True).run("retry-build")
    assert (workspace / "runs").read_text() == "x"
    assert result.status == "infra" and result.error_code == "resource_ram_headroom"
    assert result.exit_code is None


def test_sandbox_preparation_cannot_spend_a_stale_resource_admission(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from dataclasses import replace
    from sqwidix import verification

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    checks = {"sandbox-build": (sys.executable, "-I", "-c", "pass")}
    digest = compute_allowlist_sha256(checks)
    healthy = resource_passport.measure_resources(workspace)
    pressure = {"low": False}
    observations = []
    launches = []
    exited = []

    def observe(_workspace):
        observations.append(pressure["low"])
        return replace(healthy, observed_at=verification.time.time(), cpu_count=8, load1=0.0,
                       ram_available_bytes=(16 if pressure["low"] else 8192) * 1024 * 1024)

    class Sandbox:
        @contextmanager
        def launch_spec(self, argv):
            pressure["low"] = True
            try:
                yield list(argv), ()
            finally:
                exited.append(True)

    def popen(*args, **kwargs):
        launches.append(True)
        raise OSError("process must not launch after sandbox preparation consumed headroom")

    monkeypatch.setattr(verification, "measure_resources", observe)
    monkeypatch.setattr(verification.subprocess, "Popen", popen)
    result = VerificationRunner(workspace, VerificationPolicy(checks, digest), artifacts_dir=tmp_path / "artifacts",
                                trusted_sha256=digest, exec_sandbox=Sandbox()).run("sandbox-build")
    assert launches == []
    assert observations[-1] is True and exited == [True]
    assert result.status == "infra" and result.error_code == "resource_ram_headroom"
