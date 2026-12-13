"""H-PARITY-E2E — stage 9 / 04-E acceptance suite.

One set of checks for the whole Full Harness matrix:
  * reconciliation of the parity matrix (§4 of 04-ПЛАН-ФУЛЛ-ХАРНЕСС.md) against the three
    real client surfaces (typed CLI catalog + parser, desktop bridge contract, production
    FastAPI route table);
  * the four cross-UI end-to-end scenarios run through the real CLI/client state machine
    (the same one Electron spawns and the phone panel reads);
  * one live CLI process over a real TLS loopback socket.

Nothing here fakes a result: the owner API stand-in is the same contract fake used by the
rest of harness/tests; the real backend/panel/desktop gates are separate commands recorded
in REPORT.md.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_cli_server_wiring import (
    CHILD1,
    CHILD2,
    NODE,
    REF,
    ROOT,
    RUN,
    FakeOwnerServer,
    Stdin,
    fake_upload,
    local_runner,
    make_owner,
    ssh_args,
    write_cfg,
)

from sqwidix import cli
from sqwidix.client_session import EXIT_CONFLICT, EXIT_OK
from sqwidix.parity_client import BY_ID, CATALOG

REPO = Path(__file__).resolve().parents[2]
BRIDGE_CONTRACT = REPO / "harness-app" / "src" / "shared" / "bridge-contract.json"
PARITY_MATRIX = REPO / "harness-app" / "parity" / "matrix.json"
PYTHON = Path(sys.executable)

# §4 of 04-ПЛАН-ФУЛЛ-ХАРНЕСС.md: category -> (catalog areas, CLI surfaces).
MATRIX_4 = {
    "chat.plan": ({"chat", "plans"}, ("sqwidix chat", "sqwidix run")),
    "agents.tree": ({"tasks"}, ("harness sessions show --agent", "harness parity run task.tree")),
    "agents.control": ({"tasks"}, ("harness sessions steer", "harness sessions pause")),
    "workspace.sync": (set(), ("harness sync preview", "harness sync upload", "harness sync download",
                               "harness sync diff", "harness sync apply", "harness sync rollback")),
    "server.control": ({"servers", "copies"}, ("harness server status", "harness server worker", "harness server clean")),
    "server.presets": ({"servers"}, ("harness server check",)),
    "tasks.asks.approvals": ({"tasks", "asks", "approvals", "rollback"}, ("harness parity run",)),
    "findings.feed": ({"findings", "feed", "feeds"}, ("harness parity run",)),
    "money.models": ({"finance", "keys", "models"}, ("harness doctor", "harness parity run")),
}

# One authoritative production route per §4 row, checked against the real FastAPI app.
API_ROUTE = {
    "chat.plan": ("GET", "/api/v1/royal/sessions"),
    "agents.tree": ("GET", "/api/v1/royal/tasks/{}/tree"),
    "agents.control": ("POST", "/api/v1/royal/tasks/{}/steer"),
    "workspace.sync": ("GET", "/api/harness/runs/{}/result"),
    "server.control": ("GET", "/api/roy/nodes"),
    "server.presets": ("GET", "/api/harness/servers/{}/operations"),
    "tasks.asks.approvals": ("GET", "/api/tasks"),
    "findings.feed": ("GET", "/api/findings"),
    "money.models": ("GET", "/api/budget"),
}


def _run(argv, server, *, stdin="", **kw):
    out, err = io.StringIO(), io.StringIO()
    client = make_owner(server)
    code = cli.main(argv, owner_factory=lambda cfg: client, stdin=Stdin(stdin), stdout=out, stderr=err,
                    runner=kw.pop("runner", local_runner(server)), **kw)
    return code, out.getvalue(), err.getvalue()


def _frames(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines()]


def _contract() -> dict:
    return json.loads(BRIDGE_CONTRACT.read_text(encoding="utf-8"))


def _matrix() -> dict:
    return json.loads(PARITY_MATRIX.read_text(encoding="utf-8"))


def _routes() -> set[tuple[str, str]]:
    import uuid as _uuid

    from swarmdeck.api.app import create_app
    from swarmdeck.api.auth import AuthContext
    from swarmdeck.services.commands import PrincipalKind

    owner = _uuid.UUID(int=1001)
    auth = SimpleNamespace(authenticate=AsyncMock(return_value=AuthContext(
        principal_id=owner, principal_kind=PrincipalKind.owner, owner_id=owner)))
    app = create_app(object(), auth)
    found: set[tuple[str, str]] = set()
    for route in app.routes:
        for effective in (route.effective_route_contexts() if hasattr(route, "effective_route_contexts") else [route]):
            path = getattr(effective, "path", None)
            for method in getattr(effective, "methods", None) or ():
                if path:
                    found.add((method, re.sub(r"\{[^}]+\}", "{}", path)))
    return found


# ---- 1. Parity matrix reconciliation ---------------------------------------------------------------------------------

def test_matrix_fixture_matches_the_four_plan_categories():
    rows = _matrix()["rows"]
    assert {row["id"] for row in rows} == set(MATRIX_4)
    assert len(rows) == 9
    assert _matrix()["source_of_truth"] == "backend/swarmdeck (single control plane)"


def test_every_matrix_category_has_all_three_client_surfaces():
    parser = cli._build_parser()
    subparsers = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
    catalog_areas = {action.area for action in CATALOG}
    contract_ops = set(_contract()["operations"])
    for row in _matrix()["rows"]:
        category = row["id"]
        areas, cli_surfaces = MATRIX_4[category]
        for command in cli_surfaces:
            tokens = command.split()
            first = tokens[1] if tokens[0] in {"sqwidix", "harness"} else tokens[0]
            assert first in subparsers.choices, f"{category}: CLI command {command!r} is unknown to the parser"
        if areas:
            assert areas & catalog_areas, f"{category}: no CLI catalog area for {sorted(areas)}"
        assert row["panel"] and row["cli"] and row["desktop"], category
        assert set(row["ops"]) <= contract_ops, f"{category}: desktop bridge contract misses {set(row['ops']) - contract_ops}"
        if category == "findings.feed":
            assert {"findings", "feed", "feeds"} <= catalog_areas  # the gap stage 9 closes


@pytest.mark.server_deps
def test_every_matrix_category_points_at_a_real_production_route():
    routes = _routes()
    for category, expected in API_ROUTE.items():
        assert expected in routes, f"{category}: {expected} is not a production route"


@pytest.mark.server_deps
def test_new_reconnaissance_actions_are_read_only_and_use_the_panel_routes():
    for action_id in ("findings.list", "findings.owner_actions", "feed.get", "feeds.list", "feeds.items", "feeds.feed_items"):
        action = BY_ID[action_id]
        assert action.mutation is False and action.style != "command", action_id
        assert action.method == "GET", action_id
        assert (action.method, re.sub(r"\{[^}]+\}", "{}", action.path)) in _routes(), action_id


# ---- 2. The four end-to-end scenarios, one CLI state machine --------------------------------------------------------

def test_e2e_01_select_folder_preview_upload_workspace_revision(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    code, out, err = _run(["sync", "preview", "--json", "--config", cfg], server)
    assert code == EXIT_OK, err
    preview = json.loads(out)
    assert preview["type"] == "sync.preview" and "hello.py" in preview["files"]
    fake_upload(monkeypatch)
    code, out, err = _run(["run", "--json", "-o", str(tmp_path / "last.txt"), "--config", cfg, *ssh_args(key, hosts)],
                          server, stdin="сделай задачу\n")
    assert code == EXIT_OK, err
    frames = _frames(out)
    assert frames[0]["type"] == "thread.started" and frames[0]["workspace_revision"] == REF
    created = [d for m, p, d in server.calls if (m, p) == ("POST", "/api/tasks")]
    assert created and created[0]["payload"]["workspace_revision"] == REF
    assert created[0]["payload"]["execution"] == "harness" and created[0]["payload"]["server_id"] == NODE


def test_e2e_02_task_from_client_starts_agent_and_two_subagents(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    assert _run(["run", "--json", "--config", cfg, *ssh_args(key, hosts)], server, stdin="сделай задачу\n")[0] == EXIT_OK
    code, out, err = _run(["parity", "run", "task.tree", "--params-json", json.dumps({"task_id": ROOT}),
                           "--json", "--config", cfg], server)
    assert code == EXIT_OK, err
    tree = json.loads(out)["data"]["tree"]
    assert tree["task_id"] == ROOT and tree["depth"] == 0 and len(tree["children"]) == 2
    assert {child["task_id"] for child in tree["children"]} == {CHILD1, CHILD2}
    code, out, err = _run(["parity", "run", "task.events", "--params-json", json.dumps({"task_id": ROOT}),
                           "--json", "--config", cfg], server)
    assert code == EXIT_OK, err
    kinds = [item["kind"] for item in json.loads(out)["data"]["items"]]
    assert "run_start" in kinds and "agent_report" in kinds and "steer_applied" in kinds


def test_e2e_03_client_closed_phone_reopens_tree_and_steers_child(tmp_path, monkeypatch):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    fake_upload(monkeypatch)
    client = make_owner(server)
    original = client.events

    def closed(*args, **kwargs):
        raise KeyboardInterrupt

    client.events = closed
    out, err = io.StringIO(), io.StringIO()
    cli.main(["run", "долгая задача", "--config", cfg, *ssh_args(key, hosts)],
             owner_factory=lambda c: client, stdin=Stdin(""), stdout=out, stderr=err, runner=local_runner(server))
    client.events = original
    assert not [c for c in server.calls if c[1].endswith("/cancel")]  # closing the desktop never cancels the server run
    assert server.state == "running"

    phone = make_owner(server)  # a brand-new client/session: the phone panel reads the same task
    tree = phone.task_tree(ROOT)["tree"]
    assert {child["task_id"] for child in tree["children"]} == {CHILD1, CHILD2}
    code, out, err = _run(["sessions", "steer", ROOT, "сначала тесты", "--agent", "root.1", "--json", "--config", cfg], server)
    assert code == EXIT_OK, err
    receipt = json.loads(out)
    assert receipt["type"] == "session.steer" and receipt["task_id"] == CHILD1 and receipt["pending"] is True
    assert server.steers[-1]["text"] == "сначала тесты"


def test_e2e_04_completion_download_diff_apply_and_rollback(tmp_path):
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    server.result_files = {"hello.py": b"print('server')\n", "added.py": b"new\n"}
    ssh = ssh_args(key, hosts)
    code, out, err = _run(["sync", "download", "--run", RUN, "--staging-id", "e2e", "--json", "--config", cfg, *ssh], server)
    assert code == EXIT_OK, err
    assert json.loads(out)["files"] == ["added.py", "hello.py"]
    code, out, err = _run(["sync", "diff", "--staging-id", "e2e", "--json", "--fail-on-conflict", "--config", cfg], server)
    assert code == EXIT_CONFLICT, err
    assert json.loads(out)["conflicts"] == ["hello.py"]
    code, out, err = _run(["sync", "apply", "--staging-id", "e2e", "--json", "--config", cfg], server)
    applied = json.loads(out)
    assert code == EXIT_OK and applied["applied"] == ["added.py"] and applied["conflict_copies"] == ["hello.py.conflict-e2e"]
    assert (tmp_path / "work" / "hello.py").read_text() == "print('local')\n"
    code, out, err = _run(["sync", "rollback", "--staging-id", "e2e", "--rollback-id", applied["rollback_id"],
                           "--json", "--config", cfg], server)
    assert code == EXIT_OK and json.loads(out)["status"] == "rolled_back"
    assert not (tmp_path / "work" / "added.py").exists()


def test_single_e2e_journey_all_four_scenarios_in_sequence(tmp_path, monkeypatch):
    """The same task object travels through all four scenarios without a reset."""
    cfg, key, hosts = write_cfg(tmp_path)
    server = FakeOwnerServer()
    ssh = ssh_args(key, hosts)
    preview = _run(["sync", "preview", "--json", "--config", cfg], server)
    assert preview[0] == EXIT_OK and "hello.py" in json.loads(preview[1])["files"]
    fake_upload(monkeypatch)
    started = _run(["run", "--json", "--config", cfg, *ssh], server, stdin="сделай задачу\n")
    assert started[0] == EXIT_OK, started[2]
    revision = _frames(started[1])[0]["workspace_revision"]
    created = [d for m, p, d in server.calls if (m, p) == ("POST", "/api/tasks")][0]
    assert created["payload"]["workspace_revision"] == revision == REF

    tree = _run(["parity", "run", "task.tree", "--params-json", json.dumps({"task_id": ROOT}),
                 "--json", "--config", cfg], server)
    children = {child["task_id"] for child in json.loads(tree[1])["data"]["tree"]["children"]}
    assert tree[0] == EXIT_OK and children == {CHILD1, CHILD2}

    steer = _run(["sessions", "steer", ROOT, "сначала тесты", "--agent", "root.1", "--json", "--config", cfg], server)
    assert steer[0] == EXIT_OK and server.steers[-1]["task"] == CHILD1

    server.result_files = {"hello.py": b"print('server')\n", "added.py": b"new\n"}
    assert _run(["sync", "download", "--run", RUN, "--staging-id", "journey", "--json", "--config", cfg, *ssh], server)[0] == EXIT_OK
    diff = _run(["sync", "diff", "--staging-id", "journey", "--json", "--fail-on-conflict", "--config", cfg], server)
    assert diff[0] == EXIT_CONFLICT and json.loads(diff[1])["conflicts"] == ["hello.py"]
    applied = json.loads(_run(["sync", "apply", "--staging-id", "journey", "--json", "--config", cfg], server)[1])
    assert applied["applied"] == ["added.py"] and (tmp_path / "work" / "hello.py").read_text() == "print('local')\n"
    rolled = _run(["sync", "rollback", "--staging-id", "journey", "--rollback-id", applied["rollback_id"],
                   "--json", "--config", cfg], server)
    assert rolled[0] == EXIT_OK and json.loads(rolled[1])["status"] == "rolled_back"


# ---- 3. One live CLI process over a real TLS socket ----------------------------------------------------------------

pytestmark_tls = pytest.mark.skipif(shutil.which("openssl") is None, reason="loopback TLS needs the openssl CLI")


@pytestmark_tls
def test_live_e2e_cli_process_over_real_tls(tmp_path):
    from test_cli_server_e2e import TlsOwnerServer

    fake = FakeOwnerServer()
    fake.result_files = {}  # no remote rsync in a standalone process; the result manifest is authoritative
    tls = TlsOwnerServer(fake, tmp_path)
    try:
        cfg, _, _ = write_cfg(tmp_path)
        Path(cfg).write_text(Path(cfg).read_text(encoding="utf-8").replace("https://owner.invalid", tls.url))
        env = {
            "PATH": Path(sys.executable).parent.as_posix(),
            "PYTHONPATH": os.pathsep.join([
                (REPO / "harness" / "src").as_posix(),
                (REPO / "harness-remote" / "src").as_posix(),
            ]),
            "SSL_CERT_FILE": str(tls.cert),
            "HARNESS_OWNER_PASSWORD": "synthetic-owner-password",
            "HOME": str(tmp_path),
        }
        steps = [
            ["sessions", "list", "--json", "--config", cfg],
            ["parity", "run", "task.tree", "--params-json", json.dumps({"task_id": ROOT}), "--json", "--config", cfg],
            ["sessions", "steer", ROOT, "сначала тесты", "--agent", "root.1", "--json", "--config", cfg],
            ["run", "--resume", ROOT, "--json", "-o", str(tmp_path / "last.txt"), "--config", cfg],
        ]
        outputs = []
        for argv in steps:
            result = subprocess.run([str(PYTHON), "-m", "sqwidix.cli", *argv], cwd=tmp_path, env=env,
                                    capture_output=True, text=True, timeout=120)
            assert result.returncode == 0, (argv, result.stderr)
            outputs.append(result.stdout)
        assert json.loads(outputs[0])["items"][0]["task_id"] == ROOT
        assert {c["task_id"] for c in json.loads(outputs[1])["data"]["tree"]["children"]} == {CHILD1, CHILD2}
        assert json.loads(outputs[2])["task_id"] == CHILD1
        assert [json.loads(line)["type"] for line in outputs[3].splitlines()][-1] == "turn.completed"
        assert (tmp_path / "last.txt").read_text() == "готово: файлы записаны"
        assert fake.steers[-1]["text"] == "сначала тесты"
        assert "synthetic-owner-password" not in "".join(outputs)
    finally:
        tls.close()
