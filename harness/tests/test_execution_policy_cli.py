import copy
import json
import uuid
import io

import pytest

from desktop_resource_fixture import CATALOG, POLICY, SETTINGS, run
from harness.execution_policy import settings, settings_json
from test_desktop_resources import settings_tls
from test_cli_server_wiring import PASSWORD
from harness import cli


def args(value=None, identifier=None, revision="1"):
    return ["execution-policy", "set", "--expected-revision", revision, "--command-id", identifier or str(uuid.uuid4()),
            "--settings-json", json.dumps(SETTINGS if value is None else value)]


def test_policy_get_edit_put_models_and_ordered_fallbacks(settings_tls):
    srv, cfg = settings_tls
    assert run(cfg, ["execution-policy", "show"])[1]["settings"] == SETTINGS
    catalog = run(cfg, ["execution-policy", "models"])[1]
    assert catalog["models"][1]["declared"] and catalog["models"][1]["context_tokens"] is None
    value = copy.deepcopy(SETTINGS)
    value["context_tokens"] = 500000
    value["autopilots"]["harness"]["fallback_models"] = ["zb/us.anthropic.claude-opus-4-6-v1", "zb/gpt-6-astra"]
    command = args(value)
    code, receipt, _ = run(cfg, command)
    assert code == 0 and receipt["revision"] == "2" and receipt["settings"] == value
    assert receipt["settings"]["fallback_attempts"] == 2  # total, regardless of fallback count
    assert srv.fake.calls[-1][1:] == (POLICY, {"expected_revision": "1", "command_id": command[5], "settings": value})
    assert run(cfg, command)[1] == receipt and srv.fake.effects == 1
    assert run(cfg, args())[0] == 3


@pytest.mark.parametrize("mode", ["unknown", "503_stale_revision", "503_idempotency_conflict", "503_forbidden"])
def test_policy_unknown_preserves_exact_command_and_auth(settings_tls, mode):
    srv, cfg = settings_tls
    command = args()
    srv.fake.mode = mode
    code, failure, _ = run(cfg, command)
    assert code == 6 and failure["outcome_unknown"] is True
    assert failure["code"] == "operation_unknown"
    assert run(cfg, ["execution-policy", "show"])[1]["revision"] == "2"
    srv.fake.mode = "403"
    assert run(cfg, command)[0] == 5
    srv.fake.mode = None
    assert run(cfg, command)[0] == 0 and srv.fake.effects == 1
    bodies = [c[2] for c in srv.fake.calls if c[0] == "PUT"]
    assert bodies == [bodies[0]] * 3
    srv.fake.mode = "401"
    assert run(cfg, ["execution-policy", "models"])[0] == 5


@pytest.mark.parametrize("key,bad", [("context_tokens", True), ("context_tokens", 31999), ("context_tokens", 1000001),
    ("primary_attempts", 0), ("primary_attempts", 11), ("fallback_attempts", -1), ("fallback_attempts", 6), ("auto_compact", 1)])
def test_strict_policy_bounds(key, bad):
    with pytest.raises(ValueError):
        settings({**SETTINGS, key: bad})


def test_bad_model_duplicates_and_json_do_not_reach_api(settings_tls):
    srv, cfg = settings_tls
    value = copy.deepcopy(SETTINGS)
    value["autopilots"]["panel"]["fallback_models"] = [value["autopilots"]["panel"]["primary_model"]]
    assert run(cfg, args(value))[0] == 2
    assert not [c for c in srv.fake.calls if c[1] in (POLICY, CATALOG)]
    with pytest.raises(ValueError):
        settings_json('{"context_tokens":1,"context_tokens":650000}')


@pytest.mark.parametrize("mode", ["same_revision", "wrong_revision", "changed_value"])
def test_policy_http_success_requires_exact_receipt(settings_tls, mode):
    srv, cfg = settings_tls
    srv.fake.mode = mode
    command = args()
    code, frame, _ = run(cfg, command)
    assert code != 0 and frame["outcome_unknown"] is True
    assert run(cfg, command)[1]["revision"] == "2"
    assert srv.fake.effects == 1


@pytest.mark.parametrize("command", [["execution-policy", "show"], args()])
@pytest.mark.parametrize("json_mode", [False, True])
def test_policy_untrusted_error_metadata_never_exposes_password(settings_tls, command, json_mode):
    srv, cfg = settings_tls
    srv.fake.mode = "hostile_metadata"
    out, err = io.StringIO(), io.StringIO()
    argv = [*command, "--config", str(cfg)] + (["--json"] if json_mode else [])
    assert cli.main(argv, stdout=out, stderr=err) != 0
    assert PASSWORD not in out.getvalue() + err.getvalue()
