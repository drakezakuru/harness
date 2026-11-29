import json
from pathlib import Path

import pytest

from dontdo.guards import harness_desktop as guard
from dontdo.guards.base import GuardViolation

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "harness-app" / "src" / "shared" / "bridge-contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
UUID = "00000000-0000-4000-8000-000000000103"


def test_the_real_bridge_contract_passes_the_guard():
    assert guard.check_contract(CONTRACT) == len(CONTRACT["operations"]) >= 20


def test_contract_uses_only_the_guards_vocabulary():
    assert {spec["argv"][0] for spec in CONTRACT["operations"].values()} <= guard.CLI_SUBCOMMANDS
    assert set(CONTRACT["params"]["preset"]) == guard.ALLOWED_PRESETS
    assert set(CONTRACT["params"]["action"]) == guard.WORKER_ACTIONS
    assert {s["grant"] for s in CONTRACT["operations"].values() if "grant" in s} <= guard.GRANTS


@pytest.mark.parametrize("name", ["rm", "", None, 5, "constructor", "task.run;ls", "TASK.RUN", "task.run "])
def test_operation_names_outside_the_contract_are_refused(name):
    with pytest.raises(GuardViolation):
        guard.check_operation(name, CONTRACT)


def test_known_operation_is_returned():
    assert guard.check_operation("task.steer", CONTRACT)["argv"][0] == "sessions"


@pytest.mark.parametrize("argv", [
    ["bash", "-c", "x"], ["--help"], [], ["sessions", "list", "--offline"], ["run", "--exec", "x"], ["sessions", "--shell=1"],
    ["sync", "preview", "--live"], ["sessions", "x{taskId}"], ["sessions", "show", "{unknown}"],
])
def test_dangerous_or_malformed_templates_are_refused(argv):
    with pytest.raises(GuardViolation):
        guard.check_template("x", {"argv": argv, "params": ["taskId"]})


def test_a_free_value_must_follow_a_flag_or_double_dash():
    with pytest.raises(GuardViolation):
        guard.check_template("x", {"argv": ["sessions", "show", "{taskId}"], "params": ["taskId"]})
    assert guard.check_template("x", {"argv": ["sessions", "show", "--", "{taskId}"], "params": ["taskId"]})
    assert guard.check_template("x", {"argv": ["run", "--task", "{prompt}"], "params": ["prompt"]})


def test_params_are_an_exact_typed_list():
    spec = CONTRACT["operations"]["task.steer"]
    ok = guard.check_params(spec, {"taskId": UUID, "agent": "root.2", "overrideId": UUID, "text": "--offline"})
    assert ok["text"] == "--offline"
    with pytest.raises(GuardViolation):
        guard.check_params(spec, {"taskId": UUID, "agent": "root", "overrideId": UUID, "text": "x", "argv": []})
    with pytest.raises(GuardViolation):
        guard.check_params(spec, {"taskId": "nope", "agent": "root", "overrideId": UUID, "text": "x"})


@pytest.mark.parametrize("key,value", [
    ("taskId", "x"), ("taskId", None), ("agent", "root.x"), ("agent", "../x"), ("text", ""), ("text", " "), ("text", "a\x00b"),
    ("text", "x" * 20_001), ("action", "kill"), ("preset", "bash"), ("stagingId", "--x"), ("stagingId", "a b"), ("rollbackId", "../x"),
    ("files", []), ("files", "a.py"), ("files", ["../x"]), ("files", ["/abs"]), ("files", ["a\\b"]), ("files", ["-x"]), ("files", ["a.py"] * 501),
    ("unknown", "x"),
])
def test_bad_parameters_are_refused(key, value):
    with pytest.raises(GuardViolation):
        guard.check_param(key, value)


@pytest.mark.parametrize("key,value", [
    ("taskId", UUID), ("agent", "root"), ("agent", "root.12"), ("agent", UUID), ("action", "restart"), ("preset", "git-diff"),
    ("stagingId", "run-000000000000000000a1"), ("files", ["src/new.py", "docs/a b.txt"]),
])
def test_good_parameters_are_accepted(key, value):
    assert guard.check_param(key, value) == value


@pytest.mark.parametrize("path", ["/", "", "relative", "/etc", "/usr", "/root", "/home/../etc", "/a\\b", None, "/a\x00b", "//x", "/home/u/"])
def test_unsafe_workspace_folders_are_refused(path):
    with pytest.raises(GuardViolation):
        guard.check_folder(path)


def test_normal_folder_is_accepted():
    assert guard.check_folder("/home/user/project") == "/home/user/project"
    assert guard.check_folder("/srv") == "/srv"


