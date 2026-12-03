"""Tests for `SID-08` Local Send: uses `cycle.start` / sidecar strictly without SSH/`task.run`/`--detach`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.desktop_contract import DesktopContractError, load_contract, validate_rpc_request


ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = ROOT / "harness-app" / "src" / "shared" / "bridge-contract.json"
CORPUS_DIR = ROOT / "harness-app" / "tests" / "fixtures" / "protocol"


def test_local_send_uses_cycle_start_not_task_run():
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    spec = contract["operations"]["cycle.start"]
    assert spec["transport"] == "sidecar"
    assert spec["folder"] == "required"
    assert spec["grant"] == "cycle"
    argv = spec["argv"]
    assert argv[0] == "sidecar"
    assert "--detach" not in argv
    assert "{keyFile}" not in argv
    assert "{knownHosts}" not in argv
    assert not spec.get("ssh")

    # task.run remains isolated server-SSH flow and cannot hijack local cycle flow
    assert contract["operations"]["task.run"]["ssh"] is True
    assert "--detach" in contract["operations"]["task.run"]["argv"]

    # Golden corpus commands do not emit SSH/detach flags
    cmd_lines = [json.loads(line) for line in (CORPUS_DIR / "commands.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    start_cmd = next(c for c in cmd_lines if c["cmd"] == "start")
    assert "ssh" not in start_cmd and "detach" not in start_cmd


@pytest.mark.parametrize("bad_field", ["ssh", "detach", "keyFile", "knownHosts", "host", "commandId", "argv", "exec"])
def test_local_send_rejects_ssh_fields(bad_field: str):
    load_contract()
    with pytest.raises(DesktopContractError) as exc:
        validate_rpc_request(
            {
                "type": "stream.start",
                "op": "cycle.start",
                "folderId": "00000000-0000-4000-8000-000000000001",
                "permission": "ask",
                "params": {
                    "goal": "Refactor local helper",
                    "permission": "ask",
                    "role": "lead",
                    "network": "denied",
                    bad_field: "evil-value",
                },
            }
        )
    assert exc.value.category == "invalid_request"
    assert exc.value.code == "unexpected_param"
