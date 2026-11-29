import json
import sys
import uuid

import pytest

from swarmdeck.sandbox.entry import execute


def prepare(workdir, script, *, required_outputs=()):
    meta = workdir / ".swarmdeck"
    meta.mkdir(mode=0o700)
    run_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    digest = "sha256:" + "a" * 64
    bootstrap = {
        "schema_version": "0.2",
        "task_id": task_id,
        "run_id": run_id,
        "run_epoch": "1",
        "task_revision": "1",
        "role": "coder",
        "subrole": None,
        "goal": "Синтетическая цель",
        "workspace_ref": task_id,
        "prompt_bundle": {
            "bundle_id": task_id,
            "revision": "1",
            "common_version_id": task_id,
            "role_version_id": task_id,
            "subrole_version_id": None,
            "content_digest": digest,
            "policy_revision": "1",
        },
        "adapter_ref": {"name": "opencode", "version": "1", "image_digest": digest},
        "capabilities": ["sandbox.exec", "patch.propose"],
        "checkpoint_artifact_id": None,
    }
    (meta / "bootstrap.json").write_text(json.dumps(bootstrap), encoding="utf-8")
    (meta / "goal.txt").write_text(bootstrap["goal"], encoding="utf-8")
    config = {
        "opencode": {
            "argv": [sys.executable, str(script), "{goal_file}"],
            "timeout_s": 10,
            "required_outputs": list(required_outputs),
        }
    }
    (meta / "chain.json").write_text(json.dumps(config), encoding="utf-8")
    return run_id, task_id


def read_result(workdir):
    return json.loads((workdir / ".swarmdeck/result.json").read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_entry_runs_stub_cli_and_writes_metadata_only_result(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    secret = "sk-proj-" + "a" * 24
    script = tmp_path / "cli.py"
    script.write_text(
        "import os, pathlib, sys\n"
        "assert os.environ['SWARMDECK_RUN_TOKEN'] == 't' * 43\n"
        "assert os.environ['SWARMDECK_GATEWAY_URL'] == 'http://gateway:8000'\n"
        f"pathlib.Path('created.txt').write_text({secret!r}, encoding='utf-8')\n",
        encoding="utf-8",
    )
    run_id, task_id = prepare(workdir, script)

    code = await execute(
        workdir,
        environ={
            "PATH": "/usr/bin:/bin",
            "SWARMDECK_RUN_TOKEN": "t" * 43,
            "SWARMDECK_GATEWAY_URL": "http://gateway:8000",
            "API_KEY": "sk-proj-" + "b" * 24,
        },
    )
    result_path = workdir / ".swarmdeck/result.json"
    result = read_result(workdir)

    assert code == 0
    assert result["run_id"] == run_id and result["task_id"] == task_id
    assert result["outcome"] == "completed"
    assert result["files"] == ["created.txt"]
    assert len(result["summary"]) <= 2000
    assert secret not in result_path.read_text(encoding="utf-8")
    assert "t" * 43 not in result_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_exit_zero_without_required_output_is_partial_and_nonzero(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    script = tmp_path / "cli.py"
    script.write_text("pass\n", encoding="utf-8")
    prepare(workdir, script, required_outputs=("missing.txt",))

    code = await execute(
        workdir,
        environ={"PATH": "/usr/bin:/bin", "SWARMDECK_RUN_TOKEN": "t" * 43, "SWARMDECK_GATEWAY_URL": "http://gateway:8000"},
    )

    assert code == 1
    assert read_result(workdir)["outcome"] == "partial"


@pytest.mark.asyncio
async def test_entry_rejects_symlinked_input_and_never_reports_success(tmp_path):
    workdir = tmp_path / "work"
    workdir.mkdir()
    script = tmp_path / "cli.py"
    script.write_text("pass\n", encoding="utf-8")
    prepare(workdir, script)
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    (workdir / ".swarmdeck" / "goal.txt").unlink()
    (workdir / ".swarmdeck" / "goal.txt").symlink_to(outside)

    code = await execute(
        workdir,
        environ={"PATH": "/usr/bin:/bin", "SWARMDECK_RUN_TOKEN": "t" * 43, "SWARMDECK_GATEWAY_URL": "http://gateway:8000"},
    )

    assert code == 1
    assert read_result(workdir)["outcome"] == "failed"
    assert "private" not in (workdir / ".swarmdeck" / "result.json").read_text(encoding="utf-8")
