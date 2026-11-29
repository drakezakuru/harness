"""Roy environment preflight ordering with offline helper/model/scratch fixtures."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def executable(path: Path, content: str) -> Path:
    path.write_text(content)
    path.chmod(0o700)
    return path


@pytest.fixture
def flow():
    # The real provisioner also requires protected ancestors; /tmp is world-writable.
    with tempfile.TemporaryDirectory(prefix="roy-environment 'quoted'-", dir=ROOT) as temporary:
        root = Path(temporary)
        base = root / "base"
        base.mkdir()
        (base / "product").write_text("original")
        (root / "prompt").write_text("task '$literal' $(not-a-command)")
        manifest = root / "profiles.json"
        manifest.write_text('{"schema":1,"profiles":{"python":{},"node":{}}}')
        pin = hashlib.sha256(manifest.read_bytes()).hexdigest()
        (root / "profiles.sha256").write_text(pin + "  profiles.json\n")
        registry = root / "models.json"
        registry.write_text(json.dumps({"version": 1, "default": "test/model", "providers": {
            "test": {"npm": "@ai-sdk/openai-compatible", "name": "offline",
                     "baseURL": "http://127.0.0.1:1/v1", "apiKey": "synthetic",
                     "models": {"model": {"name": "offline"}}}}}))
        bins = root / "bin"
        bins.mkdir()
        helper = executable(bins / "environment helper", f'''#!{sys.executable}
import argparse, json, os, sys
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument("action", choices=["prepare"])
for arg in ("profile", "workspace", "manifest", "manifest-sha256"):
    parser.add_argument("--" + arg, required=True)
a = parser.parse_args()
w = Path(a.workspace)
assert w.is_absolute() and (w / ".home").is_dir()
assert os.environ["HOME"] == str(w / ".home")
assert "PYTHONPATH" not in os.environ and "ROY_SOCKET" not in os.environ
assert os.environ["PYTHONNOUSERSITE"] == "1" and os.environ["PYTHONSAFEPATH"] == "1"
with (w.parent / "events").open("a") as stream:
    stream.write(json.dumps(vars(a)) + "\\n")
failure = w.parent / "failure"
failed = a.profile == "node" and failure.exists() and failure.read_text()
print(json.dumps({{"ready": not failed, "profile": a.profile,
                  "manifest_sha256": a.manifest_sha256}}))
if failed == "exit":
    sys.exit(23)
''')
        scratch = executable(bins / "scratch", '''#!/bin/bash
set -eu
if [ "$1" = copy-base ]; then cp -a "$3" "$5"; exit; fi
if [ "$1" = terminate ]; then exit; fi
receipt=""
while [ "$1" != -- ]; do
  if [ "$1" = --pid-file ]; then receipt="$2"; shift; fi
  shift
done
shift
printf '%s\\n' "$$" > "$receipt"
exec "$@"
''')
        executable(bins / "opencode", f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
w = Path.cwd()
for profile in ("python", "node"):
    receipt = json.loads((w / ".home/.environment-preflight" / (profile + ".json")).read_text())
    assert receipt["ready"] is True
with open(os.environ["EVENTS"], "a") as stream:
    stream.write(json.dumps({{"action": "model", "argv": sys.argv[1:], "home": os.environ["HOME"]}}) + "\\n")
''')
        env = {"PATH": f"{bins}:{os.environ['PATH']}", "HOME": str(root / "caller-home"),
               "ROY_BASE": str(base), "ROY_DIRPREFIX": str(root / "roy-"),
               "ROY_PREAMBLE": str(root / "absent"), "ROY_SOCKET": str(root / "absent.sock"),
               "ROY_MODELS_FILE": str(registry), "ROY_MODELS_BIN": str(ROOT / "deploy/roy-models"),
               "ROY_SCRATCH_BIN": str(scratch), "ROY_ENVIRONMENT_BIN": str(helper),
               "ROY_ENVIRONMENT_MANIFEST": str(manifest),
               "ROY_ENVIRONMENT_MANIFEST_SHA_FILE": str(root / "profiles.sha256"),
               "ROY_PID_FILE": str(root / "pid"), "EVENTS": str(root / "events")}
        yield root, env, pin


def launch(root, env):
    return subprocess.run(["bash", str(ROOT / "deploy/roy"), "launch", "agent", str(root / "prompt")],
                          env=env, capture_output=True, text=True, timeout=15)


def test_prepares_each_profile_before_model_launch_for_new_and_existing_workspace(flow):
    root, env, pin = flow
    workspace = root / "roy-agent"
    for _ in range(2):
        done = launch(root, env)
        assert done.returncode == 0, done.stderr
    events = [json.loads(line) for line in (root / "events").read_text().splitlines()]
    assert [event["action"] for event in events] == ["prepare", "prepare", "model"] * 2
    for index in (0, 1, 3, 4):
        assert events[index] == {"action": "prepare", "profile": ("python", "node")[index % 3],
                                 "workspace": str(workspace), "manifest": env["ROY_ENVIRONMENT_MANIFEST"],
                                 "manifest_sha256": pin}
    for index in (2, 5):
        argv = events[index]["argv"]
        assert argv[argv.index("--model") + 1] == "test/model"
        assert argv[argv.index("--variant") + 1] == "high"
        assert argv[-1] == (root / "prompt").read_text()
        assert events[index]["home"] == str(workspace / ".home")
    assert "ready; receipt=" in (workspace / ".home/.environment-preflight/environment.log").read_text()
    assert "ready; receipt=" not in done.stdout
    assert (workspace / "product").read_text() == "original"
    artifacts = workspace / ".home/.environment-preflight"
    assert artifacts.stat().st_mode & 0o777 == 0o700
    for artifact in artifacts.iterdir():
        assert artifact.stat().st_mode & 0o777 == 0o600
        assert artifact.stat().st_nlink == 1


@pytest.mark.parametrize("failure", ["exit", "not-ready"])
def test_prepare_failure_blocks_config_and_model_process(flow, failure):
    root, env, _ = flow
    (root / "failure").write_text(failure)
    done = launch(root, env)
    assert done.returncode != 0 and "environment preflight failed" in done.stderr
    events = [json.loads(line) for line in (root / "events").read_text().splitlines()]
    assert [event["profile"] for event in events] == ["python", "node"]
    assert not (root / "pid").exists()
    assert not (root / "roy-agent/opencode.json").exists()
    assert "model launch blocked" in (root / "roy-agent/.home/.environment-preflight/environment.log").read_text()


@pytest.mark.parametrize("artifact", ["python.json", "node.json", "environment.log"])
@pytest.mark.parametrize("link", ["symlink", "hardlink", "sentinel"])
def test_existing_artifact_links_and_foreign_sentinels_are_preserved(flow, artifact, link):
    root, env, _ = flow
    workspace = root / "roy-agent"
    artifacts = workspace / ".home/.environment-preflight"
    artifacts.mkdir(parents=True, mode=0o700)
    marker = artifacts / "managed.json"
    marker.write_text(json.dumps({"schema": 1, "manager": "roy-environment-preflight", "workspace": str(workspace)}))
    marker.chmod(0o600)
    sentinel = root / "owner-sentinel"
    sentinel.write_bytes(b"owner data: do not overwrite\n")
    sentinel.chmod(0o600)
    target = artifacts / artifact
    if link == "symlink":
        target.symlink_to(sentinel)
    elif link == "hardlink":
        target.hardlink_to(sentinel)
    else:
        target.write_bytes(sentinel.read_bytes())
        target.chmod(0o600)
    before = sentinel.read_bytes()
    inode = target.lstat().st_ino
    done = launch(root, env)
    assert done.returncode != 0 and "environment preflight failed" in done.stderr
    assert sentinel.read_bytes() == before
    assert target.lstat().st_ino == inode
    assert target.read_bytes() == before
    assert not (root / "events").exists()
    assert not (workspace / "opencode.json").exists()
    assert not (root / "pid").exists()


@pytest.mark.parametrize("location", [".home", ".home/.environment-preflight"])
@pytest.mark.parametrize("unsafe", ["symlink", "writable", "foreign"])
def test_existing_unsafe_or_foreign_artifact_directories_are_preserved(flow, location, unsafe):
    root, env, _ = flow
    workspace = root / "roy-agent"
    target = workspace / location
    target.parent.mkdir(parents=True, exist_ok=True)
    owner_directory = root / "owner-directory"
    owner_directory.mkdir()
    (owner_directory / "sentinel").write_text("owner work")
    if unsafe == "symlink":
        target.symlink_to(owner_directory, target_is_directory=True)
    else:
        target.mkdir()
        if unsafe == "writable":
            target.chmod(0o777)
        elif location == ".home/.environment-preflight":
            (target / "sentinel").write_text("foreign preflight folder")
        else:
            # Existing .home is allowed, but an unmarked artifact directory is not.
            (target / ".environment-preflight").mkdir()
    done = launch(root, env)
    assert done.returncode != 0 and "environment preflight failed" in done.stderr
    assert (owner_directory / "sentinel").read_text() == "owner work"
    assert sorted(p.name for p in owner_directory.iterdir()) == ["sentinel"]
    assert not (root / "events").exists()
    assert not (workspace / "opencode.json").exists()


def test_preflight_driver_ignores_pythonpath_and_workspace_user_site(flow):
    root, env, _ = flow
    # Registry invocations are existing launcher behavior, outside the new driver.
    registry_stub = executable(root / "models-stub", '''#!/bin/bash
case "$1" in
  default) printf '%s\\n' test/model ;;
  has) exit 0 ;;
  *) exit 99 ;;
esac
''')
    injected = root / "python-injection"
    injected.mkdir()
    payload = f"from pathlib import Path; Path({str(root / 'injected')!r}).write_text('executed')\n"
    (injected / "sitecustomize.py").write_text(payload)
    user_site = root / "roy-agent/.home/.local/lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    user_site.mkdir(parents=True)
    (user_site / "usercustomize.py").write_text(payload)
    (root / "profiles.sha256").write_text("invalid-pin\n")
    done = launch(root, {**env, "ROY_MODELS_BIN": str(registry_stub), "PYTHONPATH": str(injected),
                         "PYTHONUSERBASE": str(root / "roy-agent/.home/.local")})
    assert done.returncode != 0 and "environment preflight failed" in done.stderr
    assert not (root / "injected").exists()
    assert not (root / "events").exists()
    assert not (root / "pid").exists()


@pytest.mark.parametrize("failure", ["bad-pin", "wrong-hash", "writable-pin", "missing-tool"])
def test_invalid_operator_setup_blocks_before_helper_or_model(flow, failure):
    root, env, _ = flow
    if failure == "bad-pin":
        (root / "profiles.sha256").write_text("not-a-sha256\n")
    elif failure == "wrong-hash":
        (root / "profiles.sha256").write_text("0" * 64 + "\n")
    elif failure == "writable-pin":
        (root / "profiles.sha256").chmod(0o666)
    else:
        env["ROY_ENVIRONMENT_BIN"] = str(root / "missing-helper")
    done = launch(root, env)
    assert done.returncode != 0 and "environment preflight failed" in done.stderr
    assert not (root / "events").exists()
    assert not (root / "pid").exists()
    assert not (root / "roy-agent/opencode.json").exists()
