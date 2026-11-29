"""Offline launch-template contract using only a synthetic sibling provisioner."""

import importlib.util
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[3] / "deploy/dev-swarm/environment_template.py"


@pytest.fixture
def template(tmp_path):
    spec = importlib.util.spec_from_file_location("isolated_environment_template", SOURCE)
    module = importlib.util.module_from_spec(spec)
    exec(compile(SOURCE.read_bytes(), str(SOURCE), "exec"), module.__dict__)
    module.__file__ = str(tmp_path / "environment_template.py")
    (tmp_path / "environment.py").write_text(
        "from pathlib import Path\n"
        "def ensure(profile, workspace, *, manifest, manifest_sha256, prepare):\n"
        "    with Path(__file__).with_name('calls').open('a') as log:\n"
        "        log.write(profile + '\\n')\n"
        "    if profile == 'broken':\n"
        "        raise OSError('synthetic preparation failure')\n"
        "    ready = {'unready': False, 'truthy': 1, 'missing': None}.get(profile, True)\n"
        "    result = dict(profile=profile, workspace=workspace, manifest=manifest,\n"
        "                  manifest_sha256=manifest_sha256, prepare=prepare)\n"
        "    if ready is not None:\n"
        "        result['ready'] = ready\n"
        "    return result\n"
    )
    return module


def prepare(template, tmp_path, profiles):
    return template.prepare_environment(
        tmp_path / "workspace", profiles,
        manifest=tmp_path / "operator.json", manifest_sha256="a" * 64,
    )


def test_profiles_forward_exact_inputs_and_return_independent_receipts(template, tmp_path):
    profiles = ["python", "panel", "harness"]
    receipts = prepare(template, tmp_path, iter(profiles))
    assert list(receipts) == profiles
    for profile in profiles:
        assert receipts[profile] == {
            "ready": True, "profile": profile, "workspace": tmp_path / "workspace",
            "manifest": tmp_path / "operator.json", "manifest_sha256": "a" * 64,
            "prepare": True,
        }
    assert receipts["python"] is not receipts["panel"]
    assert (tmp_path / "calls").read_text().splitlines() == profiles
    assert prepare(template, tmp_path, profiles) == receipts
    assert (tmp_path / "calls").read_text().splitlines() == profiles * 2


@pytest.mark.parametrize("profile", ["unready", "truthy", "missing"])
def test_nonready_profile_aborts_without_preparing_later_profiles(template, tmp_path, profile):
    with pytest.raises(RuntimeError, match="did not establish readiness"):
        prepare(template, tmp_path, ["python", profile, "harness"])
    assert (tmp_path / "calls").read_text().splitlines() == ["python", profile]


def test_provisioner_error_propagates_without_becoming_readiness_error(template, tmp_path):
    with pytest.raises(OSError, match="synthetic preparation failure"):
        prepare(template, tmp_path, ["panel", "broken", "harness"])
    assert (tmp_path / "calls").read_text().splitlines() == ["panel", "broken"]


def test_empty_profiles_never_calls_provisioner(template, tmp_path):
    assert prepare(template, tmp_path, []) == {}
    assert not (tmp_path / "calls").exists()
