"""REPO-04 isolation comparison: mocked inodes, no namespace required."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENARIO = ROOT / "backend/scripts/code_action_scenario.py"


def _module():
    spec = importlib.util.spec_from_file_location("code_action_scenario", SCENARIO)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ENETUNREACH = {"attempted": True, "connected": False, "errno": 101, "errno_name": "ENETUNREACH"}


def test_different_inodes_prove_the_namespace():
    isolation = _module().build_isolation(4242, 9999, ENETUNREACH)
    assert isolation["namespace"] is True
    assert isolation["limitations"] == []
    assert isolation["runner_netns_inode"] == 4242 and isolation["scenario_netns_inode"] == 9999


def test_same_inode_keeps_the_socket_denial_limitation():
    isolation = _module().build_isolation(4242, 4242, {"attempted": True, "connected": False,
                                                       "errno": 1, "errno_name": "EPERM"})
    assert isolation["namespace"] is False
    assert isolation["limitations"] == ["network_scope=python-socket-denial"]


def test_missing_inode_is_documented():
    isolation = _module().build_isolation(None, 4242, ENETUNREACH)
    assert isolation["namespace"] is False
    assert isolation["limitations"] == ["network_namespace=inode_unavailable"]


def test_namespace_without_enetunreach_is_flagged():
    isolation = _module().build_isolation(1, 2, {"attempted": True, "connected": False,
                                                 "errno": 111, "errno_name": "ECONNREFUSED"})
    assert isolation["namespace"] is True
    assert isolation["limitations"] == ["network_probe=ECONNREFUSED"]


def test_namespace_with_a_successful_connection_is_flagged():
    isolation = _module().build_isolation(1, 2, {"attempted": True, "connected": True,
                                                 "errno": None, "errno_name": None})
    assert isolation["namespace"] is True
    assert isolation["limitations"] == ["network_probe=connected"]


def test_self_inode_is_readable():
    inode = _module().netns_inode()
    assert isinstance(inode, int) and inode > 0


def test_scenario_writes_netns_inode_and_the_isolation_block(tmp_path):
    out = tmp_path / "scenario.json"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / part) for part in ("backend", "harness/src", "."))
    proc = subprocess.run(
        [sys.executable, str(SCENARIO), "--out", str(out), "--runner-netns-inode", "12345"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=180, check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["verdict"] == "PASS"
    assert isinstance(report["netns_inode"], int)
    assert report["direct_network"]["attempted"] is True
    assert report["isolation"]["runner_netns_inode"] == 12345
    assert report["isolation"]["namespace"] is (report["netns_inode"] != 12345)
