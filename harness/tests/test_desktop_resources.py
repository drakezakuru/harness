import uuid
import io

import pytest

from desktop_resource_fixture import LIMITS, RESOURCE, SettingsTLS, run
from sqwidix.desktop_resources import update
from test_cli_server_wiring import PASSWORD
from sqwidix import cli


@pytest.fixture
def settings_tls(tmp_path, monkeypatch):
    server = SettingsTLS(tmp_path / "tls")
    monkeypatch.setenv("SSL_CERT_FILE", str(server.cert))
    monkeypatch.setenv("SQWIDIX_OWNER_PASSWORD", PASSWORD)
    cfg = server.config(tmp_path)
    yield server, cfg
    server.close()


def set_args(identifier=None, revision="1", tasks=300):
    return ["desktop-resources", "set", "--expected-revision", revision, "--command-id", identifier or str(uuid.uuid4()),
            "--tasks-max", str(tasks), "--memory-max-mib", "3200", "--cpu-quota-percent", "150"]


def test_desktop_resources_tls_get_put_replay_and_cas(settings_tls):
    srv, cfg = settings_tls
    assert run(cfg, ["desktop-resources", "show"])[1]["limits"] == LIMITS
    args = set_args()
    code, receipt, _ = run(cfg, args)
    assert code == 0 and receipt["revision"] == "2" and receipt["limits"]["tasks_max"] == 300
    assert srv.fake.calls[-1] == ("PUT", RESOURCE, {"expected_revision": "1", "command_id": args[5], "limits": {**LIMITS, "tasks_max": 300}})
    assert run(cfg, args)[1] == receipt and srv.fake.effects == 1
    assert run(cfg, set_args(revision="1"))[0] == 3
    assert run(cfg, set_args(identifier=args[5], tasks=301))[0] == 3
    assert run(cfg, set_args(revision="2"))[1]["revision"] == "3"  # same values, new command


@pytest.mark.parametrize("mode", ["unknown", "503", "503_stale_revision", "503_idempotency_conflict", "503_forbidden"])
def test_unknown_get_is_not_receipt_exact_replay(settings_tls, mode):
    srv, cfg = settings_tls
    srv.fake.mode = mode
    args = set_args()
    code, failure, _ = run(cfg, args)
    assert code == 6 and failure["outcome_unknown"] is True
    assert failure["code"] == "operation_unknown"
    assert run(cfg, ["desktop-resources", "show"])[1]["revision"] == "2"
    assert run(cfg, args)[0] == 0 and srv.fake.effects == 1
    assert [c[2] for c in srv.fake.calls if c[0] == "PUT"] == [srv.fake.calls[0][2]] * 2


@pytest.mark.parametrize("mode", ["401", "403"])
def test_auth_csrf_definite_refusal(settings_tls, mode):
    srv, cfg = settings_tls
    srv.fake.mode = mode
    code, frame, _ = run(cfg, set_args())
    assert code == 5 and frame["outcome_unknown"] is False and srv.fake.effects == 0


@pytest.mark.parametrize("key,value", [("tasks_max", True), ("tasks_max", 31), ("tasks_max", 1025),
    ("memory_max_mib", 511), ("memory_max_mib", 6145), ("cpu_quota_percent", 24), ("cpu_quota_percent", 401), ("tasks_max", 32.0)])
def test_strict_bounds(key, value):
    with pytest.raises(ValueError):
        update("1", str(uuid.uuid4()), {**LIMITS, key: value})


def test_invalid_uuid_revision_and_bounds_never_reach_tls(settings_tls):
    srv, cfg = settings_tls
    for args in (set_args("invalid"), set_args(revision="0"), set_args(tasks=31)):
        assert run(cfg, args)[0] == 2
    assert not [call for call in srv.fake.calls if call[1] == RESOURCE]


@pytest.mark.parametrize("mode", ["same_revision", "wrong_revision", "changed_value"])
def test_success_http_requires_exact_command_receipt(settings_tls, mode):
    srv, cfg = settings_tls
    srv.fake.mode = mode
    command = set_args()
    code, frame, _ = run(cfg, command)
    assert code != 0 and frame["outcome_unknown"] is True
    assert run(cfg, command)[1]["revision"] == "2"  # exact replay, no new effect
    assert srv.fake.effects == 1


@pytest.mark.parametrize("command", [["desktop-resources", "show"], set_args()])
@pytest.mark.parametrize("json_mode", [False, True])
def test_untrusted_error_metadata_never_exposes_password(settings_tls, command, json_mode):
    srv, cfg = settings_tls
    srv.fake.mode = "hostile_metadata"
    out, err = io.StringIO(), io.StringIO()
    args = [*command, "--config", str(cfg)] + (["--json"] if json_mode else [])
    assert cli.main(args, stdout=out, stderr=err) != 0
    assert PASSWORD not in out.getvalue() + err.getvalue()
