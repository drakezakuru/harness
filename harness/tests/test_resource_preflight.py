"""P021: local runs do not call a provider while temp quota is exhausted."""

import errno
import io
import json
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix import cli
from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.resource_passport import measure_resources
from sqwidix.session import MemorySession


def quota_exceeded(*_args, **_kwargs):
    raise OSError(errno.EDQUOT, "synthetic temp user quota")


def test_root_preflight_refuses_temp_quota_even_with_free_disk(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    model = FakeModel([act("finish", summary="must not call provider")])
    deps, _ = make_deps(model, FakeBridge())
    monkeypatch.setattr(tempfile, "TemporaryFile", quota_exceeded)
    report = run_task(cfg, deps, "Read the fixture", "quota-preflight")
    assert report.partial and report.stop_reason == "error"
    assert "temporary_quota_exceeded" in report.limitations
    assert model.calls == []
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "quota-preflight" / "session.jsonl").read_text().splitlines()]
    resource = next(row for row in rows if row.get("kind") == "resource_passport")
    assert resource["resources"]["temp_write_status"] == "EDQUOT"
    assert resource["resources"]["temp_free_bytes"] > 0


@pytest.mark.parametrize("observed_at", [0.0, float("nan"), float("inf"), True])
def test_root_preflight_does_not_accept_an_invalid_or_old_measurement(tmp_path, monkeypatch, observed_at):
    cfg = make_config(tmp_path)
    passport = replace(measure_resources(cfg.workspace.root), observed_at=observed_at)
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: passport)
    model = FakeModel([act("finish", summary="must not run")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "Inspect only", "stale-resources")
    assert report.partial and report.limitations == "resource_observation_stale"
    assert model.calls == []


def test_read_only_preflight_never_writes_inside_the_workspace(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    probe = tempfile.TemporaryFile
    touched = []

    def record(*args, **kwargs):
        directory = Path(kwargs["dir"]).resolve()
        assert not directory.is_relative_to(workspace)
        touched.append(directory)
        return probe(*args, **kwargs)

    monkeypatch.setattr(tempfile, "TemporaryFile", record)
    model = FakeModel([act("finish", summary="read only")])
    deps, _ = make_deps(model, FakeBridge(), permission_mode="read_only")
    assert run_task(cfg, deps, "Inspect only", "readonly-resources").exit_code == 0
    assert touched and list(workspace.iterdir()) == []


def test_ephemeral_session_keeps_its_no_disk_probe_contract(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    monkeypatch.setattr(tempfile, "TemporaryFile", lambda **_kwargs: pytest.fail("ephemeral run probed disk"))
    model = FakeModel([act("finish", summary="ephemeral")])
    deps, _ = make_deps(model, FakeBridge(), session_factory=MemorySession, ephemeral=True)
    assert run_task(cfg, deps, "Inspect only", "ephemeral-resources").exit_code == 0
    assert not Path(cfg.session.dir).exists()


def test_resume_samples_resources_again_before_calling_the_model(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    initial, _ = make_deps(FakeModel([ModelError("synthetic provider pause")]), FakeBridge())
    assert run_task(cfg, initial, "Inspect only", "resume-resources").partial
    model = FakeModel([act("finish", summary="must not run")])
    again, _ = make_deps(model, FakeBridge())
    monkeypatch.setattr(tempfile, "TemporaryFile", quota_exceeded)
    report = resume_task(cfg, again, "resume-resources")
    assert report.partial and report.limitations == "temporary_quota_exceeded"
    assert model.calls == []


def test_existing_doctor_json_reports_quota_separately_from_disk(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = tmp_path / "sqwidix.toml"
    config.write_text(f'[workspace]\nroot = {json.dumps(str(workspace))}\n[session]\ndir = {json.dumps(str(tmp_path / "state"))}\n[jev]\nmode = "off"\n')
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    monkeypatch.setattr(tempfile, "TemporaryFile", quota_exceeded)
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["doctor", "--config", str(config), "--json"], deps, stdout=out, stderr=err)
    payload = json.loads(out.getvalue())
    assert code != 0
    assert payload["resources"]["temp_write_status"] == "EDQUOT"
    assert payload["resources"]["temp_free_bytes"] > 0
    assert payload["checks"]["resources"]["status"] == "fail"
