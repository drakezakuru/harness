"""Offline trusted-operator environment provisioning and preflight contract."""
import hashlib
import importlib.util
import io
import json
import stat
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

SOURCE = Path(__file__).resolve().parents[3] / "deploy/dev-swarm/environment.py"


@pytest.fixture
def module():
    spec = importlib.util.spec_from_file_location("isolated_swarm_environment", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def setup(module, tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    value = {"schema": 1, "workspace_roots": [str(tmp_path)], "profiles": {
        "python": {"python": {"interpreter": sys.executable, "version": "3.11.9", "packages": ["pytest==8.3.5"]},
                   "uv": "/usr/local/bin/uv"}}}
    manifest = tmp_path / "operator.json"
    manifest.write_text(json.dumps(value))
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    # Temporary pytest ancestors are writable. The manifest loader itself is
    # exercised separately against actual protected filesystem paths.
    monkeypatch.setattr(module, "_operator_file", lambda p: Path(p).read_bytes())
    monkeypatch.setattr(module, "_trusted_executable", lambda p: None)
    monkeypatch.setattr(module, "_trusted_workspace", lambda p: None)
    monkeypatch.setattr(module.os, "statvfs", lambda p: SimpleNamespace(f_bavail=10**7, f_frsize=4096, f_favail=100000))
    return workspace, manifest, digest, value


def call(module, setup, **kwargs):
    workspace, manifest, digest, _ = setup
    return module.ensure("python", workspace, manifest=manifest, manifest_sha256=digest, **kwargs)


def test_prepare_publishes_private_receipt_and_reuses_verified_generation(module, setup):
    installations = []
    def installer(cfg, runtime):
        installations.append(runtime)
        (runtime / "installed").write_text("ready")
    def probe(cfg, runtime):
        assert (runtime / "installed").read_text() == "ready"
        return {"PYTHON": str(runtime / "python/bin/python")}
    first = call(module, setup, installer=installer, probe=probe)
    assert first["ready"]
    assert first["actions"] == ["probe", "python_packages"]
    second = call(module, setup, installer=installer, probe=probe)
    assert second == first
    assert len(installations) == 1
    runtime = Path(first["runtime"])
    assert runtime.stat().st_mode & 0o777 == 0o700
    for name in ("receipt.json", "environment.json", "provenance.json"):
        assert (runtime / name).stat().st_mode & 0o777 == 0o600
    assert json.loads(Path(first["receipt"]).read_text()) == first
    assert json.loads(Path(first["env_file"]).read_text()) == first["env"]


def test_status_fresh_packages_does_not_install_or_write(module, setup):
    before = list(setup[0].iterdir())
    result = call(module, setup, prepare=False, installer=lambda *a: pytest.fail("status installed"))
    assert not result["ready"]
    assert list(setup[0].iterdir()) == before


def test_failed_probe_rebuilds_fresh_generation_and_preserves_previous(module, setup):
    first = call(module, setup, installer=lambda *a: None, probe=lambda *a: {})
    old = Path(first["runtime"])
    (old / "owner-input").write_text("immutable")
    def probe(cfg, runtime):
        if runtime == old:
            raise module.EnvironmentFault("broken")
        return {}
    second = call(module, setup, installer=lambda *a: None, probe=probe)
    assert second["runtime"] != first["runtime"]
    assert (old / "owner-input").read_text() == "immutable"
    assert json.loads((old / "receipt.json").read_text()) == first


def test_failed_install_keeps_attempt_and_never_publishes_ready(module, setup):
    def fail(cfg, runtime):
        raise module.EnvironmentFault("synthetic")
    with pytest.raises(module.EnvironmentFault, match="synthetic"):
        call(module, setup, installer=fail)
    root = setup[0] / ".swarm-environment"
    assert [p.name for p in root.glob("*.json")] == ["managed.json"]
    assert len(list((root / "runtime").glob("*/provenance.json"))) == 1


def test_status_existing_generation_is_readonly(module, setup):
    result = call(module, setup, installer=lambda *a: None, probe=lambda *a: {})
    root = setup[0] / ".swarm-environment"
    before = {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
    assert call(module, setup, prepare=False, probe=lambda *a: {}) == result
    assert before == {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("damage", ["deleted_env", "tampered_receipt", "changed_env", "public_receipt"])
def test_reuse_checks_published_artifacts_and_repairs_fresh(module, setup, damage):
    installations = []
    def installer(cfg, runtime):
        installations.append(runtime)
    first = call(module, setup, installer=installer, probe=lambda *a: {"PYTHON": "/trusted/python"})
    runtime = Path(first["runtime"])
    if damage == "deleted_env":
        (runtime / "environment.json").unlink()
    elif damage == "tampered_receipt":
        receipt = json.loads((runtime / "receipt.json").read_text())
        receipt["profile_sha256"] = "f" * 64
        (runtime / "receipt.json").write_text(json.dumps(receipt))
    elif damage == "changed_env":
        (runtime / "environment.json").write_text('{"PYTHON":"/different/python"}')
    else:
        (runtime / "receipt.json").chmod(0o644)
    before = {p.name: (p.read_bytes(), p.stat().st_mode) for p in runtime.iterdir() if p.is_file()}
    assert not call(module, setup, prepare=False, probe=lambda *a: {"PYTHON": "/trusted/python"})["ready"]
    repaired = call(module, setup, installer=installer, probe=lambda *a: {"PYTHON": "/trusted/python"})
    assert repaired["ready"] and repaired["operation"] != first["operation"]
    assert len(installations) == 2
    assert before == {p.name: (p.read_bytes(), p.stat().st_mode) for p in runtime.iterdir() if p.is_file()}


def test_unit_command_uses_unique_cgroup_with_bounded_lifecycle(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    command, unit = module._unit_command(["/usr/bin/node", "--version"], tmp_path, {"HOME": str(tmp_path)})
    second, other = module._unit_command(["/usr/bin/node", "--version"], tmp_path, {})
    assert unit != other
    assert command[0] == "/usr/bin/systemd-run"
    for option in ("--wait", "--pipe", "--collect", "--service-type=exec", "--unit=" + unit,
                   "--property=KillMode=control-group", "--property=ExitType=cgroup",
                   "--property=RuntimeMaxSec=300", "--property=TimeoutStopSec=5", "--property=MemoryMax=1G"):
        assert option in command
    assert command[-5:] == ["/usr/bin/env", "-i", "HOME=" + str(tmp_path), "/usr/bin/node", "--version"]


def test_command_cleanup_stops_exact_own_unit_and_proves_collected(module, monkeypatch):
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="LoadState=not-found\nActiveState=inactive\nMainPID=0\n")
    monkeypatch.setattr(module.subprocess, "run", run)
    module._stop_unit("swarm-environment-test.service")
    assert calls[0][0] == ["/usr/bin/systemctl", "stop", "swarm-environment-test.service"]
    assert calls[0][1]["timeout"] == 15
    assert calls[1][0][2] == "swarm-environment-test.service"
    assert calls[1][1]["timeout"] == 10


def test_command_deadline_always_cleans_owned_unit(module, tmp_path, monkeypatch):
    cleaned = []
    monkeypatch.setattr(module, "_unit_command", lambda argv, cwd, env: (argv, "test-deadline.service"))
    monkeypatch.setattr(module, "_stop_unit", cleaned.append)
    ticks = iter([0, 301])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    with pytest.raises(module.EnvironmentFault, match="command_limit"):
        module._run([sys.executable, "-I", "-c", "import time;time.sleep(30)"], tmp_path)
    assert cleaned == ["test-deadline.service"]


def test_browser_electron_manifest_normalization(module, tmp_path):
    cfg = {"node": {"executable": "/usr/bin/node", "version": "22.14.0", "packages": {"playwright-core": "1.64.1"}},
           "npm": "/usr/bin/npm", "browser": {"executable": "/opt/google/chrome/google-chrome", "version": "155.0.0.0"},
           "electron": {"version": "45.0.0", "url": "https://github.com/electron/electron/releases/download/v45.0.0/electron-v45.0.0-linux-x64.zip",
                        "sha256": "22f6a10bd3f7fef987ddbb379d3375ce664ad0c98a9a50f80c89f1718a0c3e3a"}}
    manifest = {"workspace_roots": [str(tmp_path)], "profiles": {"electron": cfg}}
    normalized = module._config(manifest, "electron", tmp_path / "job")
    assert normalized["packages"] == {"node": ["playwright-core@1.64.1"]}
    assert normalized["chrome"]["version"] == "155.0.0.0"
    assert "packages" in cfg["node"]  # Original trusted input remains unchanged.


def test_python_and_node_install_commands_are_scoped_and_pinned(module, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(module, "_run", lambda argv, cwd: calls.append((argv, cwd)))
    cfg = {"python": {"executable": "/usr/bin/python3", "version": "3.12.3"}, "uv": "/usr/local/bin/uv",
           "node": {"executable": "/usr/bin/node", "version": "22.14.0"}, "npm": "/usr/bin/npm",
           "packages": {"python": ["pytest==8.3.5 --hash=sha256:" + "a" * 64], "node": ["playwright-core@1.64.1"]}}
    module.install(cfg, tmp_path)
    assert len(calls) == 3
    assert calls[0][0] == ["/usr/local/bin/uv", "--no-config", "venv", "--no-python-downloads", "--python", "/usr/bin/python3", str(tmp_path / "python")]
    assert "--require-hashes" in calls[1][0]
    assert calls[1][0][calls[1][0].index("--python") + 1] == str(tmp_path / "python/bin/python")
    assert "--only-binary" in calls[1][0]
    assert calls[2][0][:2] == ["/usr/bin/node", "/usr/bin/npm"]
    assert "--ignore-scripts" in calls[2][0]
    assert calls[2][0][-2:] == ["--", "playwright-core@1.64.1"]
    assert all(cwd == tmp_path for argv, cwd in calls)


def test_probe_checks_real_versions_and_package_metadata(module, tmp_path, monkeypatch):
    node = tmp_path / "node/node_modules/playwright-core"
    node.mkdir(parents=True)
    (node / "package.json").write_text('{"version":"1.64.1"}')
    def run(argv, cwd, **kwargs):
        return '["8.3.5"]' if "-c" in argv else "Python 3.12.3" if "python" in argv[0] else "v22.14.0"
    monkeypatch.setattr(module, "_run", run)
    cfg = {"python": {"executable": "/usr/bin/python3", "version": "3.12.3"},
           "node": {"executable": "/usr/bin/node", "version": "22.14.0"},
           "packages": {"python": ["pytest==8.3.5"], "node": ["playwright-core@1.64.1"]}}
    env = module.probe(cfg, tmp_path)
    assert env["PYTHON"] == str(tmp_path / "python/bin/python")
    assert env["NODE_PATH"] == str(tmp_path / "node/node_modules")


def test_run_known_command_isolated_environment_and_output(module, tmp_path, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_SECRET", "should-not-be-inherited")
    units, environments = [], []
    def unit_command(argv, cwd, env):
        environments.append(dict(env))
        return argv, "test-owned.service"
    monkeypatch.setattr(module, "_unit_command", unit_command)
    monkeypatch.setattr(module, "_stop_unit", units.append)
    output = module._run([sys.executable, "-I", "-c", "import os;print(os.environ.get('SYNTHETIC_SECRET', 'clean'))"], tmp_path)
    assert output == "clean"
    assert units == ["test-owned.service"]
    env = environments[0]
    assert env["npm_config_userconfig"] == str(tmp_path / ".npm-user.conf")
    assert env["npm_config_globalconfig"] == str(tmp_path / ".npm-global.conf")
    assert env["npm_config_userconfig"] != env["npm_config_globalconfig"]
    assert not list(tmp_path.iterdir())  # Read-only probes create no config files.


def test_electron_download_verified_archive_extracts_executable(module, tmp_path, monkeypatch):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        entry = zipfile.ZipInfo("electron")
        entry.external_attr = (stat.S_IFREG | 0o755) << 16
        archive.writestr(entry, b"synthetic executable")
    raw = data.getvalue()
    monkeypatch.setattr(module.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(raw))
    module._electron({"url": "https://example.org/runtime.zip", "sha256": hashlib.sha256(raw).hexdigest()}, tmp_path)
    assert (tmp_path / "electron/electron").read_bytes() == b"synthetic executable"
    assert (tmp_path / "electron/electron").stat().st_mode & 0o111


def test_cli_prepare_status_and_generic_fault(module, setup, monkeypatch, capsys):
    monkeypatch.setattr(module, "ensure", lambda *a, **kw: {"ready": kw["prepare"]})
    args = ["--profile", "python", "--workspace", str(setup[0]), "--manifest-sha256", setup[2]]
    assert module.main(["prepare", *args]) == 0
    assert json.loads(capsys.readouterr().out)["ready"]
    assert module.main(["status", *args]) == 1
    capsys.readouterr()
    def fail(*a, **kw):
        raise module.EnvironmentFault("message intentionally not printed")
    monkeypatch.setattr(module, "ensure", fail)
    assert module.main(["prepare", *args]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "environment_preflight_failed"


def test_manifest_hash_is_required_and_read_is_bounded(module, setup):
    _, manifest, digest, _ = setup
    assert module.load_manifest(manifest, digest)["schema"] == 1
    with pytest.raises(module.EnvironmentFault, match="manifest_hash"):
        module.load_manifest(manifest, "0" * 64)


def test_operator_file_reads_only_protected_regular_file(module):
    # Use a non-secret OS identifier, not configuration/credential files.
    candidate = Path("/etc/hostname")
    assert module._operator_file(candidate) == candidate.read_bytes()
