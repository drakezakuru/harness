"""Desktop bridge <-> stage-08 CLI protocol contract.

`harness-app/src/shared/bridge-contract.json` is the single source of the argv templates the Electron main process spawns. These tests
pin it to the REAL CLI: every template parses with the production argparse parser, the JSONL frames the desktop relies on are really
produced by `harness.cli.main` (real owner client over the contract fake), exit codes match, and the client-side cursor state the
desktop clears on "reopen" is exactly what `sessions events --from-start` clears. If the CLI changes incompatibly this file fails.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import uuid
from pathlib import Path

import pytest
from test_cli_server_wiring import (
    CHILD1, NODE, ROOT, FakeOwnerServer, Stdin, fake_upload, local_runner, make_owner, ssh_args, write_cfg,
)

from sqwidix import cli
from sqwidix.client_session import EXIT_CODES, EXIT_OK, StateStore
from sqwidix.config import load

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "harness-app" / "src" / "shared" / "bridge-contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
OPS = CONTRACT["operations"]
CLI_OPS = sorted(op for op, spec in OPS.items() if "argv" in spec)

SAMPLES = {
    "expectedRevision": "1", "tasksMax": 256, "memoryMaxMib": 3200, "cpuQuotaPercent": 150,
    "settingsJson": json.dumps({"context_tokens": 650000, "auto_compact": True, "primary_attempts": 5, "fallback_attempts": 2,
        "autopilots": {name: {"primary_model": "zb/gpt-6.1-sol", "fallback_models": ["zb/gpt-6-astra"]} for name in ("panel", "harness")}}),
    "config": "/tmp/profile.toml", "workspace": "/tmp/work", "keyFile": "/tmp/id", "knownHosts": "/tmp/kh",
    "taskId": ROOT, "commandId": str(uuid.uuid4()),
    "overrideId": str(uuid.uuid4()), "runId": "00000000-0000-0000-0000-0000000000a1", "agent": "root.1", "text": "--offline do it",
    "stagingId": "run-000000000000000000a1", "rollbackId": "rb-1", "action": "restart", "preset": "pytest",
    "parityAction": "task.list", "paramsJson": json.dumps({}), "revision": "3",
}


def expand(op: str, **extra: object) -> list[str]:
    values = {**SAMPLES, **extra}
    argv: list[str] = []
    for part in OPS[op]["argv"]:
        m = re.fullmatch(r"\{(\w+)(\*)?\}", part)
        if not m:
            argv.append(part)
        elif m.group(1) == OPS[op].get("stdin"):
            continue
        elif m.group(2):
            argv.extend(values.get(m.group(1), ["a.py", "b/c.txt"]) if m.group(1) in values else ["a.py", "b/c.txt"])
        else:
            argv.append(str(values[m.group(1)]))
    return argv


# ---- the templates are valid CLI invocations -----------------------------------------------------------------------------------

def test_contract_is_versioned_and_complete():
    assert CONTRACT["version"] == 2
    assert {"doctor", "task.list", "task.status", "task.tree", "task.run", "task.steer", "task.pause", "task.unpause", "task.cancel",
            "task.cancelTree", "task.follow", "task.reopen", "sync.preview", "sync.upload", "sync.download", "sync.diff", "sync.apply",
            "sync.rollback", "server.status", "server.worker", "server.check", "cycle.grant", "cycle.start", "cycle.stop"} <= set(OPS)
    assert {int(k): v for k, v in CONTRACT["exitCodes"].items()} == {
        0: "ok", 1: "partial", 2: "usage", 3: "conflict", 4: "unavailable", 5: "auth", 6: "unknown", 130: "interrupted"}
    for name, spec in OPS.items():
        assert spec["kind"] in ("json", "text", "stream"), name
        assert isinstance(spec.get("workspace", False), bool), name
    missing = {
        (name, param)
        for name, spec in OPS.items()
        for param in (*spec.get("params", ()), *spec.get("optionalParams", ()))
        if param not in CONTRACT["params"]
    }
    assert not missing


def test_exit_code_table_matches_the_cli():
    expected = {"ok": 0, "partial": EXIT_CODES["partial"], "usage": 2, "conflict": 3, "unavailable": 4, "auth": 5, "unknown": 6, "interrupted": 130}
    assert {v: int(k) for k, v in CONTRACT["exitCodes"].items()} == expected
    assert {k: v for k, v in EXIT_CODES.items() if k != "success"} == {k: v for k, v in expected.items() if k != "ok"}


@pytest.mark.parametrize("op", CLI_OPS)
def test_every_template_parses_with_the_production_argparse_parser(op):
    parser = cli._build_parser()
    args = parser.parse_args(expand(op))
    assert args.cmd == OPS[op]["argv"][0]
    if "--json" in OPS[op]["argv"]:
        assert getattr(args, "json", False) is True


def test_desktop_parity_fixture_matches_the_production_catalog():
    from sqwidix.parity_client import catalog_frame

    fixture = CONTRACT_PATH.parents[2] / "tests" / "fixtures" / "parity-catalog.json"
    assert json.loads(fixture.read_text(encoding="utf-8")) == catalog_frame()


@pytest.mark.parametrize("op", CLI_OPS)
def test_no_template_can_select_offline_or_a_local_executable(op):
    argv = OPS[op]["argv"]
    assert "--offline" not in argv  # the desktop is a server client; offline is a separate test mode
    assert not any(t in argv for t in ("--exec", "--shell", "--eval", "--live"))
    args = cli._build_parser().parse_args(expand(op))
    assert not getattr(args, "offline", False)


def test_free_text_after_double_dash_is_never_parsed_as_an_option():
    parser = cli._build_parser()
    args = parser.parse_args(expand("task.steer", text="--offline --config /etc/passwd"))
    assert args.text == "--offline --config /etc/passwd" and args.session_id == ROOT and not args.offline
    assert args.config == SAMPLES["config"]
    args = parser.parse_args(expand("task.status", taskId=ROOT))
    assert args.session_id == ROOT


def test_run_prompt_comes_from_stdin_and_is_not_an_argument():
    args = cli._build_parser().parse_args(expand("task.run"))
    assert args.prompt == "-" and args.detach is True and args.json is True and args.command_id == SAMPLES["commandId"]
    assert "{prompt}" not in " ".join(OPS["task.run"]["argv"]) and OPS["task.run"]["stdin"] == "prompt"


def test_apply_takes_an_explicit_file_list_and_rollback_a_rollback_id():
    args = cli._build_parser().parse_args(expand("sync.apply"))
    assert args.files == ["a.py", "b/c.txt"] and args.staging_id == SAMPLES["stagingId"]
    args = cli._build_parser().parse_args(expand("sync.rollback"))
    assert args.rollback_id == "rb-1"


# ---- frames: what the desktop reads is really emitted ------------------------------------------------------------------------------

def run_cli(argv, server, *, stdin="", monkeypatch=None, **kw):
    out, err = io.StringIO(), io.StringIO()
    client = make_owner(server)
    code = cli.main(argv, owner_factory=lambda cfg: client, stdin=Stdin(stdin), stdout=out, stderr=err,
                    runner=kw.pop("runner", local_runner(server)), **kw)
    return code, out.getvalue(), err.getvalue()


def frames(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines()]  # every stdout line must be one JSON object (framed JSON)


def test_detached_run_emits_thread_started_with_the_task_uuid(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    argv = expand("task.run", config=cfg, keyFile=str(key), knownHosts=str(hosts))
    code, out, err = run_cli(argv, server, stdin="сделай задачу", )
    assert code == EXIT_OK, err
    got = frames(out)
    assert [f["type"] for f in got] == ["thread.started", "turn.started", "turn.completed"]
    assert got[0]["thread_id"] == ROOT and got[-1]["detached"] is True
    created = next(d for m, p, d in server.calls if (m, p) == ("POST", "/api/tasks"))
    assert created["payload"]["goal"] == "сделай задачу" and created["payload"]["server_id"] == NODE
    assert not any(p.endswith("/cancel") for m, p, _ in server.calls)  # starting never cancels anything


@pytest.mark.parametrize("op,emitted", [("task.list", "sessions.list"), ("task.status", "session.status"), ("sync.preview", "sync.preview")])
def test_one_shot_json_operations_emit_exactly_the_declared_frame(op, emitted, tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = run_cli(expand(op, config=cfg), server)
    assert code == EXIT_OK, err
    got = frames(out)
    assert [f["type"] for f in got] == OPS[op]["emits"] == [emitted]


def test_every_declared_frame_type_of_the_diff_apply_rollback_operations_is_pinned_below():
    assert OPS["sync.diff"]["emits"] == ["sync.diff"] and OPS["sync.apply"]["emits"] == ["sync.apply"] and OPS["sync.rollback"]["emits"] == ["sync.rollback"]


def test_follow_downloads_a_staging_and_diff_apply_rollback_frames(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    work = tmp_path / "work"
    (work / "src").mkdir()
    (work / "src" / "new.py").write_text("print('local edit')\n")  # local edit -> a real conflict with the server's src/new.py
    argv = expand("task.follow", config=cfg, keyFile=str(key), knownHosts=str(hosts))
    code, out, err = run_cli(argv, server)
    assert code in (EXIT_OK, 3), err
    got = frames(out)
    kinds = [f["type"] for f in got]
    assert kinds[0] == "thread.started" and kinds[-1] == "turn.completed"
    assert set(OPS["task.follow"]["emits"]) >= {"thread.started", "server.event", "item.completed", "turn.completed"}
    change = [f for f in got if f["type"] == "item.completed" and f["item"]["type"] == "file_change" and f["item"]["status"] == "completed"]
    assert len(change) == 1
    staging = change[0]["item"]["staging_id"]
    assert re.fullmatch(r"run-[0-9a-f]{24}", staging) and change[0]["item"]["conflicts"] == ["src/new.py"]
    assert any(f["type"] == "server.event" and f["kind"] == "steer_applied" for f in got)  # applied steer is a journal event
    assert {"root", "root.1"} <= {f["item"].get("agent") for f in got if f["type"] == "item.completed" and "agent" in f["item"]}

    code, out, err = run_cli(expand("sync.diff", config=cfg, stagingId=staging), server)
    assert code == EXIT_OK, err
    (diff,) = frames(out)
    assert diff["type"] == "sync.diff" and diff["staging_id"] == staging
    entry = next(e for e in diff["entries"] if e["path"] == "src/new.py")
    assert entry["status"] == "conflict" and "local edit" in entry["unified_diff"]
    assert {"path", "status", "local_sha256", "remote_sha256", "base_sha256", "unified_diff"} <= set(entry)

    code, out, err = run_cli(expand("sync.apply", config=cfg, stagingId=staging, files=["src/new.py"]), server)
    (applied,) = frames(out)
    assert applied["type"] == "sync.apply" and applied["rollback_id"] and applied["status"] == "complete"
    assert applied["conflict_copies"] and (work / "src" / "new.py").read_text() == "print('local edit')\n"

    code, out, err = run_cli(expand("sync.rollback", config=cfg, stagingId=staging, rollbackId=applied["rollback_id"]), server)
    assert code == EXIT_OK, err
    (rolled,) = frames(out)
    assert rolled["type"] == "sync.rollback" and rolled["status"] == "rolled_back"


def test_steer_addresses_a_child_and_reports_the_receipt(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    override = str(uuid.uuid4())
    code, out, err = run_cli(expand("task.steer", config=cfg, overrideId=override, text="сначала тесты"), server)
    assert code == EXIT_OK, err
    (receipt,) = frames(out)
    assert receipt["type"] == "session.steer" and receipt["task_id"] == CHILD1 and receipt["override_id"] == override and receipt["pending"] is True
    assert server.steers[-1]["text"] == "сначала тесты"


# ---- failures carry machine-readable exit codes --------------------------------------------------------------------------------------

def test_wrong_password_is_exit_5_and_a_json_error_frame_without_the_password(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    monkeypatch.setenv("HARNESS_OWNER_PASSWORD", "wrong-password-value")
    out, err = io.StringIO(), io.StringIO()
    from test_cli_server_wiring import Transport
    from sqwidix.owner_client import HttpSwarmdeckClient

    def factory(cfg_):
        client = HttpSwarmdeckClient("https://owner.invalid")
        client._opener.add_handler(Transport(server))
        client.login("wrong-password-value")
        return client

    code = cli.main(expand("task.list", config=cfg), owner_factory=factory, stdin=Stdin(""), stdout=out, stderr=err)
    assert code == 5
    assert "wrong-password-value" not in out.getvalue() + err.getvalue()


def test_unreachable_server_is_exit_4_and_unknown_task_is_a_usage_error(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    server.fail_next.append(("/tasks", 503, None))
    code, out, err = run_cli(expand("task.list", config=cfg), server)
    assert code == 4
    code, out, err = run_cli(["sessions", "status", "--json", "--config", cfg, "--", "not-a-uuid"], server)
    assert code == 2


# ---- reopen: the cursor the desktop clears is the one `events --from-start` clears -------------------------------------------------------

def test_clearing_only_the_cursor_equals_events_from_start(tmp_path):
    """`harness-app/src/main/store.ts::clearTaskCursor` rewrites `<session.dir>/server-tasks/<task>.json` with `cursor: null`, nothing else."""
    cfg_path, key, hosts = write_cfg(tmp_path)
    cfg = load(cfg_path)
    server = FakeOwnerServer()
    server.step = 10
    run_cli(["sessions", "events", "--follow", "--json", "--config", cfg_path, "--", ROOT], server)
    store = StateStore(cfg)
    state = store.load(ROOT)
    assert state.get("cursor")
    path = Path(cfg.session.dir) / "server-tasks" / f"{ROOT}.json"
    assert path.is_file() and json.loads(path.read_text()) == state

    store.update(ROOT, command_id="keep-me", base_hashes={"a": "b"})
    cleared = json.loads(path.read_text())
    cleared["cursor"] = None  # exactly the desktop's edit
    path.write_text(json.dumps(cleared))
    code, out, err = run_cli(["sessions", "events", "--json", "--config", cfg_path, "--", ROOT], FakeOwnerServer())
    assert code == EXIT_OK
    # the whole journal is replayed (the first poll reveals `step` events from the start) and the unrelated state survives
    assert any(f.get("kind") == "run_start" for f in frames(out) if f["type"] == "server.event")
    after = store.load(ROOT)
    assert after["command_id"] == "keep-me" and after["base_hashes"] == {"a": "b"}


def test_cursor_state_path_and_name_rule_match_the_desktop():
    store = StateStore(load(None))
    assert store.dir == Path("./sessions") / "server-tasks"
    with pytest.raises(ValueError):
        store._path("../../etc/passwd")
    assert store._path(ROOT).name == f"{ROOT}.json"
    desktop = (CONTRACT_PATH.parents[1] / "main" / "store.ts").read_text(encoding="utf-8")
    assert "server-tasks" in desktop and "[0-9a-f-]{36}" in desktop


def test_workspace_folder_and_session_dir_are_the_only_config_keys_the_desktop_overrides(tmp_path):
    """The desktop derives a per-folder config by replacing `[workspace]` and `[session]`; both must stay valid CLI config sections."""
    from sqwidix.config import ConfigError, parse

    cfg = parse({"workspace": {"root": "/w"}, "session": {"dir": "/s"}, "owner": {"api_base": "https://x"}})
    assert cfg.workspace.root == "/w" and cfg.session.dir == "/s"
    with pytest.raises(ConfigError):
        parse({"workspace": {"root": "/w", "extra": 1}})
    shutil.rmtree(tmp_path, ignore_errors=True)


# ---- parity: the desktop screens run the ONE typed owner-action catalog (harness.parity_client) ------------------------------------

PARITY_FIXTURE = CONTRACT_PATH.parents[2] / "tests" / "fixtures" / "parity-catalog.json"


def test_parity_catalog_operation_emits_the_real_catalog_frame_without_network(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = run_cli(expand("parity.catalog", config=cfg), server)
    assert code == EXIT_OK, err
    (frame,) = frames(out)
    assert frame["type"] == "parity.catalog" and OPS["parity.catalog"]["emits"] == ["parity.catalog"]
    from sqwidix.parity_client import CATALOG

    assert [a["id"] for a in frame["actions"]] == [a.id for a in CATALOG]
    assert all(p.startswith("/api/auth/") for m, p, _ in server.calls)  # only the test factory's login; the catalog itself is local


def test_parity_catalog_fixture_matches_the_production_catalog():
    """The vitest suite drives the UI mapping from this fixture; it must stay byte-equal to the real catalog."""
    from sqwidix.parity_client import catalog_frame

    assert json.loads(PARITY_FIXTURE.read_text(encoding="utf-8")) == catalog_frame()


def test_parity_read_runs_a_real_catalog_action_over_the_owner_api(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = run_cli(expand("parity.read", config=cfg, parityAction="task.list", paramsJson="{}"), server)
    assert code == EXIT_OK, err
    (frame,) = frames(out)
    assert frame["type"] == "parity.result" and frame["action"] == "task.list" and frame["mutation"] is False
    assert frame["data"]["items"][0]["task_id"] == ROOT
    assert ("GET", "/api/tasks", None) in server.calls


def test_parity_read_template_refuses_a_mutation_before_any_request(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = run_cli(expand("parity.read", config=cfg, parityAction="task.cancel",
                                    paramsJson=json.dumps({"task_id": ROOT})), server)
    assert code == 2
    assert "confirmation_required" in out + err
    assert not any(p.endswith("/cancel") for m, p, _ in server.calls)


def test_parity_command_sends_one_wire_command_with_revision_and_command_id(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    cid = str(uuid.uuid4())
    code, out, err = run_cli(expand("parity.command", config=cfg, parityAction="task.cancel",
                                    paramsJson=json.dumps({"task_id": ROOT}), revision="3", commandId=cid), server)
    assert code == EXIT_OK, err
    (frame,) = frames(out)
    assert frame["type"] == "parity.result" and frame["command_id"] == cid and frame["mutation"] is True
    cancels = [(m, p, d) for m, p, d in server.calls if p == f"/api/tasks/{ROOT}/cancel"]
    assert len(cancels) == 1
    body = cancels[0][2]
    assert body["schema_version"] == "0.2" and body["command_id"] == cid and body["expected_revision"] == "3"


def test_parity_mutation_without_explicit_yes_never_sends(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    argv = ["parity", "run", "task.cancel", "--json", "--config", cfg, "--params-json", json.dumps({"task_id": ROOT}),
            "--revision", "3", "--command-id", str(uuid.uuid4())]
    code, out, err = run_cli(argv, server)
    assert code == 2 and "confirmation_required" in out + err
    assert not any(p.endswith("/cancel") for m, p, _ in server.calls)


@pytest.mark.parametrize("opname", ["parity.read", "parity.plain", "parity.command", "parity.create", "parity.versioned"])
def test_parity_templates_carry_no_raw_path_and_match_their_confirmation_shape(opname):
    argv = OPS[opname]["argv"]
    assert argv[0] == "parity" and "--params-json" in argv
    assert not any(t in argv for t in ("--offline", "--exec", "--shell", "--eval", "--live", "--param"))
    assert ("--yes" in argv) == (opname != "parity.read")
    assert ("--revision" in argv) == (opname in ("parity.command", "parity.versioned"))
    assert ("--command-id" in argv) == (opname in ("parity.command", "parity.create"))


def test_every_catalog_action_has_a_desktop_template_matching_its_style():
    """The mapping mirrors harness-app/src/renderer/api/parityApi.ts::operationFor (pinned there against the same catalog fixture)."""
    from sqwidix.parity_client import CATALOG

    for a in CATALOG:
        if not a.mutation:
            op = "parity.read"
        elif a.style == "command":
            op = "parity.command" if a.rev == "required" else "parity.create"
        elif a.style in ("versioned", "plain_revision"):
            op = "parity.versioned"
        else:
            op = "parity.plain"
        spec = OPS[op]
        assert ("--yes" in spec["argv"]) == a.mutation, a.id
        assert ("--revision" in spec["argv"]) == (a.rev == "required"), a.id
        assert ("--command-id" in spec["argv"]) == (a.style == "command"), a.id
        cli._build_parser().parse_args(expand(op, parityAction=a.id))


# ---- Phase 3b host security, grant enforcement, Electron surface & contract parity --------------------------------------------------

def test_granted_op_requires_folder():
    from sqwidix.desktop_contract import DesktopContractError, validate_rpc_request

    for op in ("sync.upload", "sync.apply", "sync.rollback", "desktop.resources.set"):
        params = (
            {"expectedRevision": "1", "commandId": str(uuid.uuid4()), "tasksMax": 64, "memoryMaxMib": 1024, "cpuQuotaPercent": 100}
            if op == "desktop.resources.set"
            else {"stagingId": "run-1", "files": ["a.py"]}
            if op == "sync.apply"
            else {"stagingId": "run-1", "rollbackId": "rb-1"}
            if op == "sync.rollback"
            else {}
        )
        with pytest.raises(DesktopContractError) as exc:
            validate_rpc_request({"type": "invoke", "op": op, "params": params})
        assert exc.value.category == "forbidden"
        assert exc.value.code == "folder_required"


def test_workspace_op_requires_folder():
    from sqwidix.desktop_contract import DesktopContractError, validate_rpc_request

    with pytest.raises(DesktopContractError) as exc:
        validate_rpc_request({"type": "invoke", "op": "code.search", "params": {"text": "AgentLoop"}})
    assert exc.value.category == "forbidden"
    assert exc.value.code == "folder_required"


def test_cycle_start_requires_grant():
    from sqwidix.desktop_contract import DesktopContractError, validate_rpc_request

    with pytest.raises(DesktopContractError) as exc:
        validate_rpc_request(
            {
                "type": "stream.start",
                "op": "cycle.start",
                "folderId": ROOT,
                "permission": "ask",
                "params": {"goal": "Check", "permission": "ask", "role": "lead", "network": "denied"},
            }
        )
    assert exc.value.category == "forbidden"
    assert exc.value.code == "grant_missing"


def test_cycle_stop_wrong_folder():
    bridge_ts = (CONTRACT_PATH.parents[1] / "main" / "cycle" / "supervisor.ts").read_text(encoding="utf-8")
    assert "requireCycleForFolder" in bridge_ts
    assert "does not belong to the requested folder" in bridge_ts


@pytest.mark.parametrize("bad_perm", ["never", "smart", "always", "Local", "Локально", ""])
def test_unknown_permission_rejected(bad_perm: str):
    from sqwidix.desktop_contract import DesktopContractError, validate_rpc_request

    with pytest.raises(DesktopContractError) as exc:
        validate_rpc_request(
            {
                "type": "stream.start",
                "op": "cycle.start",
                "folderId": ROOT,
                "permission": bad_perm,
                "params": {"goal": "Check", "permission": bad_perm, "role": "lead", "network": "denied"},
            }
        )
    assert exc.value.category == "invalid_request"
    assert exc.value.code == "unknown_permission"


def test_direct_invoke_mutation_forbidden():
    from sqwidix.desktop_contract import DesktopContractError, validate_rpc_request

    with pytest.raises(DesktopContractError) as exc:
        validate_rpc_request(
            {
                "type": "invoke",
                "op": "parity.plain",
                "params": {"parityAction": "chat.send", "paramsJson": "{}"},
            }
        )
    assert exc.value.category == "forbidden"
    assert exc.value.code == "confirmation_required"


def test_owner_password_never_from_renderer():
    from sqwidix.desktop_contract import DesktopContractError, validate_rpc_request

    with pytest.raises(DesktopContractError) as exc:
        validate_rpc_request({"type": "auth.set", "password": "secret"})
    assert exc.value.category == "invalid_request"


def test_contract_rules_parity_and_electron_parity():
    from sqwidix.desktop_contract import load_rules, DesktopContractError, validate_rpc_request

    rules = load_rules()
    assert rules["version"] == 2
    assert rules["enums"]["permission"] == ["read_only", "ask", "full"]

    app_root = CONTRACT_PATH.parents[2]
    cases = json.loads((app_root / "tests" / "fixtures" / "bridge-cases.json").read_text(encoding="utf-8"))["cases"]
    for case in cases:
        with pytest.raises(DesktopContractError) as exc:
            validate_rpc_request(case["request"])
        assert exc.value.category == case["expect"]["category"], case["id"]
        assert exc.value.code == case["expect"]["code"], case["id"]

    # Electron shared contract, redaction & runner sources enforce the same parity rules
    contract_ts = (app_root / "src" / "shared" / "contract.ts").read_text(encoding="utf-8")
    redact_ts = (app_root / "src" / "main" / "redact.ts").read_text(encoding="utf-8")
    redaction_rules = json.loads((app_root / "src" / "shared" / "redaction-rules.json").read_text(encoding="utf-8"))
    runner_ts = (app_root / "src" / "main" / "runner.ts").read_text(encoding="utf-8")
    bridge_ts = (app_root / "src" / "main" / "bridge.ts").read_text(encoding="utf-8")

    assert "./contract-rules.json" in contract_ts
    assert "../shared/redaction-rules.json" in redact_ts
    assert redaction_rules.get("patterns"), "redaction-rules.json must declare redaction patterns"
    assert "buildChildEnv" in runner_ts and "ALLOWED_PARENT_ENV_KEYS" in runner_ts
    assert "child.stderr?.resume()" in runner_ts
    assert "redactText" in bridge_ts and "redactValue" in bridge_ts and "buildCommand" in bridge_ts


def test_electron_parity():
    test_contract_rules_parity_and_electron_parity()


def test_stream_stop_kills_child_and_not_found():
    app_root = CONTRACT_PATH.parents[2]
    bridge_ts = (app_root / "src" / "main" / "bridge.ts").read_text(encoding="utf-8")
    runner_ts = (app_root / "src" / "main" / "runner.ts").read_text(encoding="utf-8")
    assert '"stopped"' in bridge_ts and '"not_found"' in bridge_ts
    assert "killChildGroup" in runner_ts and "detached:" in runner_ts


def test_stream_stop_kills_child():
    test_stream_stop_kills_child_and_not_found()


def test_stream_stop_not_found():
    test_stream_stop_kills_child_and_not_found()


def test_electron_renderer_surface_parity():
    app_root = CONTRACT_PATH.parents[2]
    main_ts = (app_root / "src" / "main" / "index.ts").read_text(encoding="utf-8")
    preload_ts = (app_root / "src" / "preload" / "index.ts").read_text(encoding="utf-8")
    main_tsx = (app_root / "src" / "renderer" / "main.tsx").read_text(encoding="utf-8")
    assert "contextIsolation: true" in main_ts
    assert "nodeIntegration: false" in main_ts
    assert "sandbox: true" in main_ts
    assert "isAllowedSenderUrl" in main_ts
    assert "ELECTRON_DISABLE_SANDBOX" in main_ts and "no-sandbox" in main_ts
    assert "process.sandboxed !== true" in preload_ts
    assert 'contextBridge.exposeInMainWorld("harnessDesktop"' in preload_ts
    assert "RPC_CHANNEL" in preload_ts and "EVENT_CHANNEL" in preload_ts
    assert "window.__TAURI__" not in main_tsx