def test_grants_bind_the_effect_to_the_folder_and_staging():
    guard.check_grant(None, granted=None, folder_id=None)
    guard.check_grant("preview", granted={"folder_id": "f1"}, folder_id="f1")
    guard.check_grant("diff", granted={"folder_id": "f1", "staging_id": "s1"}, folder_id="f1", staging_id="s1")
    for kwargs in (
        dict(kind="preview", granted=None, folder_id="f1"),
        dict(kind="preview", granted={"folder_id": "f2"}, folder_id="f1"),
        dict(kind="diff", granted={"folder_id": "f1", "staging_id": "s2"}, folder_id="f1", staging_id="s1"),
        dict(kind="diff", granted={"folder_id": "f1"}, folder_id="f1", staging_id="s1"),
        dict(kind="preview", granted={"folder_id": "f1"}, folder_id=None),
        dict(kind="delete", granted={"folder_id": "f1"}, folder_id="f1"),
    ):
        with pytest.raises(GuardViolation):
            guard.check_grant(kwargs.pop("kind"), **kwargs)


def test_every_mutating_workspace_operation_of_the_contract_requires_a_grant():
    for name in ("task.run", "sync.upload", "sync.apply", "sync.rollback"):
        assert CONTRACT["operations"][name].get("grant") in guard.GRANTS, name
    for name, spec in CONTRACT["operations"].items():
        if spec.get("ssh"):
            assert spec["workspace"] is True, name


def test_environment_names_exclude_loader_and_runtime_hooks():
    assert guard.check_environment(["HARNESS_SYNTH_RESULT_DIR", "SSL_CERT_FILE"]) == ["HARNESS_SYNTH_RESULT_DIR", "SSL_CERT_FILE"]
    for bad in ("LD_PRELOAD", "NODE_OPTIONS", "ELECTRON_RUN_AS_NODE", "BASH_ENV", "lower", "A", "X Y", "", None, "DYLD_INSERT_LIBRARIES", "PYTHONSTARTUP"):
        with pytest.raises(GuardViolation):
            guard.check_environment([bad])


def test_ui_payloads_never_carry_secret_fields():
    guard.check_ipc_payload_keys(["ok", "frames", "text", "stderrTail", "error"])
    for key in ("password", "Cookie", "csrf_token", "access_token", "client_secret"):
        with pytest.raises(GuardViolation):
            guard.check_ipc_payload_keys(["ok", key])


def test_contract_mutations_are_caught_by_check_contract():
    bad = json.loads(json.dumps(CONTRACT))
    bad["operations"]["task.run"]["argv"].append("--offline")
    with pytest.raises(GuardViolation):
        guard.check_contract(bad)
    bad = json.loads(json.dumps(CONTRACT))
    bad["operations"]["sync.upload"]["workspace"] = False
    with pytest.raises(GuardViolation):
        guard.check_contract(bad)
    bad = json.loads(json.dumps(CONTRACT))
    bad["operations"]["x"] = {"argv": ["sh", "-c", "id"]}
    with pytest.raises(GuardViolation):
        guard.check_contract(bad)
    with pytest.raises(GuardViolation):
        guard.check_contract({"operations": {}})


def test_parity_templates_pass_the_guard():
    parity = {name: spec for name, spec in CONTRACT["operations"].items() if spec["argv"][0] == "parity"}
    assert parity and "parity" in guard.CLI_SUBCOMMANDS
    for name, spec in parity.items():
        assert guard.check_template(name, spec) == spec["argv"], name


@pytest.mark.parametrize("key,value", [
    ("parityAction", "task.list"), ("parityAction", "findings.owner_actions"), ("parityAction", "budget.view"),
    ("paramsJson", "{}"), ("paramsJson", '{"task_id": "00000000-0000-4000-8000-000000000103"}'),
    ("revision", "3"), ("revision", "9223372036854775807"),
])
def test_good_parity_parameters_are_accepted(key, value):
    assert guard.check_param(key, value) == value


@pytest.mark.parametrize("key,value", [
    ("parityAction", "--offline"), ("parityAction", "../x"), ("parityAction", ""), ("parityAction", "a b"), ("parityAction", None),
    ("paramsJson", ""), ("paramsJson", "[]"), ("paramsJson", "null"), ("paramsJson", "{"), ("paramsJson", "x" * 32_769),
    ("paramsJson", '{"a":1}\x00'), ("paramsJson", None),
    ("revision", "0"), ("revision", "-1"), ("revision", "1.5"), ("revision", "9223372036854775808"), ("revision", 3),
])
def test_bad_parity_parameters_are_refused(key, value):
    with pytest.raises(GuardViolation):
        guard.check_param(key, value)
