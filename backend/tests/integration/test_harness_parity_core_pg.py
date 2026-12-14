"""D4: `harness parity list|run` (typed owner actions) through the REAL `harness.cli.main` + production owner client against the REAL
backend (uvicorn over loopback TLS) on PostgreSQL. Effects are asserted in PostgreSQL rows and through a SECOND client (the panel's
REST read via httpx), never only through the CLI's own answer. Stand: `https`/`app_client`/`owner_sessions`/`node_id` of
test_harness_cli_pg / test_harness_runtime_pg. Real: sessions/CSRF, Wire commands + replay, approvals, budget/usage/gateway, settings,
tool registry, credentials, rollback. Substituted (named): the model upstream of the gateway (synthetic httpx transport).
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import uuid
from decimal import Decimal

import httpx
import pytest
from sqwidix import cli
from sqwidix.client_session import (
    EXIT_AUTH,
    EXIT_CONFLICT,
    EXIT_OK,
    EXIT_UNAVAILABLE,
    EXIT_UNKNOWN,
    EXIT_USAGE,
    open_owner_client,
)
from sqwidix.config import load
from sqlalchemy import func, select

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.agent_models import AgentLimitSettingsRow, AgentModelSettingsRow
from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.core.models.budget import BudgetPolicyRow
from swarmdeck.core.models.core import CommandReceipt, Task, TaskHold
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.core.models.harness_operations import HarnessOperation
from swarmdeck.core.models.journal import RollbackPoint
from swarmdeck.core.models.tools import ToolDefRow
from swarmdeck.services import approvals as approvals_svc
from swarmdeck.services import tasks as tasks_svc
from swarmdeck.services.agent_model_settings import ROLES
from swarmdeck.testing.gateway import Upstream, completion, paid_spec, snapshot
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.errors import SwarmError
from tests.integration.test_gateway_paid import (  # noqa: F401 — fixtures/helpers of the gateway stand
    call,
    make_gateway,
    only,
    run,
)
from tests.integration.test_harness_cli_pg import (  # noqa: F401 — the real TLS listener fixture
    Stdin,
)
from tests.integration.test_harness_cli_pg import https as https
from tests.integration.test_harness_runtime_pg import (  # noqa: F401 — fixtures of the same stand
    OWNER,
    PASSWORD,
    _recorded,
    chat_id,
    task_row,
)
from tests.integration.test_harness_runtime_pg import (
    app_client as app_client,
)
from tests.integration.test_harness_runtime_pg import (
    node_id as node_id,
)
from tests.integration.test_harness_runtime_pg import (
    owner_sessions as owner_sessions,
)
from tests.integration.test_harness_runtime_pg import (
    store as store,
)
from tests.integration.test_harness_workspace_activation_pg import OLD, envelope, login

pytestmark = pytest.mark.pg
FOREIGN_OWNER = uuid.UUID(int=8402)


@pytest.fixture
def cfg(tmp_path, https):
    work = tmp_path / "work"
    work.mkdir()
    path = tmp_path / "parity.toml"
    path.write_text(f'[workspace]\nroot = "{work}"\n[session]\ndir = "{tmp_path / "sessions"}"\n[owner]\napi_base = "{https}"\n')
    return path


@pytest.fixture
async def headers(app_client):
    """The panel's own session (a SECOND client, independent of the CLI's cookie jar)."""
    return await login(app_client)


def p(**params):
    return [x for k, v in params.items() for x in ("-p", f"{k}={v}")]


async def parity(cfg, action, *argv, client=None):
    """`harness parity run ACTION ... --json` in a thread (the server lives on this loop). -> (exit, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    kw = {} if client is None else {"owner_factory": lambda _cfg: client}
    code = await asyncio.to_thread(cli.main, ["parity", "run", action, *argv, "--json", "--config", str(cfg)],
                                   stdin=Stdin(""), stdout=out, stderr=err, **kw)
    return code, out.getvalue(), err.getvalue()


def frame(out):
    return json.loads(out.strip().splitlines()[-1])


async def count(sm, model, *where):
    async with transaction(sm) as s:
        return (await s.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def row(sm, model, key):
    async with transaction(sm) as s:
        return await s.get(model, key, populate_existing=True)


async def panel(app_client, headers, path):
    response = await app_client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def command(app_client, headers, method, path, payload, revision=None):
    response = await app_client.request(method, path, json=envelope(payload, revision), headers=headers)
    assert response.status_code in (200, 201), response.text
    return response.json()["result"]


async def new_task(app_client, headers, goal="parity task"):
    body = envelope(OLD | dict(goal=goal, role="coder"))
    response = await app_client.post("/api/tasks", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return uuid.UUID(response.json()["entity_ref"]["id"])


# ---- 1. tasks: read, pause (revision + replay + stale), resume ---------------------------------------------------------------

async def test_task_pause_replay_stale_and_resume_have_real_effects(cfg, app_client, headers, sessionmaker):
    task = await new_task(app_client, headers)
    code, out, err = await parity(cfg, "task.get", *p(task_id=task))
    assert code == EXIT_OK, err
    rev = frame(out)["data"]["data"]["revision"]
    assert rev == str((await task_row(sessionmaker, task)).revision) == "1"

    cid = str(uuid.uuid4())
    argv = [*p(task_id=task, reason="review"), "--command-id", cid]
    code, out, err = await parity(cfg, "task.pause", *argv, "--revision", rev)
    assert code == EXIT_OK, err
    result = frame(out)["data"]["result"]
    hold_id = result["hold"]["hold_id"]
    assert frame(out)["command_id"] == cid and f"command_id={cid}" in err
    row_ = await task_row(sessionmaker, task)
    assert (row_.state, row_.revision) == ("paused", 2) and await count(sessionmaker, TaskHold, TaskHold.task_id == task) == 1
    seen = (await panel(app_client, headers, f"/api/tasks/{task}"))["data"]  # the panel's own read
    assert seen["revision"] == "2" and seen["state"] == "paused"

    code, out, err = await parity(cfg, "task.pause", *argv, "--revision", rev)  # same command id: stored receipt, no second hold
    assert code == EXIT_OK, err
    assert frame(out)["data"]["replayed"] is True and await count(sessionmaker, TaskHold, TaskHold.task_id == task) == 1
    assert (await task_row(sessionmaker, task)).revision == 2

    code, out, err = await parity(cfg, "task.pause", *p(task_id=task, reason="again"), "--revision", "1")  # stale view
    assert code == EXIT_CONFLICT and "stale_revision" in err
    assert (await task_row(sessionmaker, task)).revision == 2 and await count(sessionmaker, TaskHold, TaskHold.task_id == task) == 1

    code, out, err = await parity(cfg, "task.resume", *p(task_id=task, hold_id=hold_id), "--revision", "2")
    assert code == EXIT_OK, err
    row_ = await task_row(sessionmaker, task)
    assert row_.state == "queued" and row_.revision == 3 and await count(sessionmaker, TaskHold, TaskHold.task_id == task) == 0
    assert (await panel(app_client, headers, f"/api/tasks/{task}"))["data"]["state"] == "queued"


# ---- 2. unknown / foreign objects ---------------------------------------------------------------------------------------------

async def test_unknown_and_foreign_objects_are_usage_errors_and_change_nothing(cfg, sessionmaker, owner_sessionmaker):
    ghost = uuid.uuid4()
    tasks_before, holds_before = await count(sessionmaker, Task), await count(sessionmaker, TaskHold)
    for action, extra in (("task.get", []), ("task.pause", [*p(reason="x"), "--revision", "1"])):
        code, _, err = await parity(cfg, action, *p(task_id=ghost), *extra)
        assert code == EXIT_USAGE and "not_found" in err, action
    assert (await count(sessionmaker, Task), await count(sessionmaker, TaskHold)) == (tasks_before, holds_before)

    target = uuid.uuid4()
    async with transaction(sessionmaker) as s:  # an approval of ANOTHER owner
        foreign = await approvals_svc.create_approval(s, owner_id=FOREIGN_OWNER, target=approvals_svc.ActionTarget(
            ApprovalKind.claim, target, 1, approvals_svc.hash_action(ApprovalKind.claim, target, 1, {"x": 1})))
    for argv in (["approvals.get", *p(approval_id=foreign.approval_id)],
                 ["approvals.get", *p(approval_id=ghost)],
                 ["approvals.decide", *p(approval_id=foreign.approval_id, decision="approve"), "--revision", "1", "--yes"],
                 ["approvals.decide", *p(approval_id=ghost, decision="approve"), "--revision", "1", "--yes"]):
        code, _, err = await parity(cfg, *argv)
        assert code == EXIT_USAGE and "not_found" in err, argv
    after = await row(sessionmaker, OwnerApproval, foreign.approval_id)
    assert (after.status, after.revision) == ("pending", 1)


# ---- 3. auth: wrong password, expired session, CSRF negative control -----------------------------------------------------------

async def test_wrong_password_is_an_auth_failure_and_sends_no_command(cfg, app_client, headers, sessionmaker, monkeypatch):
    task = await new_task(app_client, headers)
    monkeypatch.setenv("SQWIDIX_OWNER_PASSWORD", PASSWORD + "-wrong")
    code, out, err = await parity(cfg, "task.pause", *p(task_id=task, reason="x"), "--revision", "1")
    assert code == EXIT_AUTH and PASSWORD not in out + err
    assert (await task_row(sessionmaker, task)).state == "queued" and await count(sessionmaker, TaskHold) == 0


async def test_session_revoked_between_a_read_and_a_mutation_is_exit_5_and_relogin_works(
        cfg, app_client, headers, sessionmaker, owner_sessions, https):
    task = await new_task(app_client, headers)
    client = await asyncio.to_thread(open_owner_client, load(cfg))  # ONE long-lived logged-in client, as a daemon/desktop would hold
    code, out, err = await parity(cfg, "task.get", *p(task_id=task), client=client)
    assert code == EXIT_OK, err
    assert await owner_sessions.logout_everywhere() >= 2  # server-side: the CLI's and the panel's sessions
    code, out, err = await parity(cfg, "task.pause", *p(task_id=task, reason="late"), "--revision", "1", client=client)
    assert code == EXIT_AUTH, err
    assert (await task_row(sessionmaker, task)).state == "queued" and await count(sessionmaker, TaskHold) == 0
    stale_panel = await app_client.get(f"/api/tasks/{task}", headers=headers)
    assert stale_panel.status_code == 401
    code, out, err = await parity(cfg, "task.pause", *p(task_id=task, reason="fresh"), "--revision", "1")  # new CLI process = new login
    assert code == EXIT_OK, err
    assert (await task_row(sessionmaker, task)).state == "paused"


async def test_mutation_without_csrf_token_is_forbidden_and_has_no_effect(app_client, headers, sessionmaker):
    task = await new_task(app_client, headers)
    no_csrf = {"Cookie": headers["Cookie"]}
    body = envelope({"reason": "no csrf"}, "1")
    response = await app_client.post(f"/api/tasks/{task}/pause", json=body, headers=no_csrf)
    assert response.status_code == 403 and response.json()["error"]["code"] == "forbidden"
    wrong = await app_client.post(f"/api/tasks/{task}/pause", json=body, headers={**no_csrf, "X-CSRF-Token": "0" * 64})
    assert wrong.status_code == 403
    assert (await task_row(sessionmaker, task)).state == "queued" and await count(sessionmaker, TaskHold) == 0
    assert await count(sessionmaker, CommandReceipt, CommandReceipt.command_id == uuid.UUID(body["command_id"])) == 0


# ---- 4. approvals -------------------------------------------------------------------------------------------------------------

async def make_approval(sessionmaker, owner=OWNER):
    target = uuid.uuid4()
    async with transaction(sessionmaker) as s:
        made = await approvals_svc.create_approval(s, owner_id=owner, target=approvals_svc.ActionTarget(
            ApprovalKind.claim, target, 1, approvals_svc.hash_action(ApprovalKind.claim, target, 1, {"offer": "x"})))
    return made.approval_id


async def test_approval_list_decide_needs_yes_and_revision_and_changes_the_row(cfg, app_client, headers, sessionmaker):
    aid = await make_approval(sessionmaker)
    other = await make_approval(sessionmaker)
    code, out, err = await parity(cfg, "approvals.list", "-p", "status=pending")
    assert code == EXIT_OK, err
    listed = {i["approval_id"]: i for i in frame(out)["data"]["items"]}
    assert {str(aid), str(other)} <= set(listed) and listed[str(aid)]["revision"] == "1"

    base = p(approval_id=aid, decision="approve")
    code, _, err = await parity(cfg, "approvals.decide", *base, "--revision", "1")  # no --yes: refused before any request
    assert code == EXIT_USAGE and "confirmation_required" in err
    assert (await row(sessionmaker, OwnerApproval, aid)).status == "pending"
    code, _, err = await parity(cfg, "approvals.decide", *base, "--yes")  # no revision
    assert code == EXIT_USAGE and "revision" in err and (await row(sessionmaker, OwnerApproval, aid)).revision == 1
    code, _, err = await parity(cfg, "approvals.decide", *base, "--revision", "7", "--yes")  # stale
    assert code == EXIT_CONFLICT and "stale_revision" in err
    assert (await row(sessionmaker, OwnerApproval, aid)).status == "pending"

    code, out, err = await parity(cfg, "approvals.decide", *base, "--revision", "1", "--yes")
    assert code == EXIT_OK, err
    db = await row(sessionmaker, OwnerApproval, aid)
    assert (db.status, db.revision) == ("approved", 2) and db.decided_at is not None
    seen = (await panel(app_client, headers, f"/api/approvals/{aid}"))["data"]
    assert (seen["status"], seen["revision"]) == ("approved", "2")
    assert (await row(sessionmaker, OwnerApproval, other)).status == "pending"  # the neighbour is untouched


# ---- 5. finance: known / unknown / exposure + budget policy ---------------------------------------------------------------------

async def test_budget_view_keeps_unknown_exposure_and_known_apart_and_budget_set_is_cas(
        cfg, app_client, headers, sessionmaker, owner_sessionmaker, make_gateway, run):  # noqa: F811
    def no_usage(request):
        return httpx.Response(200, json=completion(None, None))  # success without usage: the price is UNKNOWN

    await call(make_gateway(Upstream(lambda r: httpx.Response(200, json=completion(100, 20))), paid_spec()), run)  # known 0.0004
    try:
        await call(make_gateway(Upstream(no_usage), paid_spec()), run)
    except SwarmError:
        pass
    state = await snapshot(owner_sessionmaker)
    assert sorted(r.state for r in state["reservations"]) == ["settled", "uncertain"]
    uncertain_bound = next(r.upper_bound_usd for r in state["reservations"] if r.state == "uncertain")

    code, out, err = await parity(cfg, "budget.view", "-p", "range=all")
    assert code == EXIT_OK, err
    view = frame(out)
    assert view["type"] == "parity.finance"
    assert view["unknown"]["is_unknown"] is True and view["unknown"]["count"] == 1
    assert view["unknown"]["total_usd"] is None  # never a 0
    assert Decimal(view["known_usd"]) == Decimal("0.0004")  # separate from unknown
    assert Decimal(view["exposure_usd"]) == uncertain_bound > 0 and view["uncertain_count"] == 1  # separate again
    assert [u["operation_id"] for u in view["unknown"]["uncertain"]] == [str(only(state["operations"][1:]).operation_id)]
    paid = next(s for s in view["scopes"] if s["scope"] == "paid_global")
    async with transaction(sessionmaker) as s:
        policy = await s.get(BudgetPolicyRow, "paid_global", populate_existing=True)
    assert Decimal(paid["limit_usd"]) == policy.limit_amount == Decimal(50) and paid["revision"] == str(policy.revision)
    assert Decimal(paid["known_usd"]) == Decimal("0.0004") and Decimal(paid["unsettled_usd"]) == uncertain_bound
    raw = await panel(app_client, headers, "/api/usage?range=all")  # the panel's own number agrees
    assert raw["totals"]["cost_usd"] is None and raw["totals"]["unknown_cost_count"] == 1

    rev = paid["revision"]
    argv = [*p(scope="paid_global", limit_usd="20", enabled="true")]
    code, _, err = await parity(cfg, "budget.set", *argv, "--revision", rev)
    assert code == EXIT_USAGE and "confirmation_required" in err
    code, _, err = await parity(cfg, "budget.set", *argv, "--revision", str(int(rev) + 5), "--yes")
    assert code == EXIT_CONFLICT and "stale_revision" in err
    async with transaction(sessionmaker) as s:
        assert (await s.get(BudgetPolicyRow, "paid_global", populate_existing=True)).limit_amount == Decimal(50)
    code, out, err = await parity(cfg, "budget.set", *argv, "--revision", rev, "--yes")
    assert code == EXIT_OK, err
    async with transaction(sessionmaker) as s:
        policy = await s.get(BudgetPolicyRow, "paid_global", populate_existing=True)
    assert (policy.limit_amount, policy.enabled, policy.revision) == (Decimal(20), True, int(rev) + 1)
    seen = next(s_ for s_ in (await panel(app_client, headers, "/api/budget"))["scopes"] if s_["policy"]["scope"] == "paid_global")
    assert seen["policy"]["limit"] == "20" and seen["policy"]["revision"] == str(int(rev) + 1)


# ---- 6. settings: agent limits and models -----------------------------------------------------------------------------------------

async def test_agent_limits_set_is_cas_and_out_of_range_changes_nothing(cfg, app_client, headers, sessionmaker):
    code, out, err = await parity(cfg, "limits.get")
    assert code == EXIT_OK, err
    start = frame(out)["data"]
    assert start["max_steps"] is None and start["revision"] == "1"
    # Seed the older panel setting independently of the A20 parity surface.
    seeded = await command(app_client, headers, "PATCH", "/api/settings/agent-limits",
                           {"max_steps": None, "max_tokens": 4096}, revision="1")
    assert (seeded["max_steps"], seeded["max_tokens"], seeded["revision"]) == (None, 4096, "2")
    for bad in ({"max_steps": "9"}, {"max_steps": "5001"}, {"max_steps": "ten"}, {"max_tokens": "4096"}):
        code, _, _ = await parity(cfg, "limits.set", *p(**{"max_steps": "50", **bad}), "--revision", "2")
        assert code == EXIT_USAGE, bad
    async with transaction(sessionmaker) as s:
        db = await s.get(AgentLimitSettingsRow, 1, populate_existing=True)
        assert (db.max_steps, db.max_tokens, db.revision) == (None, 4096, 2)
    code, _, err = await parity(cfg, "limits.set", *p(max_steps="50"), "--revision", "99")
    assert code == EXIT_CONFLICT and "stale_revision" in err
    async with transaction(sessionmaker) as s:
        db = await s.get(AgentLimitSettingsRow, 1, populate_existing=True)
        assert (db.max_steps, db.max_tokens, db.revision) == (None, 4096, 2)
    code, out, err = await parity(cfg, "limits.set", *p(max_steps="50"), "--revision", "2")
    assert code == EXIT_OK, err
    async with transaction(sessionmaker) as s:
        db = await s.get(AgentLimitSettingsRow, 1, populate_existing=True)
        assert (db.max_steps, db.max_tokens, db.revision) == (50, 4096, 3)
    seen = await panel(app_client, headers, "/api/settings/agent-limits")
    assert (seen["max_steps"], seen["max_tokens"], seen["revision"], seen["effective_max_steps"]) == (50, 4096, "3", 50)
    code, out, err = await parity(cfg, "limits.set", *p(max_steps="null"), "--revision", "3")
    assert code == EXIT_OK, err
    async with transaction(sessionmaker) as s:
        db = await s.get(AgentLimitSettingsRow, 1, populate_existing=True)
        assert (db.max_steps, db.max_tokens, db.revision) == (None, 4096, 4)
    seen = await panel(app_client, headers, "/api/settings/agent-limits")
    assert seen["effective_max_steps"] == start["effective_max_steps"]


async def test_models_get_set_roundtrip_with_revision(cfg, app_client, headers, sessionmaker):
    code, out, err = await parity(cfg, "models.get")
    assert code == EXIT_OK, err
    got = frame(out)["data"]
    assert got["revision"] == "1" and len(got["models"]) == len(ROLES) * 2
    keep = ("role", "important", "alias", "model_id", "bridge", "reasoning_effort")
    matrix = [{k: m[k] for k in keep} for m in got["models"]]
    for m in matrix:
        if m["role"] == "coder":
            m["reasoning_effort"] = "max"
            if not m["important"]:
                m["model_id"], m["bridge"] = "parity-model", "http://127.0.0.1:12000"
    arg = "models=" + json.dumps(matrix, separators=(",", ":"))
    code, _, err = await parity(cfg, "models.set", "-p", arg, "--revision", "9")
    assert code == EXIT_CONFLICT and "stale_revision" in err
    async with transaction(sessionmaker) as s:
        assert (await s.get(AgentModelSettingsRow, 1, populate_existing=True)).revision == 1
    code, _, err = await parity(cfg, "models.set", "-p", "models=[]", "--revision", "1")  # not the full matrix: the server refuses
    assert code == EXIT_USAGE
    code, out, err = await parity(cfg, "models.set", "-p", arg, "--revision", "1")
    assert code == EXIT_OK, err
    async with transaction(sessionmaker) as s:
        db = await s.get(AgentModelSettingsRow, 1, populate_existing=True)
    assert db.revision == 2 and db.overrides["coder"]["normal"] == {"model_id": "parity-model", "bridge": "http://127.0.0.1:12000"}
    assert db.overrides["coder"]["reasoning"] == "max"
    panel_rows = (await panel(app_client, headers, "/api/settings/models"))["models"]
    coder = next(m for m in panel_rows if m["role"] == "coder" and not m["important"])
    assert (coder["model_id"], coder["reasoning_effort"]) == ("parity-model", "max")
    code, out, err = await parity(cfg, "models.get")
    assert frame(out)["data"]["revision"] == "2"


# ---- 7. tools and keys --------------------------------------------------------------------------------------------------------

SECRET = "synthetic-parity-" + os.urandom(24).hex()
POLICY = uuid.UUID(int=0xB0D1)


@pytest.fixture
async def keyed(app_client, https):
    """The production app also gets credential key material; a recognisable fake secret goes in via the REAL REST ingest."""
    app = app_client._transport.app
    master, hmac_key = os.urandom(32), os.urandom(32)
    app.state.credential_keys, app.state.credential_hmac_key = CryptoKeyRing({1: master}, 1), hmac_key
    headers = await login(app_client)
    body = {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None, "provider": "provider",
            "kind": "api_key", "zone": "owner", "endpoint_policy_id": str(POLICY), "secret": SECRET, "label": "parity-key"}
    response = await app_client.post("/api/credentials", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return headers, response.json()["data"]


async def test_tool_price_null_stays_unknown_and_never_becomes_zero(cfg, app_client, headers, sessionmaker):
    made = await command(app_client, headers, "POST", "/api/tools",
                         {"name": "parity-search", "adapter": "parallel_search", "base_url": "https://api.parallel.ai"})
    tool_id = uuid.UUID(made["tool_id"])
    code, out, err = await parity(cfg, "tool.update", *p(tool_id=tool_id, price_per_call_usd="0.25"), "--revision", made["revision"])
    assert code == EXIT_OK, err
    assert (await row(sessionmaker, ToolDefRow, tool_id)).price_per_call_usd == Decimal("0.25")
    code, out, err = await parity(cfg, "tool.update", *p(tool_id=tool_id, price_per_call_usd="null"), "--revision", "2")
    assert code == EXIT_OK, err
    db = await row(sessionmaker, ToolDefRow, tool_id)
    assert db.price_per_call_usd is None and db.revision == 3  # NULL = unknown, not 0
    listed = next(t for t in (await panel(app_client, headers, "/api/tools"))["items"] if t["tool_id"] == str(tool_id))
    assert listed["price_per_call_usd"] is None
    code, out, err = await parity(cfg, "tools.list")
    assert next(t for t in frame(out)["data"]["items"] if t["tool_id"] == str(tool_id))["price_per_call_usd"] is None
    code, _, err = await parity(cfg, "tool.update", *p(tool_id=tool_id, price_per_call_usd="0.5"), "--revision", "2")  # stale
    assert code == EXIT_CONFLICT and (await row(sessionmaker, ToolDefRow, tool_id)).price_per_call_usd is None
    code, _, err = await parity(cfg, "tool.update", *p(tool_id=tool_id, price_per_call_usd="-1"), "--revision", "3")
    assert code == EXIT_USAGE and (await row(sessionmaker, ToolDefRow, tool_id)).revision == 3


async def test_credentials_never_show_the_secret_and_enable_toggle_follows_revision_and_secret_state(cfg, keyed, sessionmaker):
    _, cred = keyed
    cid = uuid.UUID(cred["credential_id"])
    seen = ""
    code, out, err = await parity(cfg, "credentials.list")
    seen += out + err
    assert code == EXIT_OK and cred["credential_id"] in out and cred["mask"] in out and SECRET not in seen
    code, out, err = await parity(cfg, "sources.list")
    seen += out + err
    assert code == EXIT_OK

    argv = [*p(credential_id=cid, manual_enabled="true")]
    code, o, e = await parity(cfg, "credential.enable", *argv, "--revision", cred["revision"])  # no --yes
    seen += o + e
    assert code == EXIT_USAGE and (await row(sessionmaker, CredentialRow, cid)).manual_enabled is False
    code, o, e = await parity(cfg, "credential.enable", *argv, "--revision", "99", "--yes")
    seen += o + e
    assert code == EXIT_CONFLICT and (await row(sessionmaker, CredentialRow, cid)).manual_enabled is False
    code, o, e = await parity(cfg, "credential.enable", *argv, "--revision", cred["revision"], "--yes")
    seen += o + e
    assert code == EXIT_OK, e
    db = await row(sessionmaker, CredentialRow, cid)
    assert db.manual_enabled is True and int(db.revision) == int(cred["revision"]) + 1
    on_revision = str(db.revision)

    code, o, e = await parity(cfg, "credential.clear_secret", *p(credential_id=cid), "--revision", on_revision, "--yes")
    seen += o + e
    assert code == EXIT_OK, e
    db = await row(sessionmaker, CredentialRow, cid)
    assert db.secret_ciphertext is None and db.manual_enabled is False  # the key died with its secret
    cleared = str(db.revision)
    code, o, e = await parity(cfg, "credential.enable", *argv, "--revision", cleared, "--yes")  # documented: no secret -> state_conflict
    seen += o + e
    assert code == EXIT_CONFLICT and "state_conflict" in e
    assert (await row(sessionmaker, CredentialRow, cid)).manual_enabled is False
    assert SECRET not in seen and SECRET[-12:] not in seen  # nothing the CLI ever printed contains the secret


# ---- 8. rollback, server operations ---------------------------------------------------------------------------------------------

async def test_rollback_capture_list_preview_and_node_operations_view(cfg, app_client, headers, sessionmaker, node_id):
    code, _, err = await parity(cfg, "rollback.capture", *p(reason="parity point"), "-p", 'domains=["prompts"]')
    assert code == EXIT_OK, err
    async with transaction(sessionmaker) as s:
        (point,) = (await s.scalars(select(RollbackPoint))).all()
    assert (point.reason, point.scope, point.trigger, point.state, point.domains) == ("parity point", "system", "manual", "ready", ["prompts"])
    code, _, err = await parity(cfg, "rollback.capture", *p(reason="bad"), "-p", 'domains=["nonsense"]')
    assert code == EXIT_USAGE and await count(sessionmaker, RollbackPoint) == 1

    code, out, err = await parity(cfg, "rollback.points")
    assert code == EXIT_OK, err
    (item,) = frame(out)["data"]["items"]
    assert item["rollback_point_id"] == str(point.rollback_point_id) and item["state"] == "ready"
    assert [i["rollback_point_id"] for i in (await panel(app_client, headers, "/api/rollback/points"))["items"]] == [item["rollback_point_id"]]

    code, out, err = await parity(cfg, "rollback.preview", *p(point_id=point.rollback_point_id, expected_revision=item["expected_revision"]))
    assert code == EXIT_OK, err
    assert "data" in frame(out)["data"]
    code, _, err = await parity(cfg, "rollback.preview", *p(point_id=point.rollback_point_id, expected_revision="999"))
    assert code == EXIT_CONFLICT and "stale_revision" in err
    assert await count(sessionmaker, RollbackPoint, RollbackPoint.consumed_by_revert_id.is_not(None)) == 0  # preview consumes nothing

    code, out, err = await parity(cfg, "node.operations", *p(server_id=node_id))
    assert code == EXIT_OK, err
    view = frame(out)["data"]["data"]
    assert view["server_id"] == str(node_id) and view["worker"]["supported"] is False and view["checks"]["supported"] is False
    code, out, err = await parity(cfg, "node.worker", *p(server_id=node_id, action="restart"), "--yes")  # no executor in this app
    assert code == EXIT_UNAVAILABLE and "unsupported_feature" in err
    assert await count(sessionmaker, HarnessOperation) == 0  # no operation row, nothing queued
    assert await count(sessionmaker, CommandReceipt, CommandReceipt.command_kind == "harness.worker", CommandReceipt.state == "completed") == 0
    code, _, err = await parity(cfg, "node.operations", *p(server_id=uuid.uuid4()))
    assert code == EXIT_USAGE


# =====================================================================================================================================
# 9. Real-PostgreSQL effect tests of the remaining mutation rows. Same stand, same rules: the REAL DB row/state changes, a SECOND client
# (the panel's own httpx session) sees the same, and the negative cases (stale revision, missing --yes, command_id replay) change nothing.
# Named substitutions (nothing else is faked): the conductor model (a synthetic ChatFn), the model/tool provider HTTP (httpx.MockTransport)
# and the model bridge (a loopback http.server on 127.0.0.1:120xx). No real network, no real keys.
# =====================================================================================================================================
import http.server  # noqa: E402
import threading  # noqa: E402
from datetime import UTC, datetime, timedelta  # noqa: E402

from sqlalchemy import text  # noqa: E402

from swarmdeck.core.models.budget import BudgetLock  # noqa: E402
from swarmdeck.core.models.core import ExternalOperation, TaskWait  # noqa: E402
from swarmdeck.core.models.credentials import CredentialCheckRow, SourceRow  # noqa: E402
from swarmdeck.core.models.harness_operations import HarnessRevisionRetirement  # noqa: E402
from swarmdeck.core.models.royal import (  # noqa: E402
    ChatMessage,
    ChatSession,
    SwarmPlan,
    TaskOverride,
)
from swarmdeck.core.models.source_models import SourceModelRow  # noqa: E402
from swarmdeck.core.models.usage import UsageEventRow  # noqa: E402
from swarmdeck.gateway.db_sources import DbSources  # noqa: E402
from swarmdeck.gateway.relay import Gateway  # noqa: E402
from swarmdeck.services import leases, prompts  # noqa: E402
from swarmdeck.services import usage as usage_svc  # noqa: E402
from swarmdeck.services.harness_operations import OperationsExecutor  # noqa: E402
from swarmdeck.testing.factories import make_attempt, make_operation, make_task  # noqa: E402
from tests.integration.test_harness_operations_pg import PROJECT, drain  # noqa: E402
from tests.integration.test_harness_workspace_activation_pg import to_active  # noqa: E402
from tests.integration.test_orchestrator import boot  # noqa: E402
from tests.integration.test_tasks_lifecycle import _prepare_dispatch, _start  # noqa: E402
from tests.integration.test_usage_ledger import _dispatch, _draft  # noqa: E402


async def ok(cfg, action, *argv):
    """The CLI call must succeed; returns the parsed `--json` frame."""
    code, out, err = await parity(cfg, action, *argv)
    assert code == EXIT_OK, (action, code, err)
    return frame(out)


async def refuse(cfg, action, *argv, code, text=None):
    """The CLI call must be refused with exactly this exit code (and mention `text` on stderr)."""
    got, _, err = await parity(cfg, action, *argv)
    assert got == code, (action, got, err)
    if text is not None:
        assert text in err, (action, err)
    return err


async def task_panel(app_client, headers, task):
    return (await panel(app_client, headers, f"/api/tasks/{task}"))["data"]


# ---- 9.1 tasks: cancel (+subtree), retry, run_now ---------------------------------------------------------------------------------

async def test_task_cancel_needs_yes_and_revision_replays_and_cancels_only_the_subtree_asked_for(
        cfg, app_client, headers, sessionmaker, owner_engine):
    solo = await new_task(app_client, headers, "cancel me")
    argv = p(task_id=solo)
    await refuse(cfg, "task.cancel", *argv, "--revision", "1", code=EXIT_USAGE, text="confirmation_required")  # no --yes
    await refuse(cfg, "task.cancel", *argv, "--yes", code=EXIT_USAGE, text="revision")  # no revision
    await refuse(cfg, "task.cancel", *argv, "--revision", "9", "--yes", code=EXIT_CONFLICT, text="stale_revision")
    assert (await task_row(sessionmaker, solo)).state == "queued" and (await task_row(sessionmaker, solo)).revision == 1

    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "task.cancel", *argv, "--revision", "1", "--yes", "--command-id", cid))
    assert res["command_id"] == cid and res["data"]["result"]["state"] == "cancelled"
    db = await task_row(sessionmaker, solo)
    assert (db.state, db.revision, db.result_outcome) == ("cancelled", 2, "cancelled") and db.active_run_id is None
    seen = await task_panel(app_client, headers, solo)  # the panel's own read
    assert (seen["state"], seen["revision"]) == ("cancelled", "2")
    again = frame(await _out(cfg, "task.cancel", *argv, "--revision", "1", "--yes", "--command-id", cid))
    assert again["data"]["replayed"] is True and (await task_row(sessionmaker, solo)).revision == 2  # stored receipt, no second change
    await refuse(cfg, "task.cancel", *argv, "--revision", "2", "--yes", code=EXIT_CONFLICT, text="state_conflict")  # already terminal
    assert (await task_row(sessionmaker, solo)).revision == 2

    root = await new_task(app_client, headers, "tree root")
    async with owner_engine.begin() as conn:
        child = await make_task(conn, parent_id=root, root_id=root, role="finder", source="spawn", created_by=OWNER)
        sibling = await make_task(conn, created_by=OWNER)
    await ok(cfg, "task.cancel", *p(task_id=root), "--revision", "1", "--yes")  # without subtree: only the root
    assert [(await task_row(sessionmaker, t)).state for t in (root, child, sibling)] == ["cancelled", "queued", "queued"]
    other = await new_task(app_client, headers, "tree root 2")
    async with owner_engine.begin() as conn:
        kid = await make_task(conn, parent_id=other, root_id=other, role="finder", source="spawn", created_by=OWNER)
    await ok(cfg, "task.cancel", *p(task_id=other, subtree="true"), "--revision", "1", "--yes")
    assert [(await task_row(sessionmaker, t)).state for t in (other, kid, sibling)] == ["cancelled", "cancelled", "queued"]
    assert (await task_panel(app_client, headers, kid))["state"] == "cancelled"
    await refuse(cfg, "task.cancel", *p(task_id=uuid.uuid4()), "--revision", "1", "--yes", code=EXIT_USAGE, text="not_found")


async def _out(cfg, action, *argv):
    code, out, err = await parity(cfg, action, *argv)
    assert code == EXIT_OK, (action, code, err)
    return out


async def test_task_retry_creates_one_new_queued_task_only_from_a_terminal_one_and_replays(cfg, app_client, headers, sessionmaker):
    old = await new_task(app_client, headers, "to retry")
    await refuse(cfg, "task.retry", *p(task_id=old), "--revision", "1", code=EXIT_CONFLICT, text="state_conflict")  # still running/queued
    assert await count(sessionmaker, Task, Task.retry_of == old) == 0
    await ok(cfg, "task.cancel", *p(task_id=old), "--revision", "1", "--yes")
    await refuse(cfg, "task.retry", *p(task_id=old), "--revision", "1", code=EXIT_CONFLICT, text="stale_revision")  # pre-cancel view
    assert await count(sessionmaker, Task, Task.retry_of == old) == 0

    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "task.retry", *p(task_id=old), "--revision", "2", "--command-id", cid))
    new = uuid.UUID(res["data"]["result"]["task_id"])
    assert new != old and res["command_id"] == cid
    db = await task_row(sessionmaker, new)
    assert (db.state, db.retry_of, db.goal, db.role, db.revision) == ("queued", old, "to retry", "coder", 1)
    assert db.root_id == new and db.parent_id is None
    assert (await task_row(sessionmaker, old)).state == "cancelled"  # the original is untouched
    seen = await task_panel(app_client, headers, new)
    assert (seen["state"], seen["retry_of"]) == ("queued", str(old))
    again = frame(await _out(cfg, "task.retry", *p(task_id=old), "--revision", "2", "--command-id", cid))
    assert again["data"]["replayed"] is True and await count(sessionmaker, Task, Task.retry_of == old) == 1  # no second copy
    await refuse(cfg, "task.retry", *p(task_id=new), "--revision", "1", code=EXIT_CONFLICT, text="state_conflict")  # queued: not terminal


async def test_task_run_now_marks_a_queued_task_only_when_dispatch_is_ready_and_replays(cfg, app_client, headers, sessionmaker):
    queued = await new_task(app_client, headers, "urgent")
    code, _, err = await parity(cfg, "task.run_now", *p(task_id=queued), "--revision", "1")  # the system is not dispatch-ready yet
    assert code != EXIT_OK and "authority_unavailable" in err
    assert await _run_now_at(sessionmaker, queued) is None and (await task_row(sessionmaker, queued)).revision == 1

    await boot(sessionmaker)
    await refuse(cfg, "task.run_now", *p(task_id=queued), "--revision", "5", code=EXIT_CONFLICT, text="stale_revision")
    assert await _run_now_at(sessionmaker, queued) is None
    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "task.run_now", *p(task_id=queued), "--revision", "1", "--command-id", cid))
    assert res["command_id"] == cid and res["data"]["result"]["task_id"] == str(queued)
    assert await _run_now_at(sessionmaker, queued) is not None
    assert (await task_row(sessionmaker, queued)).revision == 2
    assert (await task_panel(app_client, headers, queued))["revision"] == "2"
    again = frame(await _out(cfg, "task.run_now", *p(task_id=queued), "--revision", "1", "--command-id", cid))
    assert again["data"]["replayed"] is True and (await task_row(sessionmaker, queued)).revision == 2

    paused = await new_task(app_client, headers, "paused one")
    await ok(cfg, "task.pause", *p(task_id=paused, reason="hold"), "--revision", "1")
    await refuse(cfg, "task.run_now", *p(task_id=paused), "--revision", "2", code=EXIT_CONFLICT, text="state_conflict")  # held: not plain-queued
    assert await _run_now_at(sessionmaker, paused) is None


async def _run_now_at(sessionmaker, task):
    async with transaction(sessionmaker) as s:
        return (await s.execute(text("SELECT run_now_at FROM tasks WHERE id = :t"), {"t": task})).scalar_one()


# ---- 9.2 task.answer: a REAL owner question (agent run asks through the lease API), answered through the CLI ------------------------

async def ask_a_question(sessionmaker, app_client, headers, *, choices=()):
    """A queued task -> really started under a leader lease -> the agent run asks the owner (waiting + task_waits row)."""
    task = await new_task(app_client, headers, "needs an owner answer")
    async with transaction(sessionmaker) as s:
        lease = (await s.execute(text("SELECT holder_id FROM leader_leases WHERE name = 'orchestrator'"))).scalar_one_or_none()
    holder = lease or uuid.uuid4()
    if lease is None:  # one leader lease + dispatch readiness per database, however many questions a test asks
        async with transaction(sessionmaker) as s:
            await _prepare_dispatch(s, holder)
    async with transaction(sessionmaker) as s:
        started = await _start(s, str(task), "1", holder)
        await leases.heartbeat(s, started.run_token)
        current = await tasks_svc.get_task_snapshot(s, str(task))
        waiting = await tasks_svc.ask_owner(
            s, str(task), run_id=started.run_id, run_token=started.run_token, expected_revision=current.revision,
            question="Какой вариант выбрать?", choices=list(choices), checkpoint_artifact_id=uuid.uuid4())
    assert waiting.state.value == "waiting"
    return task, waiting


async def wait_row(sessionmaker, task):
    async with transaction(sessionmaker) as s:
        return (await s.scalars(select(TaskWait).where(TaskWait.task_id == task).execution_options(populate_existing=True))).one()


async def test_task_answer_validates_replays_and_wakes_the_task(cfg, app_client, headers, sessionmaker):
    option = {"choice_id": str(uuid.uuid4()), "label": "Вариант A"}
    task, waiting = await ask_a_question(sessionmaker, app_client, headers, choices=[option])
    rev = waiting.revision
    code, out, err = await parity(cfg, "task.question", *p(task_id=task))  # the open question, read through the CLI
    assert code == EXIT_OK, err
    asked = frame(out)["data"]["data"]
    qid = asked["question_id"]
    assert asked["choices"] == [option] and (await wait_row(sessionmaker, task)).satisfied is False
    assert [i["question_id"] for i in (await panel(app_client, headers, "/api/tasks/asks"))["items"]] == [qid]  # the panel's inbox

    # NOTE: AnswerPayload on the wire has BOTH keys required (choice_id and text, each nullable), so a CLI answer today names both.
    base = p(task_id=task, question_id=qid)
    both = [*p(choice_id=option["choice_id"], text="выбираю A")]
    await refuse(cfg, "task.answer", *base, *both, code=EXIT_USAGE, text="revision")  # no revision at all
    await refuse(cfg, "task.answer", *base, *both, "--revision", "99", code=EXIT_CONFLICT, text="stale_revision")
    await refuse(cfg, "task.answer", *p(task_id=task, question_id=uuid.uuid4()), *both, "--revision", rev,
                 code=EXIT_CONFLICT, text="state_conflict")  # somebody else's / an old question
    await refuse(cfg, "task.answer", *base, *p(choice_id=uuid.uuid4(), text="x"), "--revision", rev, code=EXIT_USAGE, text="validation_error")
    await refuse(cfg, "task.answer", *base, *p(choice_id=option["choice_id"], text="sk-" + "a" * 40), "--revision", rev,
                 code=EXIT_USAGE)  # a secret-shaped answer is refused by the server's guard, not stored
    row_ = await wait_row(sessionmaker, task)
    assert (row_.satisfied, row_.answer) == (False, None)
    after = await task_row(sessionmaker, task)
    assert (after.state, str(after.revision)) == ("waiting", rev)  # nothing moved

    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "task.answer", *base, *both, "--revision", rev, "--command-id", cid))
    assert res["command_id"] == cid and res["data"]["result"]["state"] == "queued"
    row_ = await wait_row(sessionmaker, task)
    assert row_.satisfied is True and row_.answer == {"choice_id": option["choice_id"], "text": "выбираю A"} and row_.satisfied_at is not None
    db = await task_row(sessionmaker, task)
    assert db.state == "queued" and db.revision == int(rev) + 2  # the answer and the wake-up are two revisions
    seen = await task_panel(app_client, headers, task)
    assert (seen["state"], seen["revision"]) == ("queued", str(db.revision))
    assert (await panel(app_client, headers, "/api/tasks/asks"))["items"] == []  # the inbox is empty now
    assert (await panel(app_client, headers, f"/api/tasks/{task}/question"))["data"] is None
    again = frame(await _out(cfg, "task.answer", *base, *both, "--revision", rev, "--command-id", cid))
    assert again["data"]["replayed"] is True and (await task_row(sessionmaker, task)).revision == db.revision
    await refuse(cfg, "task.answer", *base, *both, "--revision", str(db.revision), code=EXIT_CONFLICT)  # answered once
    assert (await task_row(sessionmaker, task)).revision == db.revision


async def test_task_answer_wire_needs_both_keys_and_accepts_explicit_nulls(cfg, app_client, headers, sessionmaker):
    """Evidence for the next test: the SERVER takes a text-only answer when `choice_id` is an explicit null and refuses it when the key
    is absent -- so the CLI's request builder (not the server) is what rejects today's text-only / choice-only answers."""
    task, waiting = await ask_a_question(sessionmaker, app_client, headers)
    qid = str((await wait_row(sessionmaker, task)).question_id)
    url = f"/api/tasks/{task}/answer"
    missing = await app_client.post(url, headers=headers, json=envelope({"question_id": qid, "text": "ответ"}, waiting.revision))
    assert missing.status_code == 422 and (await wait_row(sessionmaker, task)).satisfied is False
    explicit = await app_client.post(url, headers=headers, json=envelope({"question_id": qid, "choice_id": None, "text": "ответ"}, waiting.revision))
    assert explicit.status_code == 200, explicit.text
    assert (await wait_row(sessionmaker, task)).answer == {"choice_id": None, "text": "ответ"}


async def test_task_answer_choice_only_and_text_only_NEEDS_PARITY_CLIENT_EXPLICIT_NULLS(cfg, app_client, headers, sessionmaker):
    """DEPENDS ON A parity_client FIX (reported to the lead): `AnswerPayload` requires the keys `choice_id` AND `text` (either may be
    null), but `build_request` drops an unset optional param, so today a text-only or choice-only answer is a server 422 and the owner
    cannot answer a free-text question from the CLI at all. After the fix (send explicit nulls) this test passes unchanged."""
    option = {"choice_id": str(uuid.uuid4()), "label": "Вариант B"}
    by_choice, wait_c = await ask_a_question(sessionmaker, app_client, headers, choices=[option])
    qc = (await wait_row(sessionmaker, by_choice)).question_id
    await ok(cfg, "task.answer", *p(task_id=by_choice, question_id=qc, choice_id=option["choice_id"]), "--revision", wait_c.revision)
    assert (await wait_row(sessionmaker, by_choice)).answer == {"choice_id": option["choice_id"], "text": None}
    assert (await task_row(sessionmaker, by_choice)).state == "queued"

    by_text, wait_t = await ask_a_question(sessionmaker, app_client, headers)
    qt = (await wait_row(sessionmaker, by_text)).question_id
    await ok(cfg, "task.answer", *p(task_id=by_text, question_id=qt, text="берём второй вариант"), "--revision", wait_t.revision)
    assert (await wait_row(sessionmaker, by_text)).answer == {"choice_id": None, "text": "берём второй вариант"}
    assert (await task_row(sessionmaker, by_text)).state == "queued"
    assert (await task_panel(app_client, headers, by_text))["state"] == "queued"


# ---- 9.3 task.steer: a plain command with a client idempotency key ---------------------------------------------------------------

async def overrides(sessionmaker, task):
    async with transaction(sessionmaker) as s:
        return list((await s.scalars(select(TaskOverride).where(TaskOverride.task_id == task).order_by(TaskOverride.created_at)
                                     .execution_options(populate_existing=True))).all())


async def test_task_steer_writes_one_override_idempotently_and_refuses_terminal_foreign_and_bad_input(cfg, app_client, headers, sessionmaker, owner_engine):
    task = await new_task(app_client, headers, "steer me")
    oid = uuid.uuid4()
    res = await ok(cfg, "task.steer", *p(task_id=task, text="смотри в логи", override_id=oid))
    assert res["data"] == {"override_id": str(oid), "kind": "steer", "pending": True}
    (row_,) = await overrides(sessionmaker, task)
    assert (row_.id, row_.kind, row_.text, row_.consumed_at) == (oid, "steer", "смотри в логи", None)
    listed = (await panel(app_client, headers, f"/api/v1/royal/tasks/{task}/steer"))["items"]  # the panel sees the same override
    assert [(i["override_id"], i["kind"], i["text"], i["pending"]) for i in listed] == [(str(oid), "steer", "смотри в логи", True)]

    await ok(cfg, "task.steer", *p(task_id=task, text="смотри в логи", override_id=oid))  # same key + same body: the same record
    assert len(await overrides(sessionmaker, task)) == 1
    await refuse(cfg, "task.steer", *p(task_id=task, text="другое", override_id=oid), code=EXIT_CONFLICT, text="idempotency_conflict")
    assert [r.text for r in await overrides(sessionmaker, task)] == ["смотри в логи"]  # the old text is not overwritten

    await ok(cfg, "task.steer", *p(task_id=task, text="новая цель: найти ошибку", kind="goal"))
    assert [(r.kind, r.text) for r in await overrides(sessionmaker, task)] == [("steer", "смотри в логи"), ("goal", "новая цель: найти ошибку")]
    assert len((await panel(app_client, headers, f"/api/v1/royal/tasks/{task}/steer"))["items"]) == 2

    await refuse(cfg, "task.steer", *p(task_id=task, text="x", kind="shout"), code=EXIT_USAGE)  # kind outside the catalog enum: nothing sent
    await refuse(cfg, "task.steer", *p(task_id=task, text="x" * 4001), code=EXIT_USAGE)  # over the catalog length
    await refuse(cfg, "task.steer", *p(task_id=uuid.uuid4(), text="чужая"), code=EXIT_USAGE, text="not_found")
    assert len(await overrides(sessionmaker, task)) == 2

    async with owner_engine.begin() as conn:
        foreign = await make_task(conn, created_by=FOREIGN_OWNER)
    await refuse(cfg, "task.steer", *p(task_id=foreign, text="чужая"), code=EXIT_USAGE, text="not_found")
    assert await overrides(sessionmaker, foreign) == []

    await ok(cfg, "task.cancel", *p(task_id=task), "--revision", "1", "--yes")
    await refuse(cfg, "task.steer", *p(task_id=task, text="поздно"), code=EXIT_CONFLICT, text="state_conflict")  # a terminal task takes none
    assert len(await overrides(sessionmaker, task)) == 2


# ---- 9.4 approvals.revoke ------------------------------------------------------------------------------------------------------------

async def test_approval_revoke_needs_yes_and_revision_kills_pending_and_approved_and_refuses_rejected(cfg, app_client, headers, sessionmaker):
    pending, approved, rejected = [await make_approval(sessionmaker) for _ in range(3)]
    await ok(cfg, "approvals.decide", *p(approval_id=approved, decision="approve"), "--revision", "1", "--yes")
    await ok(cfg, "approvals.decide", *p(approval_id=rejected, decision="reject"), "--revision", "1", "--yes")

    base = p(approval_id=pending)
    await refuse(cfg, "approvals.revoke", *base, "--revision", "1", code=EXIT_USAGE, text="confirmation_required")
    await refuse(cfg, "approvals.revoke", *base, "--yes", code=EXIT_USAGE, text="revision")
    await refuse(cfg, "approvals.revoke", *base, "--revision", "7", "--yes", code=EXIT_CONFLICT, text="stale_revision")
    db = await row(sessionmaker, OwnerApproval, pending)
    assert (db.status, db.revision) == ("pending", 1)

    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "approvals.revoke", *base, "--revision", "1", "--yes", "--command-id", cid))
    assert res["command_id"] == cid and res["data"]["result"]["status"] == "revoked"
    db = await row(sessionmaker, OwnerApproval, pending)
    assert (db.status, db.revision) == ("revoked", 2) and db.decided_at is not None
    seen = (await panel(app_client, headers, f"/api/approvals/{pending}"))["data"]
    assert (seen["status"], seen["revision"]) == ("revoked", "2")
    again = frame(await _out(cfg, "approvals.revoke", *base, "--revision", "1", "--yes", "--command-id", cid))
    assert again["data"]["replayed"] is True and (await row(sessionmaker, OwnerApproval, pending)).revision == 2
    await refuse(cfg, "approvals.decide", *p(approval_id=pending, decision="approve"), "--revision", "2", "--yes", code=EXIT_CONFLICT)
    assert (await row(sessionmaker, OwnerApproval, pending)).status == "revoked"  # a revoked consent cannot be approved back

    await ok(cfg, "approvals.revoke", *p(approval_id=approved), "--revision", "2", "--yes")  # an approved but unspent consent is revocable
    assert (await row(sessionmaker, OwnerApproval, approved)).status == "revoked"
    assert (await panel(app_client, headers, f"/api/approvals/{approved}"))["data"]["status"] == "revoked"
    await refuse(cfg, "approvals.revoke", *p(approval_id=rejected), "--revision", "2", "--yes", code=EXIT_CONFLICT, text="state_conflict")
    after = await row(sessionmaker, OwnerApproval, rejected)
    assert (after.status, after.revision) == ("rejected", 2)
    code, out, err = await parity(cfg, "approvals.list", "-p", "status=revoked")
    assert code == EXIT_OK and {i["approval_id"] for i in frame(out)["data"]["items"]} == {str(pending), str(approved)}
    await refuse(cfg, "approvals.revoke", *p(approval_id=uuid.uuid4()), "--revision", "1", "--yes", code=EXIT_USAGE, text="not_found")


# ---- 9.5 copies.delete ---------------------------------------------------------------------------------------------------------------

async def test_copies_delete_needs_yes_and_the_exact_name_refuses_protected_and_active_and_audits(cfg, app_client, headers, sessionmaker, tmp_path):
    root, proc = tmp_path / "copies", tmp_path / "fake-proc"
    for name, payload in (("run-9", b"x" * 5), ("run-busy", b"y"), ("seeds", b"z")):
        (root / name).mkdir(parents=True)
        (root / name / "f").write_bytes(payload)
    (proc / "4242").mkdir(parents=True)
    (proc / "4242" / "comm").write_text("busyproc\n")
    (proc / "4242" / "cwd").symlink_to(root / "run-busy")  # a live process whose cwd is inside the copy
    state = app_client._transport.app.state
    state.copies_root, state.copies_proc = root, proc

    seen = await ok(cfg, "copies.list")
    by_name = {i["name"]: i for i in seen["data"]["data"]["items"]}
    assert set(by_name) == {"run-9", "run-busy", "seeds"} and by_name["run-busy"]["active"] and by_name["seeds"]["protected"]
    assert by_name["run-9"]["size_bytes"] == 5 and not by_name["run-9"]["active"]

    named = p(name="run-9", confirm_name="run-9")
    await refuse(cfg, "copies.delete", *named, code=EXIT_USAGE, text="confirmation_required")  # no --yes
    await refuse(cfg, "copies.delete", *p(name="run-9", confirm_name="run-8"), "--yes", code=EXIT_USAGE, text="validation_error")  # wrong confirm
    await refuse(cfg, "copies.delete", *p(name="../etc", confirm_name="../etc"), "--yes", code=EXIT_USAGE)  # not a name at all: nothing sent
    await refuse(cfg, "copies.delete", *p(name="run-busy", confirm_name="run-busy"), "--yes", code=EXIT_CONFLICT, text="state_conflict")  # active
    code, _, err = await parity(cfg, "copies.delete", *p(name="seeds", confirm_name="seeds"), "--yes")  # protected service folder
    assert code != EXIT_OK and "forbidden" in err
    await refuse(cfg, "copies.delete", *p(name="ghost", confirm_name="ghost"), "--yes", code=EXIT_USAGE, text="not_found")
    assert sorted(x.name for x in root.iterdir()) == ["run-9", "run-busy", "seeds"] and (root / "run-9" / "f").read_bytes() == b"x" * 5
    async with transaction(sessionmaker) as s:
        assert (await s.execute(text("SELECT count(*) FROM audit_log WHERE action = 'roy.copy.delete'"))).scalar_one() == 0

    res = await ok(cfg, "copies.delete", *named, "--yes")
    assert res["data"]["data"] == {"name": "run-9", "freed_bytes": 5, "audit": True}
    assert not (root / "run-9").exists() and (root / "run-busy" / "f").exists() and (root / "seeds" / "f").exists()  # only the named one
    async with transaction(sessionmaker) as s:
        audit = (await s.execute(text("SELECT before_state, after_state FROM audit_log WHERE action = 'roy.copy.delete'"))).one()
    assert audit.before_state["name"] == "run-9" and audit.before_state["size_bytes"] == 5 and audit.after_state == {"deleted": True}
    listed = {i["name"] for i in (await panel(app_client, headers, "/api/roy/copies"))["data"]["items"]}
    assert listed == {"run-busy", "seeds"}  # the panel's own read agrees
    await refuse(cfg, "copies.delete", *named, "--yes", code=EXIT_USAGE, text="not_found")  # a second delete finds nothing


# ---- 9.6 budget.settle / budget.unblock (real uncertain reservation made by the real paid gateway) --------------------------------

def _no_usage(request):
    return httpx.Response(200, json=completion(None, None))  # a success WITHOUT usage: the price is unknown -> reservation `uncertain`


async def call_uncertain(gateway, run_):
    try:  # a success without usage may or may not surface as an error to the caller; the reservation is `uncertain` either way
        await call(gateway, run_)
    except SwarmError:
        pass


async def reservations(owner_sessionmaker):
    return (await snapshot(owner_sessionmaker))["reservations"]


async def lock_blocked(sessionmaker, scope="paid_global"):
    async with transaction(sessionmaker) as s:
        return (await s.get(BudgetLock, scope, populate_existing=True)).blocked


async def budget_panel(app_client, headers):
    return await panel(app_client, headers, "/api/budget")


async def test_budget_settle_closes_one_uncertain_call_with_the_stated_cost_and_refuses_what_is_not_uncertain(
        cfg, app_client, headers, sessionmaker, owner_sessionmaker, make_gateway, run):  # noqa: F811
    gateway = make_gateway(Upstream(_no_usage), paid_spec())
    await call_uncertain(gateway, run)
    state = await snapshot(owner_sessionmaker)
    operation_id = str(only(state["operations"]).operation_id)
    assert only(state["reservations"]).state == "uncertain"
    shown = (await budget_panel(app_client, headers))["uncertain"]
    assert [u["operation_id"] for u in shown] == [operation_id]  # the panel sees the open item first

    base = p(operation_id=operation_id, actual_cost_usd="0.0123", note="счёт №1, синтетика")
    await refuse(cfg, "budget.settle", *base, code=EXIT_USAGE, text="confirmation_required")  # no --yes
    await refuse(cfg, "budget.settle", *base, "--revision", "1", "--yes", code=EXIT_USAGE, text="ревизии нет")  # a create-style row
    for bad in ("-1", "1e5", "abc", "0,5", "1" * 13 + ".0"):
        await refuse(cfg, "budget.settle", *p(operation_id=operation_id, actual_cost_usd=bad), "--yes", code=EXIT_USAGE)  # money is a decimal STRING
    await refuse(cfg, "budget.settle", *p(operation_id=uuid.uuid4(), actual_cost_usd="1"), "--yes", code=EXIT_USAGE, text="not_found")
    assert only(await reservations(owner_sessionmaker)).state == "uncertain"  # nothing above changed anything
    assert await count(owner_sessionmaker, UsageEventRow, UsageEventRow.entry_kind != "attempt_final") == 0

    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "budget.settle", *base, "--yes", "--command-id", cid))
    assert res["command_id"] == cid
    reservation = only(await reservations(owner_sessionmaker))
    assert (reservation.state, reservation.actual_cost_usd) == ("settled", Decimal("0.0123"))
    operation = only((await snapshot(owner_sessionmaker))["operations"])
    assert operation.state == "succeeded"  # the owner states money was taken -> the unknown call is a success
    assert await count(owner_sessionmaker, UsageEventRow, UsageEventRow.event_key == f"owner-settle:{only((await snapshot(owner_sessionmaker))['attempts']).attempt_id}") == 1
    seen = await budget_panel(app_client, headers)  # SECOND client: the uncertain item is gone, the known cost is the stated one
    assert seen["uncertain"] == []
    paid = next(s_ for s_ in seen["scopes"] if s_["policy"]["scope"] == "paid_global")
    assert Decimal(paid["known_cost_usd"]) == Decimal("0.0123") and Decimal(paid["unsettled_bounds_usd"]) == 0
    raw = await panel(app_client, headers, "/api/usage?range=all")
    assert Decimal(raw["totals"]["cost_usd"]) == Decimal("0.0123") and raw["totals"]["unknown_cost_count"] == 0

    again = frame(await _out(cfg, "budget.settle", *base, "--yes", "--command-id", cid))
    assert again["data"]["replayed"] is True and await count(owner_sessionmaker, UsageEventRow) == 2  # same receipt, no second event
    await refuse(cfg, "budget.settle", *p(operation_id=operation_id, actual_cost_usd="9"), "--yes", code=EXIT_CONFLICT)  # another sum later: refused
    assert only(await reservations(owner_sessionmaker)).actual_cost_usd == Decimal("0.0123")  # not overwritten


async def test_budget_unblock_is_refused_while_a_call_is_uncertain_and_lifts_the_lock_after_settle(
        cfg, app_client, headers, sessionmaker, owner_sessionmaker, make_gateway, run):  # noqa: F811
    big = make_gateway(Upstream(lambda r: httpx.Response(200, json=completion(10_000_000, 1_000_000))), paid_spec())
    await call(big, run)  # spend above the estimate: the scope locks itself
    assert await lock_blocked(sessionmaker) is True
    assert next(s_ for s_ in (await budget_panel(app_client, headers))["scopes"] if s_["policy"]["scope"] == "paid_global")["blocked"] is True
    async with transaction(sessionmaker) as s:  # let one more paid call through to create an UNCERTAIN reservation, then re-lock
        await s.execute(text("UPDATE budget_locks SET blocked = false"))
    other = make_gateway(Upstream(_no_usage), paid_spec())
    await call_uncertain(other, run)
    async with transaction(sessionmaker) as s:
        await s.execute(text("UPDATE budget_locks SET blocked = true"))
    uncertain = [r for r in await reservations(owner_sessionmaker) if r.state == "uncertain"]
    assert len(uncertain) == 1

    scopes = '["paid_global"]'
    await refuse(cfg, "budget.unblock", "-p", f"scopes={scopes}", code=EXIT_USAGE, text="confirmation_required")  # no --yes
    await refuse(cfg, "budget.unblock", "-p", "scopes=[]", "--yes", code=EXIT_USAGE)  # at least one scope
    await refuse(cfg, "budget.unblock", "-p", 'scopes=["nonsense"]', "--yes", code=EXIT_USAGE)
    await refuse(cfg, "budget.unblock", "-p", f"scopes={scopes}", "--yes", code=EXIT_CONFLICT, text="state_conflict")  # reconcile first
    assert await lock_blocked(sessionmaker) is True  # still locked

    (open_item,) = (await budget_panel(app_client, headers))["uncertain"]  # the panel names the operation to reconcile
    await ok(cfg, "budget.settle", *p(operation_id=open_item["operation_id"], actual_cost_usd="0.001"), "--yes")
    assert not [r for r in await reservations(owner_sessionmaker) if r.state in ("uncertain", "dispatched")]
    assert await lock_blocked(sessionmaker) is True  # settling alone does not lift the lock: that is the owner's second decision
    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "budget.unblock", "-p", f"scopes={scopes}", "--yes", "--command-id", cid))
    assert res["command_id"] == cid and res["data"]["result"] == {"scopes": ["paid_global"]}
    assert await lock_blocked(sessionmaker) is False
    assert next(s_ for s_ in (await budget_panel(app_client, headers))["scopes"] if s_["policy"]["scope"] == "paid_global")["blocked"] is False
    again = frame(await _out(cfg, "budget.unblock", "-p", f"scopes={scopes}", "--yes", "--command-id", cid))
    assert again["data"]["replayed"] is True
    await call(make_gateway(Upstream(), paid_spec()), run)  # paid calls flow again


# ---- 9.7 source.enable / source.model.put (versioned PATCH/PUT) ----------------------------------------------------------------------

async def a_source(app_client, keyed_headers, cred):
    body = {"schema_version": "0.2", "credential_id": cred["credential_id"], "base_url": "https://api.acme.example/v1",
            "endpoint_policy_id": str(POLICY), "model_aliases": ["fast"], "capabilities": ["llm.free"]}
    response = await app_client.post("/api/sources", json=body, headers=keyed_headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def source_db(sessionmaker, source_id):
    return await row(sessionmaker, SourceRow, uuid.UUID(source_id))


async def source_panel(app_client, keyed_headers, source_id):
    items = (await panel(app_client, keyed_headers, "/api/sources"))["data"]["items"]
    return next(i for i in items if i["source_id"] == source_id)


async def test_source_enable_is_confirmed_versioned_and_changes_the_row(cfg, app_client, keyed, sessionmaker):
    kheaders, cred = keyed
    source = await a_source(app_client, kheaders, cred)
    sid, rev = source["source_id"], source["revision"]
    assert (await source_db(sessionmaker, sid)).manual_enabled is False
    argv = p(source_id=sid, manual_enabled="true")
    await refuse(cfg, "source.enable", *argv, "--revision", rev, code=EXIT_USAGE, text="confirmation_required")
    await refuse(cfg, "source.enable", *argv, "--yes", code=EXIT_USAGE, text="revision")
    await refuse(cfg, "source.enable", *argv, "--revision", "99", "--yes", code=EXIT_CONFLICT, text="stale_revision")
    await refuse(cfg, "source.enable", *p(source_id=sid, manual_enabled="yes"), "--revision", rev, "--yes", code=EXIT_USAGE)
    await refuse(cfg, "source.enable", *p(source_id=uuid.uuid4(), manual_enabled="true"), "--revision", rev, "--yes", code=EXIT_USAGE, text="not_found")
    db = await source_db(sessionmaker, sid)
    assert (db.manual_enabled, str(db.revision)) == (False, rev)

    res = await ok(cfg, "source.enable", *argv, "--revision", rev, "--yes")
    assert res["data"]["data"]["manual_enabled"] is True
    db = await source_db(sessionmaker, sid)
    assert db.manual_enabled is True and db.revision == int(rev) + 1
    seen = await source_panel(app_client, kheaders, sid)  # SECOND client
    assert (seen["manual_enabled"], seen["revision"]) == (True, str(int(rev) + 1))
    await refuse(cfg, "source.enable", *argv, "--revision", rev, "--yes", code=EXIT_CONFLICT, text="stale_revision")  # the pre-change view
    await ok(cfg, "source.enable", *argv, "--revision", str(db.revision), "--yes")  # enabling an enabled source is a no-op
    assert (await source_db(sessionmaker, sid)).revision == db.revision
    await ok(cfg, "source.enable", *p(source_id=sid, manual_enabled="false"), "--revision", str(db.revision), "--yes")
    assert (await source_db(sessionmaker, sid)).manual_enabled is False
    assert (await source_panel(app_client, kheaders, sid))["manual_enabled"] is False


async def test_source_model_put_sets_a_priced_or_free_confirmed_model_with_revision_and_refuses_bad_input(cfg, app_client, keyed, sessionmaker):
    kheaders, cred = keyed
    source = await a_source(app_client, kheaders, cred)
    sid, rev = source["source_id"], source["revision"]
    base = p(source_id=sid, alias="fast", upstream_model="acme/fast-1", max_output_cap=4096, default_max_output=512)

    await refuse(cfg, "source.model.put", *base, code=EXIT_USAGE, text="revision")
    await refuse(cfg, "source.model.put", *base, "--revision", "99", code=EXIT_CONFLICT, text="stale_revision")
    await refuse(cfg, "source.model.put", *p(source_id=sid, alias="fast", upstream_model="m", max_output_cap=100, default_max_output=200),
                 "--revision", rev, code=EXIT_USAGE, text="validation_error")  # default above the cap
    await refuse(cfg, "source.model.put", *p(source_id=sid, alias="slow", upstream_model="m", max_output_cap=100, default_max_output=10),
                 "--revision", rev, code=EXIT_USAGE, text="validation_error")  # alias the source does not list
    await refuse(cfg, "source.model.put", *base, *p(paid="true", free_confirmed="true"), "--revision", rev, code=EXIT_USAGE)  # paid AND free
    await refuse(cfg, "source.model.put", *p(source_id=sid, alias="fast", upstream_model="m", max_output_cap=0, default_max_output=0),
                 "--revision", rev, code=EXIT_USAGE)  # outside the catalog range
    assert await count(sessionmaker, SourceModelRow, SourceModelRow.source_id == uuid.UUID(sid)) == 0
    assert str((await source_db(sessionmaker, sid)).revision) == rev

    await ok(cfg, "source.model.put", *base, "--revision", rev)  # default: paid
    model = await row(sessionmaker, SourceModelRow, (uuid.UUID(sid), "fast"))
    assert (model.upstream_model, model.max_output_cap, model.default_max_output, model.paid, model.free_confirmed) == ("acme/fast-1", 4096, 512, True, False)
    db = await source_db(sessionmaker, sid)
    assert db.revision == int(rev) + 1 and db.price_revision == 2  # the price revision moved with the model
    await refuse(cfg, "source.model.put", *base, "--revision", rev, code=EXIT_CONFLICT, text="stale_revision")

    await ok(cfg, "source.model.put", *base, *p(paid="false", free_confirmed="true"), "--revision", str(db.revision))
    model = await row(sessionmaker, SourceModelRow, (uuid.UUID(sid), "fast"))
    assert (model.paid, model.free_confirmed) == (False, True) and (await source_db(sessionmaker, sid)).revision == int(rev) + 2
    seen = await source_panel(app_client, kheaders, sid)  # SECOND client sees the new source revision
    assert seen["revision"] == str(int(rev) + 2)


# ---- 9.8 rollback.revert (a real system point over the prompts domain, confirmed by the owner's click) ------------------------------

AUTHOR = uuid.UUID(int=5)


async def publish_prompt(sessionmaker, content, revision):
    async with transaction(sessionmaker) as s:
        return await prompts.publish(s, kind="common", name="common", content=content, author_id=AUTHOR, expected_revision=revision)


async def prompt_text(sessionmaker):
    async with transaction(sessionmaker) as s:
        pointer = await prompts.current(s, kind="common", name="common")
        return await prompts.version_content(s, pointer.version.version_id)


async def test_rollback_revert_needs_yes_and_the_points_revision_restores_data_once_and_replays(cfg, app_client, headers, sessionmaker):
    first = await publish_prompt(sessionmaker, "до правки", None)
    await ok(cfg, "rollback.capture", *p(reason="перед правкой"), "-p", 'domains=["prompts"]')
    (item,) = (await ok(cfg, "rollback.points"))["data"]["items"]
    point_id, point_rev = item["rollback_point_id"], item["expected_revision"]
    await publish_prompt(sessionmaker, "после правки", first.revision)
    assert await prompt_text(sessionmaker) == "после правки"

    approvals_before = await count(sessionmaker, OwnerApproval)
    base = p(rollback_point_id=point_id, confirmed="true")
    await refuse(cfg, "rollback.revert", *base, "--revision", point_rev, code=EXIT_USAGE, text="confirmation_required")  # no --yes
    await refuse(cfg, "rollback.revert", *base, "--yes", code=EXIT_USAGE, text="revision")  # no revision
    await refuse(cfg, "rollback.revert", *base, "--revision", "99", "--yes", code=EXIT_CONFLICT)  # stale point revision
    await refuse(cfg, "rollback.revert", *p(rollback_point_id=point_id, mode="partial", confirmed="true"), "--revision", point_rev, "--yes",
                 code=EXIT_USAGE)  # mode outside the enum
    await refuse(cfg, "rollback.revert", *p(rollback_point_id=uuid.uuid4(), confirmed="true"), "--revision", "1", "--yes", code=EXIT_USAGE)  # unknown point
    assert await prompt_text(sessionmaker) == "после правки"  # nothing was restored by the refusals
    assert await count(sessionmaker, RollbackPoint, RollbackPoint.consumed_by_revert_id.is_not(None)) == 0
    assert await count(sessionmaker, OwnerApproval) == approvals_before  # and no consent was left behind by a refused click

    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "rollback.revert", *base, "--revision", point_rev, "--yes", "--command-id", cid))
    receipt = res["data"]["result"]
    assert res["command_id"] == cid and receipt["revert_id"] == cid
    assert receipt["state"] == "reverted" and receipt["reverted_domains"] == ["prompts"] and receipt["skipped_domains"] == []
    assert await prompt_text(sessionmaker) == "до правки"  # the REAL data came back
    async with transaction(sessionmaker) as s:
        stored = await s.get(RollbackPoint, uuid.UUID(point_id), populate_existing=True)
    assert str(stored.consumed_by_revert_id) == cid
    assert await count(sessionmaker, OwnerApproval, OwnerApproval.status.in_(("approved", "consumed"))) == approvals_before + 1  # the click's own consent

    fetched = (await ok(cfg, "rollback.receipt", *p(revert_id=cid)))["data"]["data"]  # read-back through the CLI
    assert fetched["state"] == "reverted" and fetched["rollback_point_id"] == point_id
    seen = (await panel(app_client, headers, f"/api/rollback/reverts/{cid}"))["data"]  # SECOND client
    assert seen["state"] == "reverted" and seen["reverted_domains"] == ["prompts"]
    listed = (await panel(app_client, headers, "/api/rollback/points"))["items"]
    assert [x["consumed_by_revert_id"] for x in listed if x["rollback_point_id"] == point_id] == [cid]

    again = frame(await _out(cfg, "rollback.revert", *base, "--revision", point_rev, "--yes", "--command-id", cid))
    assert again["data"]["replayed"] is True and again["data"]["result"] == receipt
    await publish_prompt(sessionmaker, "ещё правка", (await _prompt_revision(sessionmaker)))
    await refuse(cfg, "rollback.revert", *base, "--revision", point_rev, "--yes", code=EXIT_CONFLICT)  # a NEW click on a used point
    assert await prompt_text(sessionmaker) == "ещё правка"  # the used point does not roll back a second time


async def _prompt_revision(sessionmaker):
    async with transaction(sessionmaker) as s:
        return (await prompts.current(s, kind="common", name="common")).revision


# ---- 9.9 chat: session.new, policy.set, send + plans (dry_run / launch / reject) -----------------------------------------------------

PLAN = {"title": "Ключи", "goal": "Найти ключи", "agents": [{"role": "finder", "goal": "искать", "count": 3}]}


class Conductor:
    """SUBSTITUTED (named): the conductor MODEL. The real route, session/plan/task tables and the owner client are all real."""

    def __init__(self):
        self.seen, self.replies, self.boom = [], [], False

    async def __call__(self, messages):
        self.seen.append(messages)
        if self.boom:
            raise RuntimeError("bridge down")
        return self.replies.pop(0) if self.replies else json.dumps({"reply": "Вот план", "plan": PLAN})


@pytest.fixture
def conductor(app_client, tmp_path, monkeypatch):
    monkeypatch.delenv("SWARMDECK_ROY_CHAT_CONFIRM", raising=False)  # the env would override the owner's policy file
    state = app_client._transport.app.state
    fake = Conductor()
    state.conductor_chat, state.roy_chat_policy_file = fake, tmp_path / "chat_policy.json"
    return fake


async def chat_messages(app_client, headers, sid):
    return (await panel(app_client, headers, f"/api/v1/royal/sessions/{sid}/messages"))["messages"]


async def test_chat_session_new_creates_an_owned_session_the_panel_can_read_and_refuses_overlong_titles(cfg, app_client, headers, sessionmaker):
    before = await count(sessionmaker, ChatSession)
    res = await ok(cfg, "chat.session.new", *p(title="Разбор оффера"))
    sid = uuid.UUID(res["data"]["session_id"])
    db = await row(sessionmaker, ChatSession, sid)
    assert (db.created_by, db.title, db.archived_at) == (OWNER, "Разбор оффера", None)
    assert await count(sessionmaker, ChatSession) == before + 1
    assert await chat_messages(app_client, headers, sid) == []  # the panel's own session can open it
    untitled = uuid.UUID((await ok(cfg, "chat.session.new"))["data"]["session_id"])
    assert (await row(sessionmaker, ChatSession, untitled)).title == "" and untitled != sid
    await refuse(cfg, "chat.session.new", *p(title="т" * 201), code=EXIT_USAGE)  # over the catalog length: nothing is sent
    await refuse(cfg, "chat.session.new", *p(topic="x"), code=EXIT_USAGE, text="topic")  # an unknown param is refused
    await refuse(cfg, "chat.session.new", "--revision", "1", code=EXIT_USAGE, text="ревизии нет")
    assert await count(sessionmaker, ChatSession) == before + 2


async def test_chat_policy_set_writes_the_owners_mode_atomically_and_refuses_unknown_modes(cfg, app_client, headers, conductor):
    path = conductor_policy_file(app_client)
    initial = (await ok(cfg, "chat.policy"))["data"]
    assert initial["mode"] == "always" and not path.exists()  # The default does not create a file.
    next_revision = str(int(initial["revision"]) + 1)
    await refuse(cfg, "chat.policy.set", *p(mode="whenever"), code=EXIT_USAGE)  # not in the enum: nothing sent
    await refuse(cfg, "chat.policy.set", *p(mode="never"), "--revision", "1", code=EXIT_USAGE, text="ревизии нет")
    assert not path.exists()
    res = await ok(cfg, "chat.policy.set", *p(mode="smart"))
    assert res["data"] == {
        "mode": "smart", "effective_mode": "smart", "configured_mode": "smart",
        "source": "file", "editable": True, "revision": next_revision,
        "modes": ["always", "never", "smart"], "default": "always",
        "receipt": None, "replayed": False,
    }
    stored = json.loads(path.read_text())
    assert stored["revision"] == next_revision
    assert stored["mode"] == "smart" and stored["updated_at"] and oct(path.stat().st_mode & 0o777) == "0o600"
    assert (await panel(app_client, headers, "/api/v1/royal/chat/policy"))["mode"] == "smart"  # SECOND client
    assert (await ok(cfg, "chat.policy"))["data"]["mode"] == "smart"
    await ok(cfg, "chat.policy.set", *p(mode="never"))
    assert json.loads(path.read_text())["mode"] == "never" and (await panel(app_client, headers, "/api/v1/royal/chat/policy"))["mode"] == "never"
    await ok(cfg, "chat.policy.set", *p(mode="never"))  # idempotent: the same value again
    assert json.loads(path.read_text())["mode"] == "never"


def conductor_policy_file(app_client):
    return app_client._transport.app.state.roy_chat_policy_file


async def plans_of(sessionmaker, sid):
    async with transaction(sessionmaker) as s:
        return list((await s.scalars(select(SwarmPlan).where(SwarmPlan.session_id == sid).order_by(SwarmPlan.created_at)
                                     .execution_options(populate_existing=True))).all())


async def test_chat_send_stores_both_messages_and_a_proposed_plan_and_honours_the_confirm_mode(
        cfg, app_client, headers, sessionmaker, conductor):
    sid = uuid.UUID((await ok(cfg, "chat.session.new"))["data"]["session_id"])
    await refuse(cfg, "chat.send", *p(session_id=sid, text="   "), code=EXIT_USAGE)  # blank: refused by the catalog, nothing sent
    await refuse(cfg, "chat.send", *p(session_id=sid, text="x" * 8001), code=EXIT_USAGE)
    await refuse(cfg, "chat.send", *p(session_id=sid, text="привет", confirm_mode="sometimes"), code=EXIT_USAGE)
    await refuse(cfg, "chat.send", *p(session_id=uuid.uuid4(), text="чужой"), code=EXIT_USAGE, text="not_found")
    assert conductor.seen == [] and await count(sessionmaker, ChatMessage) == 0 and await plans_of(sessionmaker, sid) == []

    conductor.replies = [json.dumps({"reply": "Уточни источники", "plan": None})]  # a plain answer: no plan
    first = (await ok(cfg, "chat.send", *p(session_id=sid, text="хочу ключи")))["data"]
    assert first["reply"] == "Уточни источники" and first["plan"] is None
    assert conductor.seen[0][0]["role"] == "system" and conductor.seen[0][-1] == {"role": "user", "content": "хочу ключи"}

    sent = (await ok(cfg, "chat.send", *p(session_id=sid, text="из форумов")))["data"]  # the default mode `always` asks for confirmation
    assert sent["confirmation"] == {"mode": "always", "required": True, "auto_launched": False}
    plan = sent["plan"]
    assert plan["status"] == "proposed" and plan["agents"] == 4 and plan["task_ids"] == []
    (db_plan,) = await plans_of(sessionmaker, sid)
    assert (str(db_plan.id), db_plan.status, db_plan.created_by, db_plan.root_task_id) == (plan["plan_id"], "proposed", OWNER, None)
    assert [m["role"] for m in conductor.seen[1][1:]] == ["user", "assistant", "user"]  # history reached the model in order
    async with transaction(sessionmaker) as s:
        authors = list(await s.scalars(select(ChatMessage.author).where(ChatMessage.session_id == sid).order_by(ChatMessage.created_at)))
    assert authors == ["owner", "conductor", "owner", "conductor"]
    history = await chat_messages(app_client, headers, sid)  # SECOND client reads the same dialogue and plan
    assert [m["author"] for m in history] == authors and history[-1]["plan"]["plan_id"] == plan["plan_id"]
    assert await count(sessionmaker, Task, Task.params["swarm_plan_id"].astext == plan["plan_id"]) == 0  # confirmation required: no task yet

    auto_sid = uuid.UUID((await ok(cfg, "chat.session.new"))["data"]["session_id"])  # confirm_mode=never launches at once
    auto = (await ok(cfg, "chat.send", *p(session_id=auto_sid, text="сразу запускай", confirm_mode="never")))["data"]
    assert auto["confirmation"] == {"mode": "never", "required": False, "auto_launched": True} and auto["plan"]["status"] == "launched"
    (auto_task,) = await task_ids_for(sessionmaker, auto["plan"]["plan_id"])
    assert auto_task == uuid.UUID(auto["plan"]["root_task_id"]) and (await task_panel(app_client, headers, auto_task))["state"] == "queued"

    conductor.boom = True  # Acceptance is unknown after an adapter exception, even when local rows roll back.
    messages_before = await count(sessionmaker, ChatMessage, ChatMessage.session_id == sid)
    calls_before = len(conductor.seen)
    code, _, err = await parity(cfg, "chat.send", *p(session_id=sid, text="ещё"))
    assert code == EXIT_UNKNOWN and "operation_unknown" in err and "outcome_unknown=true" in err
    assert len(conductor.seen) == calls_before + 1
    assert await count(sessionmaker, ChatMessage, ChatMessage.session_id == sid) == messages_before  # nothing half-written
    assert [p_.id for p_ in await plans_of(sessionmaker, sid)] == [db_plan.id]


async def task_ids_for(sessionmaker, plan_id):
    async with transaction(sessionmaker) as s:
        return list(await s.scalars(select(Task.id).where(Task.params["swarm_plan_id"].astext == plan_id)))


async def proposed_plan(cfg, sessionmaker, conductor):
    sid = uuid.UUID((await ok(cfg, "chat.session.new"))["data"]["session_id"])
    plan = (await ok(cfg, "chat.send", *p(session_id=sid, text="предложи план")))["data"]["plan"]
    return sid, plan["plan_id"]


async def plan_row(sessionmaker, plan_id):
    return await row(sessionmaker, SwarmPlan, uuid.UUID(plan_id))


async def test_plan_dry_run_prices_without_creating_a_task_then_launch_needs_yes_and_is_idempotent(
        cfg, app_client, headers, sessionmaker, conductor):
    sid, plan_id = await proposed_plan(cfg, sessionmaker, conductor)
    dry = (await ok(cfg, "plan.dry_run", *p(plan_id=plan_id)))["data"]
    assert dry["status"] == "dry_run" and dry["root_task_id"] is None and dry["agents"] == 4
    assert (await plan_row(sessionmaker, plan_id)).status == "dry_run" and await task_ids_for(sessionmaker, plan_id) == []  # priced, nothing created
    assert [m["plan"]["status"] for m in await chat_messages(app_client, headers, sid) if m["plan"]] == ["dry_run"]
    await refuse(cfg, "plan.dry_run", *p(plan_id=plan_id), "--revision", "1", code=EXIT_USAGE, text="ревизии нет")
    await refuse(cfg, "plan.dry_run", *p(plan_id=uuid.uuid4()), code=EXIT_USAGE, text="not_found")

    await refuse(cfg, "plan.launch", *p(plan_id=plan_id), code=EXIT_USAGE, text="confirmation_required")  # no --yes
    assert (await plan_row(sessionmaker, plan_id)).status == "dry_run" and await task_ids_for(sessionmaker, plan_id) == []
    await refuse(cfg, "plan.launch", *p(plan_id=uuid.uuid4()), "--yes", code=EXIT_USAGE, text="not_found")

    launched = (await ok(cfg, "plan.launch", *p(plan_id=plan_id), "--yes"))["data"]
    assert launched["status"] == "launched" and launched["root_task_id"]
    (task_id,) = await task_ids_for(sessionmaker, plan_id)
    db = await task_row(sessionmaker, task_id)
    assert (db.role, db.state, db.created_by) == ("recruiter", "queued", OWNER) and "finder ×3" in db.goal
    assert str((await plan_row(sessionmaker, plan_id)).root_task_id) == launched["root_task_id"] == str(task_id)
    assert (await task_panel(app_client, headers, task_id))["state"] == "queued"  # SECOND client sees the created task
    assert [m["plan"]["status"] for m in await chat_messages(app_client, headers, sid) if m["plan"]] == ["launched"]

    again = (await ok(cfg, "plan.launch", *p(plan_id=plan_id), "--yes"))["data"]  # a repeat returns the same plan, no second task
    assert again["root_task_id"] == launched["root_task_id"] and await task_ids_for(sessionmaker, plan_id) == [task_id]
    await refuse(cfg, "plan.dry_run", *p(plan_id=plan_id), code=EXIT_CONFLICT, text="state_conflict")  # a launched plan is not re-priced
    await refuse(cfg, "plan.reject", *p(plan_id=plan_id), code=EXIT_CONFLICT, text="state_conflict")  # nor rejected after launch
    assert (await plan_row(sessionmaker, plan_id)).status == "launched"


async def test_plan_reject_marks_the_plan_and_launch_after_reject_is_refused_with_no_task(cfg, app_client, headers, sessionmaker, conductor):
    sid, plan_id = await proposed_plan(cfg, sessionmaker, conductor)
    await refuse(cfg, "plan.reject", *p(plan_id=uuid.uuid4()), code=EXIT_USAGE, text="not_found")
    assert (await plan_row(sessionmaker, plan_id)).status == "proposed"
    res = (await ok(cfg, "plan.reject", *p(plan_id=plan_id)))["data"]
    assert res["status"] == "rejected" and (await plan_row(sessionmaker, plan_id)).status == "rejected"
    assert [m["plan"]["status"] for m in await chat_messages(app_client, headers, sid) if m["plan"]] == ["rejected"]  # SECOND client
    await refuse(cfg, "plan.launch", *p(plan_id=plan_id), "--yes", code=EXIT_CONFLICT, text="state_conflict")
    assert await task_ids_for(sessionmaker, plan_id) == [] and (await plan_row(sessionmaker, plan_id)).status == "rejected"
    again = (await ok(cfg, "plan.reject", *p(plan_id=plan_id)))["data"]  # rejecting twice is harmless
    assert again["status"] == "rejected"


# ---- 9.10 node.check + node.cleanup.preview/execute (the REAL OperationsExecutor, real subprocess pytest, real workspace store on disk) ------

@pytest.fixture
async def ops(sessionmaker, store, tmp_path):
    from tests.synthetic_check_launcher import SyntheticCheckLauncher

    return OperationsExecutor(sessionmaker, store, runs_dir=tmp_path / "runs", apply_timeout_s=1.5, settle_s=2.0,
                              idle_s=0.05, heartbeat_s=0.2, check_launcher=SyntheticCheckLauncher())


async def operation_via(cfg, operation_id):
    return (await ok(cfg, "operation.get", *p(operation_id=operation_id)))["data"]["data"]


async def test_node_check_is_unsupported_without_an_executor_then_runs_a_real_preset_coalesces_and_replays(
        cfg, app_client, headers, sessionmaker, node_id, store, ops):
    state = app_client._transport.app.state
    _, ref = await to_active(app_client, headers, node_id, store, PROJECT)
    await refuse(cfg, "node.check", *p(server_id=node_id, preset="pytest", workspace_revision=ref), code=EXIT_UNAVAILABLE, text="unsupported")
    assert await count(sessionmaker, HarnessOperation) == 0  # no executor: nothing queued, no emulation

    state.harness_operations = ops
    argv = p(server_id=node_id, preset="pytest", workspace_revision=ref, deadline_s=120)
    await refuse(cfg, "node.check", *argv, "--revision", "1", code=EXIT_USAGE, text="ревизии нет")  # a create-style row takes no revision
    await refuse(cfg, "node.check", *p(server_id=node_id, preset="rm-rf"), code=EXIT_USAGE)  # not in the preset enum: nothing sent
    await refuse(cfg, "node.check", *p(server_id=node_id, preset="pytest", deadline_s=601), code=EXIT_USAGE)
    await refuse(cfg, "node.check", *p(server_id=node_id, preset="pytest", workspace_revision="rev-" + "0" * 32 + "-g1"), code=EXIT_USAGE, text="not_found")
    await refuse(cfg, "node.check", *p(server_id=uuid.uuid4(), preset="pytest"), code=EXIT_USAGE, text="not_found")
    assert await count(sessionmaker, HarnessOperation) == 0

    cid = str(uuid.uuid4())
    sent = frame(await _out(cfg, "node.check", *argv, "--command-id", cid))
    queued = sent["data"]
    assert queued["status"] == "accepted" and queued["result"]["state"] == "queued" and sent["command_id"] == cid  # accepted is NOT completed
    op_id = queued["operation_id"]
    db = await row(sessionmaker, HarnessOperation, uuid.UUID(op_id))
    assert (db.kind, db.state, db.workspace_revision, db.exit_status, db.owner_id, db.node_id) == ("check.pytest", "queued", ref, None, OWNER, node_id)
    assert (await operation_via(cfg, op_id))["state"] == "queued"
    again = frame(await _out(cfg, "node.check", *argv, "--command-id", cid))
    assert again["data"]["replayed"] is True and again["data"]["operation_id"] == op_id  # same command id: the same operation
    other = frame(await _out(cfg, "node.check", *argv))  # a NEW command for the same open check coalesces into it
    assert other["data"]["operation_id"] == op_id and await count(sessionmaker, HarnessOperation) == 1

    await drain(ops)  # the executor really runs pytest in a private copy of the revision
    db = await row(sessionmaker, HarnessOperation, uuid.UUID(op_id))
    assert (db.state, db.exit_status, db.error_code, db.attempts) == ("completed", 0, None, 1) and db.finished_at is not None
    via_cli = await operation_via(cfg, op_id)
    seen = (await panel(app_client, headers, f"/api/harness/operations/{op_id}"))["data"]  # SECOND client
    for view in (via_cli, seen):
        assert (view["state"], view["exit_status"], view["workspace_revision"]) == ("completed", 0, ref)
    assert (store.root / via_cli["stdout_ref"]).read_text().strip()  # real captured stdout
    overview = (await ok(cfg, "node.operations", *p(server_id=node_id)))["data"]["data"]
    assert overview["checks"]["supported"] is True and "pytest" in overview["presets"] and overview["cleanup"]["supported"] is True

    failing = {"pyproject.toml": PROJECT["pyproject.toml"], "test_bad.py": (b"def test_bad():\n    assert 1 == 2\n", 0o644)}
    _, bad_ref = await to_active(app_client, headers, node_id, store, failing)
    bad = frame(await _out(cfg, "node.check", *p(server_id=node_id, preset="pytest", workspace_revision=bad_ref)))["data"]["operation_id"]
    await drain(ops)
    done = await operation_via(cfg, bad)
    assert done["state"] == "failed" and done["exit_status"] not in (None, 0)  # a failing project is reported, not hidden
    assert (await row(sessionmaker, HarnessOperation, uuid.UUID(bad))).state == "failed"


async def expire_upload(owner_sessionmaker, upload_id):
    async with transaction(owner_sessionmaker) as s:
        await s.execute(text("UPDATE harness_upload_operations SET expires_at = now() - interval '1 hour' WHERE upload_id = :i"), {"i": uuid.UUID(upload_id)})


async def test_node_cleanup_preview_is_read_only_and_execute_removes_exactly_the_previewed_set_after_yes_digest_and_revision(
        cfg, app_client, headers, sessionmaker, owner_sessionmaker, node_id, store, ops):
    from tests.integration.test_harness_workspace_activation_pg import register

    app_client._transport.app.state.harness_operations = ops
    old = await register(app_client, headers, node_id, store, {"a.txt": (b"a", 0o644)})  # an expired staging dir: a candidate
    await expire_upload(owner_sessionmaker, old["upload_id"])
    _, ref1 = await to_active(app_client, headers, node_id, store, {"one.txt": (b"1", 0o644)})
    _, ref2 = await to_active(app_client, headers, node_id, store, {"two.txt": (b"2", 0o644)})
    tree_before = sorted(x.as_posix() for x in store.root.rglob("*"))
    await refuse(cfg, "node.cleanup.preview", *p(server_id=node_id, keep=101), code=EXIT_USAGE)  # outside the catalog range
    await refuse(cfg, "node.cleanup.preview", *p(server_id=node_id), "--revision", "1", code=EXIT_USAGE, text="ревизии нет")
    prev = (await ok(cfg, "node.cleanup.preview", *p(server_id=node_id, keep=1)))["data"]
    assert sorted(x.as_posix() for x in store.root.rglob("*")) == tree_before  # PREVIEW DELETES NOTHING
    assert await count(sessionmaker, HarnessRevisionRetirement) == 0
    observation = prev["result"]["observation"]
    digest, preview_id, rev = observation["digest"], prev["operation_id"], prev["revision"]
    kinds = {i["path"]: i["kind"] for i in observation["items"]}
    assert prev["result"]["state"] == "completed" and len(digest) == 64
    assert kinds[f"staging/{old['transport_descriptor']['staging_locator']}"] == "staging"
    retiring = next(path for path, kind in kinds.items() if kind == "revision").split("/", 1)[1]
    kept = ({ref1, ref2} - {retiring}).pop()
    assert (await operation_via(cfg, preview_id))["observation"]["digest"] == digest  # the preview is a stored, readable operation
    again = (await ok(cfg, "node.cleanup.preview", *p(server_id=node_id, keep=1)))["data"]
    assert again["result"]["observation"]["digest"] == digest  # deterministic set

    base = p(operation_id=preview_id, preview_digest=digest)
    await refuse(cfg, "node.cleanup.execute", *base, "--revision", rev, code=EXIT_USAGE, text="confirmation_required")  # no --yes
    await refuse(cfg, "node.cleanup.execute", *base, "--yes", code=EXIT_USAGE, text="revision")
    await refuse(cfg, "node.cleanup.execute", *p(operation_id=preview_id, preview_digest="0" * 64), "--revision", rev, "--yes", code=EXIT_CONFLICT)  # tampered
    await refuse(cfg, "node.cleanup.execute", *p(operation_id=preview_id, preview_digest="xyz"), "--revision", rev, "--yes", code=EXIT_USAGE)  # not sha256
    await refuse(cfg, "node.cleanup.execute", *base, "--revision", "999", "--yes", code=EXIT_CONFLICT, text="stale_revision")
    await refuse(cfg, "node.cleanup.execute", *p(operation_id=uuid.uuid4(), preview_digest=digest), "--revision", "1", "--yes", code=EXIT_USAGE, text="not_found")
    assert store.published_path(retiring).exists() and (store.root / "staging" / old["transport_descriptor"]["staging_locator"]).exists()
    assert await count(sessionmaker, HarnessRevisionRetirement) == 0  # every refusal left the disk and the DB alone

    cid = str(uuid.uuid4())
    sent = frame(await _out(cfg, "node.cleanup.execute", *base, "--revision", rev, "--yes", "--command-id", cid))
    assert sent["command_id"] == cid and sent["data"]["status"] == "accepted" and sent["data"]["result"]["state"] == "queued"
    assert store.published_path(retiring).exists()  # accepted is not executed
    replay = frame(await _out(cfg, "node.cleanup.execute", *base, "--revision", rev, "--yes", "--command-id", cid))
    assert replay["data"]["replayed"] is True and replay["data"]["operation_id"] == sent["data"]["operation_id"]
    await drain(ops)

    exec_id = sent["data"]["operation_id"]
    done = await operation_via(cfg, exec_id)
    assert done["state"] == "completed" and done["observation"]["counts"] == {"completed": len(kinds), "conflict": 0, "unknown": 0}
    assert all(item["status"] == "completed" for item in done["observation"]["items"])
    assert not store.published_path(retiring).exists() and store.published_path(kept).exists()  # only the previewed revision went
    assert not (store.root / "staging" / old["transport_descriptor"]["staging_locator"]).exists()
    assert (store.root / "markers").is_dir()
    async with transaction(sessionmaker) as s:
        assert (await s.scalar(select(HarnessRevisionRetirement.revision_ref))) == retiring
    seen = (await panel(app_client, headers, f"/api/harness/operations/{exec_id}"))["data"]  # SECOND client
    assert seen["state"] == "completed" and seen["observation"]["counts"]["completed"] == len(kinds)
    stale = await app_client.post("/api/tasks", headers=headers, json=envelope(OLD | dict(  # the retired revision is no longer a valid input
        goal="late", role="coder", execution="harness", server_id=str(node_id), chat_session_id=str(uuid.uuid4()), workspace_revision=retiring)))
    assert stale.status_code in (404, 409, 422)


# ---- 9.11 checks that touch an outside system: models.check / tool.check / source.check ---------------------------------------------
# SUBSTITUTED (named, in each test): the far end of the probe. models.check really GETs a loopback server on 127.0.0.1:120xx (the only
# address the route accepts); tool.check and source.check go through the production routes and services with an httpx.MockTransport
# (the same injection points the backend's own tests use). No real provider, no real key, no paid call is ever made.

class Bridge:
    """A real HTTP listener on 127.0.0.1 in the route's allowed bridge range (12000..12099)."""

    def __init__(self, models):
        outer = self
        self.models, self.requests = models, []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.requests.append(self.path)
                body = json.dumps({"data": [{"id": m} for m in outer.models]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = None
        for port in range(12000, 12100):
            try:
                self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
                self.port = port
                break
            except OSError:
                continue
        if self.server is None:
            pytest.skip("no free loopback port in 12000..12099")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


async def test_models_check_probes_a_real_loopback_bridge_changes_nothing_and_refuses_non_loopback_targets(cfg, sessionmaker):
    bridge = Bridge(["parity-model", "other-model"])
    try:
        settings_before = await row(sessionmaker, AgentModelSettingsRow, 1)
        res = (await ok(cfg, "models.check", *p(bridge=bridge.url, model_id="parity-model")))["data"]["data"]
        assert res == {"bridge": bridge.url, "ok": True, "status": "ok", "http_status": 200, "models_count": 2, "model_found": True}
        assert bridge.requests == ["/v1/models"]  # exactly one read-only GET reached the far end
        miss = (await ok(cfg, "models.check", *p(bridge=bridge.url, model_id="absent")))["data"]["data"]
        assert miss["ok"] is True and miss["model_found"] is False  # honest: the bridge is up, the model is not listed
        bare = (await ok(cfg, "models.check", *p(bridge=bridge.url)))["data"]["data"]
        assert bare["model_found"] is None and len(bridge.requests) == 3
        for outside in ("http://127.0.0.1:8000", "http://10.0.0.5:12000", "https://127.0.0.1:12000", "http://example.com:12000",
                        f"http://user:pw@127.0.0.1:{bridge.port}"):
            before = len(bridge.requests)
            await refuse(cfg, "models.check", *p(bridge=outside), code=EXIT_USAGE, text="validation_error")  # the SERVER refuses, nothing is probed
            assert len(bridge.requests) == before
        await refuse(cfg, "models.check", *p(bridge=bridge.url), "--revision", "1", code=EXIT_USAGE, text="ревизии нет")
    finally:
        bridge.close()
    down = (await ok(cfg, "models.check", *p(bridge=bridge.url)))["data"]["data"]  # the listener is gone: reported as unavailable, not as a crash
    assert (down["ok"], down["status"], down["http_status"]) == (False, "unavailable", None)
    after = await row(sessionmaker, AgentModelSettingsRow, 1)
    assert (after.revision, after.overrides) == (settings_before.revision, settings_before.overrides)  # a probe is not a settings change


class TlsResolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


async def test_tool_check_is_a_free_reachability_probe_that_records_no_spend_and_changes_no_tool(
        cfg, app_client, headers, sessionmaker, owner_sessionmaker):
    state = app_client._transport.app.state
    hits = []

    def handler(request):
        hits.append((request.method, request.headers.get("host"), "authorization" in request.headers or "x-api-key" in request.headers))
        return httpx.Response(401)

    state.tool_check_resolver, state.tool_check_transport = TlsResolver(), httpx.MockTransport(handler)  # SUBSTITUTED: DNS and the provider
    made = await command(app_client, headers, "POST", "/api/tools",
                         {"name": "parity-probe", "adapter": "parallel_search", "base_url": "https://api.parallel.ai"})
    tool_id = uuid.UUID(made["tool_id"])
    before = await row(sessionmaker, ToolDefRow, tool_id)
    ops_before, usage_before = await count(sessionmaker, ExternalOperation), await count(sessionmaker, UsageEventRow)

    await refuse(cfg, "tool.check", *p(tool_id=tool_id), "--revision", "1", code=EXIT_USAGE, text="ревизии нет")  # create-style row
    await refuse(cfg, "tool.check", *p(tool_id=uuid.uuid4()), code=EXIT_USAGE, text="not_found")
    assert hits == []

    cid = str(uuid.uuid4())
    res = frame(await _out(cfg, "tool.check", *p(tool_id=tool_id), "--command-id", cid))
    assert res["command_id"] == cid
    assert res["data"]["result"]["check"] == {"reachable": True, "http_status": 401, "paid_call": False}
    assert hits == [("GET", "api.parallel.ai", False)]  # one keyless GET to the pinned registry host: nothing to authorise, nothing to bill
    again = frame(await _out(cfg, "tool.check", *p(tool_id=tool_id), "--command-id", cid))
    assert again["data"]["replayed"] is True and len(hits) == 1  # the same command id never probes twice
    after = await row(sessionmaker, ToolDefRow, tool_id)
    assert (after.revision, after.price_per_call_usd, after.enabled) == (before.revision, before.price_per_call_usd, before.enabled)
    assert (await count(sessionmaker, ExternalOperation), await count(sessionmaker, UsageEventRow)) == (ops_before, usage_before)  # no paid-call trace
    assert next(t for t in (await panel(app_client, headers, "/api/tools"))["items"] if t["tool_id"] == str(tool_id))["revision"] == str(before.revision)

    state.tool_check_transport = httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")))  # an unreachable provider
    dead = frame(await _out(cfg, "tool.check", *p(tool_id=tool_id)))["data"]["result"]["check"]
    assert dead == {"reachable": False, "reason": "transport_error", "paid_call": False}


async def test_source_check_probes_models_with_the_stored_key_records_health_and_refuses_an_unready_or_disabled_source(
        cfg, app_client, keyed, sessionmaker, owner_sessionmaker):
    kheaders, cred = keyed
    state = app_client._transport.app.state
    seen = []

    def handler(request):  # SUBSTITUTED: the provider. The route, gateway, key decryption and health bookkeeping are real.
        seen.append((request.method, request.url.path, request.headers.get("authorization", "")))
        return httpx.Response(200, json={"data": []})

    gateway = Gateway(sessionmaker, DbSources(sessionmaker), transport=httpx.MockTransport(handler), keys=state.credential_keys)
    state.gateway = gateway
    try:
        source = await a_source(app_client, kheaders, cred)
        sid = source["source_id"]
        await refuse(cfg, "source.check", *p(source_id=sid), "--revision", "1", code=EXIT_USAGE, text="ревизии нет")
        assert seen == []
        code, _, err = await parity(cfg, "source.check", *p(source_id=sid))  # the network is not declared ready yet: nothing leaves
        assert code != EXIT_OK and "network_not_ready" in err and seen == [] and await count(sessionmaker, CredentialCheckRow) == 0

        await boot(sessionmaker)  # a ready network (C14 readiness) in the real DB
        await refuse(cfg, "source.check", *p(source_id=uuid.uuid4()), code=EXIT_USAGE, text="not_found")
        code, _, err = await parity(cfg, "source.check", *p(source_id=sid))  # ready but key and source are still disabled by the owner
        assert code != EXIT_OK and "forbidden" in err and seen == [] and await count(sessionmaker, CredentialCheckRow) == 0

        await ok(cfg, "credential.enable", *p(credential_id=cred["credential_id"], manual_enabled="true"), "--revision", cred["revision"], "--yes")
        await ok(cfg, "source.model.put", *p(source_id=sid, alias="fast", upstream_model="acme/fast-1", max_output_cap=4096,
                                            default_max_output=512, paid="false", free_confirmed="true"), "--revision", source["revision"])
        current = await source_db(sessionmaker, sid)
        await ok(cfg, "source.enable", *p(source_id=sid, manual_enabled="true"), "--revision", str(current.revision), "--yes")
        assert (await source_db(sessionmaker, sid)).health == "unverified"
        assert [str(c.source_id) for c in await DbSources(sessionmaker).candidates("fast")] == []  # unverified: the router does not use it

        res = (await ok(cfg, "source.check", *p(source_id=sid)))["data"]["data"]
        assert res == {"availability": "healthy", "credential_health": "healthy", "source_health": "healthy"}
        assert [(m, path) for m, path, _ in seen] == [("GET", "/v1/models")] and seen[0][2].startswith("Bearer synthetic-parity-")  # the stored key left only here
        assert (await source_db(sessionmaker, sid)).health == "healthy"
        assert (await source_panel(app_client, kheaders, sid))["technical_health"] == "healthy"  # SECOND client
        assert [str(c.source_id) for c in await DbSources(sessionmaker).candidates("fast")] == [sid]  # the check made it routable
        async with transaction(sessionmaker) as s:
            checks = list(await s.scalars(select(CredentialCheckRow)))
        assert [(c.method, c.availability, c.purpose) for c in checks] == [("liveness", "healthy", "credential_check")]

        dead = Gateway(sessionmaker, DbSources(sessionmaker), transport=httpx.MockTransport(lambda r: httpx.Response(401)), keys=state.credential_keys)
        state.gateway = dead
        try:
            bad = (await ok(cfg, "source.check", *p(source_id=sid)))["data"]["data"]
            assert (bad["availability"], bad["credential_health"]) == ("dead", "dead")  # a rejected key is reported as dead, never as healthy
            assert (await source_db(sessionmaker, sid)).health == "dead"
        finally:
            await dead.aclose()
    finally:
        await gateway.aclose()


# ---- 9.12 finance: non-USD credits are never merged into USD; child-task attribution -------------------------------------------------

def _at(minutes_ago=5):
    return datetime.now(UTC) - timedelta(minutes=minutes_ago)


async def final_event(owner_engine, sessionmaker, recorded_events, *, task_id=None, **draft):
    """One REAL ledger entry made by the backend's own service (operation -> attempt -> reservation -> dispatched -> attempt_final).
    A call that was never sent (`sent="no"`) has no dispatched reservation, exactly as in the ledger's own tests."""
    async with owner_engine.begin() as conn:
        operation_id = await make_operation(conn, kind="llm", safety="remote_idempotent", task_id=task_id)
        attempt_id = await make_attempt(conn, operation_id, source_revision=1, price_revision=1)
    if draft.get("sent", "yes") != "no":
        await _dispatch(sessionmaker, attempt_id, bound="0.75", recorded_events=recorded_events)
    at = draft.pop("at", None) or _at()
    usage_draft = _draft(operation_id, at, **draft).model_copy(update={"task_id": None if task_id is None else str(task_id)})
    async with sessionmaker.begin() as session:
        await usage_svc.record_attempt_final(session, attempt_id, event_key=f"attempt-final:{attempt_id}", usage=usage_draft, at=at)
    return operation_id, attempt_id


async def test_budget_view_keeps_credits_per_service_and_unit_apart_from_usd_and_exposes_the_other_usage_components(
        cfg, app_client, headers, sessionmaker, owner_engine, recorded_events):
    # one credits-priced call with a KNOWN amount (two units on two services: they must never be summed together or into USD)
    await final_event(owner_engine, sessionmaker, recorded_events, cost="0.10", outcome="success", tokens=(1, 1),
                      credits={"amount": "2", "unit": "points"}, service="provider-a")
    await final_event(owner_engine, sessionmaker, recorded_events, cost="0.10", outcome="success", tokens=(1, 1),
                      credits={"amount": "7.5", "unit": "credits"}, service="provider-b")
    await final_event(owner_engine, sessionmaker, recorded_events, cost="0.10", outcome="success", tokens=(1, 1),
                      credits={"amount": "3", "unit": "points"}, service="provider-a")  # same service+unit: summed WITHIN the unit
    # the same service's call that did not report its credits (amount unknown) and one that was never sent
    await final_event(owner_engine, sessionmaker, recorded_events, cost="0.05", outcome="success", tokens=(1, 1), service="provider-a")
    await final_event(owner_engine, sessionmaker, recorded_events, cost=None, outcome="error", sent="no", service="provider-a")
    for kind in ("registration", "captcha_solve", "other"):
        await final_event(owner_engine, sessionmaker, recorded_events, cost="0.01", outcome="success", kind=kind, service="provider-c")

    code, out, err = await parity(cfg, "budget.view", "-p", "range=all")
    assert code == EXIT_OK, err
    view = frame(out)
    assert view["type"] == "parity.finance"

    # --- the source of truth: the panel's own /api/usage and the backend service ---
    raw = (await panel(app_client, headers, "/api/usage?range=all"))["totals"]
    by_unit = {(c["service"], c["unit"]): c for c in raw["credits_by_unit"]}
    assert set(by_unit) == {("provider-a", "points"), ("provider-b", "credits")}
    assert Decimal(by_unit[("provider-a", "points")]["known_amount"]) == Decimal(5) and Decimal(by_unit[("provider-b", "credits")]["known_amount"]) == Decimal("7.5")
    assert Decimal(raw["known_cost_usd"]) == Decimal("0.38")  # 3 x 0.10 + 0.05 + 3 x 0.01: USD only, credits contribute nothing
    assert (raw["registrations"], raw["captcha_solves"], raw["other_requests"], raw["not_sent_count"]) == (1, 1, 1, 1)

    # --- what the CLI view prints: a list of dicts, credits are NOT merged into USD, other components are separate keys ---
    credits = view["credits_by_unit"]
    assert isinstance(credits, list) and all(isinstance(c, dict) for c in credits)
    assert all(set(c) == {"service", "unit", "known_amount", "unknown_count"} for c in credits)
    shown = {(c["service"], c["unit"]): c for c in credits}
    assert set(shown) == {("provider-a", "points"), ("provider-b", "credits")}  # one row per (service, unit): never one merged number
    assert Decimal(shown[("provider-a", "points")]["known_amount"]) == Decimal(5)  # 2 + 3, inside one unit only
    assert Decimal(shown[("provider-b", "credits")]["known_amount"]) == Decimal("7.5")
    assert all(isinstance(c["unknown_count"], int) and c["unknown_count"] >= 0 for c in credits)
    assert Decimal(view["known_usd"]) == Decimal(raw["known_cost_usd"]) == Decimal("0.38")  # USD is the ledger's USD: 5 points / 7.5 credits are NOT in it
    assert view["other_components"] == {"registrations": 1, "captcha_solves": 1, "other_requests": 1, "not_sent_count": 1}
    assert view["attribution"]["jev"] == "not_recorded"  # no JEV usage exists in this run


async def test_credits_unknown_count_comes_only_from_the_ledger_when_the_service_declares_its_unit(
        cfg, app_client, headers, sessionmaker, owner_engine, recorded_events):
    """What the backend can and cannot say about credits whose amount was not reported. The ledger table forbids a unit WITHOUT an amount
    (`credits_amount IS NULL = credits_unit IS NULL`), so an unknown-amount call is a call of a known credits-service with no credits at all.
    The service counts those as `unknown_count` ONLY when told `credit_units={service: unit}`; `GET /api/usage` does not pass it
    (api/routes/feed.py `get_usage`), so the HTTP view -- and therefore `budget.view` -- reports unknown_count 0 for it today."""
    await final_event(owner_engine, sessionmaker, recorded_events, cost="0.10", outcome="success", credits={"amount": "2", "unit": "points"},
                      service="provider-a")
    await final_event(owner_engine, sessionmaker, recorded_events, cost="0.05", outcome="success", service="provider-a")  # amount not reported
    async with transaction(sessionmaker) as s:
        declared = await usage_svc.get_usage_report(s, range="all", credit_units={"provider-a": "points"})
        undeclared = await usage_svc.get_usage_report(s, range="all")
    (row_,) = declared.totals.credits_by_unit
    assert (row_.service, row_.unit, Decimal(row_.known_amount), row_.unknown_count) == ("provider-a", "points", Decimal(2), 1)  # the ledger CAN say it
    assert declared.totals.coverage.value == "partial"
    assert [c.unknown_count for c in undeclared.totals.credits_by_unit] == [0]

    view = frame(await _run(cfg, "budget.view", "-p", "range=all"))
    (shown,) = view["credits_by_unit"]
    assert (shown["service"], shown["unit"], Decimal(shown["known_amount"])) == ("provider-a", "points", Decimal(2))
    http_view = (await panel(app_client, headers, "/api/usage?range=all"))["totals"]["credits_by_unit"]
    assert [c["unknown_count"] for c in http_view] == [shown["unknown_count"]]  # the CLI prints exactly what the owner HTTP API says, no more


async def _run(cfg, action, *argv):
    return await _out(cfg, action, *argv)


async def test_budget_view_groups_each_childs_tokens_under_its_own_root_and_never_attributes_cost_or_jev(
        cfg, app_client, headers, sessionmaker, owner_engine, recorded_events):
    async with owner_engine.begin() as conn:  # two trees: root A (+ child A1) and root B (+ child B1); depth/root_id as the spawn path sets them
        root_a = await make_task(conn, role="researcher", created_by=OWNER)
        child_a = await make_task(conn, parent_id=root_a, root_id=root_a, depth=1, role="finder", source="spawn", created_by=OWNER)
        root_b = await make_task(conn, role="coder", created_by=OWNER)
        child_b = await make_task(conn, parent_id=root_b, root_id=root_b, depth=1, role="browser", source="spawn", created_by=OWNER)
    spent = {root_a: (100, 10), child_a: (30, 3), root_b: (7, 1), child_b: (50, 5)}
    for task_id, tokens in spent.items():  # every event is attributed to its task through the REAL operation -> usage_events.task_id link
        await final_event(owner_engine, sessionmaker, recorded_events, task_id=task_id, cost="0.01", outcome="success", tokens=tokens)
    assert await count(sessionmaker, UsageEventRow, UsageEventRow.task_id.in_(list(spent))) == 4

    view = frame(await _run(cfg, "budget.view", "-p", "range=all"))
    assert view["type"] == "parity.finance"
    groups = {g["root_id"]: g for g in view["children"]}
    assert set(groups) == {str(root_a), str(root_b)}  # two roots, nothing else, and no child shown as its own root
    for root, kids in ((root_a, {child_a}), (root_b, {child_b})):
        agents = {a["task_id"]: a for a in groups[str(root)]["agents"]}
        assert set(agents) == {str(root), *map(str, kids)}  # a child is grouped ONLY under the root of its own tree
        assert agents[str(root)]["depth"] == 0
        for kid in kids:
            assert agents[str(kid)]["depth"] == 1
    a, b = ({x["task_id"]: x for x in groups[str(r)]["agents"]} for r in (root_a, root_b))
    assert (a[str(child_a)]["role"], a[str(child_a)]["tokens_in"], a[str(child_a)]["tokens_out"], a[str(child_a)]["calls"]) == ("finder", 30, 3, 1)
    assert (a[str(root_a)]["role"], a[str(root_a)]["tokens_in"], a[str(root_a)]["tokens_out"]) == ("researcher", 100, 10)
    assert (b[str(child_b)]["role"], b[str(child_b)]["tokens_in"], b[str(child_b)]["tokens_out"]) == ("browser", 50, 5)
    assert str(child_b) not in a and str(child_a) not in b  # no cross-tree leak
    assert all("cost" not in k and "usd" not in k for g in groups.values() for x in g["agents"] for k in x)  # tokens only: cost is not attributed

    seen = (await panel(app_client, headers, "/api/v1/royal/tokens"))["by_agent"]  # SECOND client: the same grouping source
    assert {(x["task_id"], x["root_id"], x["tokens_in"], x["tokens_out"]) for x in seen} == {
        (str(t), str(r), i, o) for (t, r), (i, o) in
        {(root_a, root_a): spent[root_a], (child_a, root_a): spent[child_a], (root_b, root_b): spent[root_b], (child_b, root_b): spent[child_b]}.items()}
    assert view["attribution"]["jev"] == "not_recorded" and view["attribution"]["children"] == "tokens_only"
    assert view["attribution"]["children_partial"] is False  # 4 rows is far below the server's 50-row limit
    assert set(view["attribution"]["tokens_window"]) >= {"days", "hours"}

    tree = (await ok(cfg, "task.tree", *p(task_id=child_a)))["data"]  # the tree read agrees on who the child's root is
    assert str(root_a) in json.dumps(tree)


# =====================================================================================================================================
# 10. READ actions through the REAL `harness parity run` CLI against the real backend on PostgreSQL. Every answer is compared with a SECOND
# client: the panel's own httpx GET of the SAME path/query (the CLI frame's `data` is the owner API JSON unchanged). The entities are real
# (rows made by the real routes/services) and at least one concrete value is checked against the DB row. Unknown/foreign ids exit non-zero.
# =====================================================================================================================================
from swarmdeck.core.models.harness_control import HarnessEvent  # noqa: E402
from swarmdeck.core.models.journal import RevertReceipt  # noqa: E402
from swarmdeck.core.models.roy_control import RoyNode  # noqa: E402
from swarmdeck.services import conductor_bridge, harness_events  # noqa: E402
from swarmdeck.testing.factories import make_task as factory_task  # noqa: E402


async def same_as_panel(cfg, app_client, headers, action, path, *argv):
    """CLI read == the panel's own GET of `path` (whole body, nothing stripped). -> the data."""
    frame_ = await ok(cfg, action, *argv)
    assert frame_["type"] == "parity.result" and frame_["action"] == action and frame_["mutation"] is False
    assert frame_["data"] == await panel(app_client, headers, path), action
    return frame_["data"]


async def not_found(cfg, action, *argv):
    """An unknown/foreign object: exit 2 (usage) with the server's `not_found`, never a success."""
    await refuse(cfg, action, *argv, code=EXIT_USAGE, text="not_found")


def lease_holder_sql():
    return text("SELECT holder_id FROM leader_leases WHERE name = 'orchestrator'")


async def start_run_of(sessionmaker, task):
    """A queued task -> really started (leader lease + dispatch readiness once per database) and heartbeating: -> the started run."""
    async with transaction(sessionmaker) as s:
        lease = (await s.execute(lease_holder_sql())).scalar_one_or_none()
    holder = lease or uuid.uuid4()
    if lease is None:
        async with transaction(sessionmaker) as s:
            await _prepare_dispatch(s, holder)
    async with transaction(sessionmaker) as s:
        started = await _start(s, str(task), "1", holder)
        await leases.heartbeat(s, started.run_token)
    return started


async def done_task_with_events(sessionmaker, app_client, headers, events=3):
    """A real task that ran, produced `events` harness events (the real projection into the journal) and finished with a result."""
    task = await new_task(app_client, headers, "task with a result")
    started = await start_run_of(sessionmaker, task)
    for n in range(1, events + 1):
        async with transaction(sessionmaker) as s:
            await harness_events.project(s, run_id=uuid.UUID(str(started.run_id)), kind="step_done", summary=f"шаг {n}", source_seq=n)
    async with transaction(sessionmaker) as s:
        current = await tasks_svc.get_task_snapshot(s, str(task))
        await tasks_svc.finish_task(s, str(task), run_id=started.run_id, run_token=started.run_token, expected_revision=current.revision,
                                    outcome="completed", summary="Готово: три шага", limitations=["проверено на синтетике"])
    return task, started


# ---- 10.1 chat: chat.messages + chief.conductor ---------------------------------------------------------------------------------------

async def test_chat_messages_and_chief_conductor_reads_match_the_panels_own_get(cfg, app_client, headers, sessionmaker, owner_sessionmaker, conductor):
    sid = uuid.UUID((await ok(cfg, "chat.session.new", *p(title="Чтение")))["data"]["session_id"])
    empty = await same_as_panel(cfg, app_client, headers, "chat.messages", f"/api/v1/royal/sessions/{sid}/messages", *p(session_id=sid))
    assert empty == {"messages": [], "more": False, "next_cursor": None}  # empty terminal page

    sent = (await ok(cfg, "chat.send", *p(session_id=sid, text="хочу ключи")))["data"]  # a real dialogue with a proposed plan
    seen = await same_as_panel(cfg, app_client, headers, "chat.messages", f"/api/v1/royal/sessions/{sid}/messages", *p(session_id=sid))
    async with transaction(sessionmaker) as s:
        stored = list(await s.scalars(select(ChatMessage).where(ChatMessage.session_id == sid).order_by(ChatMessage.created_at)))
    assert [m["id"] for m in seen["messages"]] == [str(m.id) for m in stored]  # the real DB rows, in order
    assert [(m["author"], m["content"]) for m in seen["messages"]][0] == ("owner", "хочу ключи")
    (db_plan,) = await plans_of(sessionmaker, sid)
    assert seen["messages"][-1]["plan"]["plan_id"] == sent["plan"]["plan_id"] == str(db_plan.id)

    foreign = uuid.uuid4()
    async with transaction(owner_sessionmaker) as s:  # a session of ANOTHER owner
        s.add(ChatSession(id=foreign, created_by=FOREIGN_OWNER, title="чужая"))
    messages_before = await count(sessionmaker, ChatMessage)
    for other in (foreign, uuid.uuid4()):
        await not_found(cfg, "chat.messages", *p(session_id=other))
    await refuse(cfg, "chat.messages", *p(session_id="not-a-uuid"), code=EXIT_USAGE)  # nothing is sent
    assert await count(sessionmaker, ChatMessage) == messages_before

    async with transaction(sessionmaker) as s:
        await conductor_bridge.set_settings(s, "parity/model-1", ["parity/fallback-1"])
    conductor_view = await same_as_panel(cfg, app_client, headers, "chief.conductor", "/api/v1/royal/conductor")
    assert (conductor_view["model"], conductor_view["fallbacks"]) == ("parity/model-1", ["parity/fallback-1"])  # the stored settings
    async with transaction(sessionmaker) as s:
        assert (await conductor_bridge.get_settings(s)) == ("parity/model-1", ["parity/fallback-1"])
    assert conductor_view["configured"] is False and conductor_view["available"] == []  # no bridge in this app: reported, not invented


# ---- 10.2 tasks: task.list / task.result / task.question / task.tree / task.control / task.events ------------------------------------

async def test_task_reads_list_result_question_tree_control_and_events_match_the_panels_own_get(
        cfg, app_client, headers, sessionmaker, owner_engine):
    queued = await new_task(app_client, headers, "still queued")
    task, started = await done_task_with_events(sessionmaker, app_client, headers, events=3)
    async with owner_engine.begin() as conn:  # a child of the finished task (a real row of the same tree, same owner)
        child = await factory_task(conn, parent_id=task, root_id=task, depth=1, role="finder", source="spawn", created_by=OWNER, goal="child goal")

    # task.list: the whole page, then a state filter, then a limit with a cursor (path+query identical on both clients)
    listed = await same_as_panel(cfg, app_client, headers, "task.list", "/api/tasks")
    by_id = {i["task_id"]: i for i in listed["items"]}
    assert {str(queued), str(task), str(child)} <= set(by_id)
    assert by_id[str(queued)]["state"] == (await task_row(sessionmaker, queued)).state == "queued"
    assert by_id[str(task)]["state"] == (await task_row(sessionmaker, task)).state == "done"
    assert by_id[str(child)]["parent_task_id"] == str(task) and by_id[str(child)]["root_task_id"] == str(task)
    only_done = await same_as_panel(cfg, app_client, headers, "task.list", "/api/tasks?state=done", *p(state="done"))
    assert {i["task_id"] for i in only_done["items"]} == {str(task)} and all(i["state"] == "done" for i in only_done["items"])
    tree_only = await same_as_panel(cfg, app_client, headers, "task.list", f"/api/tasks?root_task_id={task}", *p(root_task_id=task))
    assert {i["task_id"] for i in tree_only["items"]} == {str(task), str(child)}
    first_page = await same_as_panel(cfg, app_client, headers, "task.list", "/api/tasks?limit=1", *p(limit=1))
    assert len(first_page["items"]) == 1 and first_page["next_cursor"]
    second = await same_as_panel(cfg, app_client, headers, "task.list", f"/api/tasks?limit=1&cursor={first_page['next_cursor']}",
                                 *p(limit=1, cursor=first_page["next_cursor"]))
    assert second["items"][0]["task_id"] != first_page["items"][0]["task_id"]  # the cursor really moved on

    # task.result: the stored result of the finished task, null for the queued one
    result = await same_as_panel(cfg, app_client, headers, "task.result", f"/api/tasks/{task}/result", *p(task_id=task))
    assert (result["data"]["summary"], result["data"]["limitations"]) == ("Готово: три шага", ["проверено на синтетике"])
    async with transaction(sessionmaker) as s:
        assert (await s.get(Task, task, populate_existing=True)).result["summary"] == result["data"]["summary"]  # the DB column
    pending = await same_as_panel(cfg, app_client, headers, "task.result", f"/api/tasks/{queued}/result", *p(task_id=queued))
    assert pending["data"] is None

    # task.question: null when nothing is asked, the real open question when the task waits for the owner
    none = await same_as_panel(cfg, app_client, headers, "task.question", f"/api/tasks/{queued}/question", *p(task_id=queued))
    assert none["data"] is None
    option = {"choice_id": str(uuid.uuid4()), "label": "Вариант Б"}
    asker, _ = await ask_a_question(sessionmaker, app_client, headers, choices=[option])
    asked = await same_as_panel(cfg, app_client, headers, "task.question", f"/api/tasks/{asker}/question", *p(task_id=asker))
    wait = await wait_row(sessionmaker, asker)
    assert asked["data"]["question_id"] == str(wait.question_id) and asked["data"]["choices"] == [option]

    # task.tree: the root with its child, from either end of the tree (cost floats come from the same ledger on both sides)
    tree = await same_as_panel(cfg, app_client, headers, "task.tree", f"/api/v1/royal/tasks/{task}/tree", *p(task_id=task))
    assert tree["root_id"] == str(task) and tree["total"] == 2 and [c["task_id"] for c in tree["tree"]["children"]] == [str(child)]
    assert tree["tree"]["state"] == "done" and tree["tree"]["children"][0]["state"] == "queued"
    from_child = await same_as_panel(cfg, app_client, headers, "task.tree", f"/api/v1/royal/tasks/{child}/tree", *p(task_id=child))
    assert from_child == tree  # any node gives the whole tree

    # task.control: the logical state (task row) and the physical state of the last run, separately
    control = await same_as_panel(cfg, app_client, headers, "task.control", f"/api/v1/royal/tasks/{task}/control", *p(task_id=task))
    row_ = await task_row(sessionmaker, task)
    assert control["task_id"] == str(task) and control["logical"] == {"state": row_.state, "revision": row_.revision}
    assert control["physical"]["run_id"] == str(started.run_id) and control["physical"]["attempt_no"] == 1
    assert (await same_as_panel(cfg, app_client, headers, "task.control", f"/api/v1/royal/tasks/{queued}/control",
                                *p(task_id=queued)))["physical"]["state"] == "none"  # a task that never ran

    # task.events: all three projected events, then a limit + cursor continuation (the second page starts after the first)
    events = await same_as_panel(cfg, app_client, headers, "task.events", f"/api/v1/royal/tasks/{task}/events", *p(task_id=task))
    assert [i["summary"] for i in events["items"]] == ["шаг 1", "шаг 2", "шаг 3"] and events["has_more"] is False
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(HarnessEvent).where(HarnessEvent.root_task_id == task)) == 3  # DB rows
    assert [i["run_id"] for i in events["items"]] == [str(started.run_id)] * 3 and events["last_cursor"] == "3"
    head = await same_as_panel(cfg, app_client, headers, "task.events", f"/api/v1/royal/tasks/{task}/events?limit=2", *p(task_id=task, limit=2))
    assert [i["summary"] for i in head["items"]] == ["шаг 1", "шаг 2"] and head["has_more"] is True
    tail = await same_as_panel(cfg, app_client, headers, "task.events",
                               f"/api/v1/royal/tasks/{task}/events?cursor={head['next_cursor']}&limit=2",
                               *p(task_id=task, cursor=head["next_cursor"], limit=2))
    assert [i["summary"] for i in tail["items"]] == ["шаг 3"] and tail["has_more"] is False
    assert (await same_as_panel(cfg, app_client, headers, "task.events", f"/api/v1/royal/tasks/{queued}/events", *p(task_id=queued)))["items"] == []


async def test_task_reads_of_unknown_or_foreign_tasks_fail_and_change_nothing(cfg, sessionmaker, owner_engine):
    async with owner_engine.begin() as conn:  # a task of ANOTHER owner
        foreign = await factory_task(conn, created_by=FOREIGN_OWNER, goal="чужая задача")
    before = (await count(sessionmaker, Task), await count(sessionmaker, TaskHold), await count(sessionmaker, HarnessEvent))
    for action in ("task.result", "task.question", "task.tree", "task.control", "task.events"):
        for target in (foreign, uuid.uuid4()):
            code, out, err = await parity(cfg, action, *p(task_id=target))
            assert code != EXIT_OK and "not_found" in err and "parity.result" not in out, (action, target, code, err)
    await refuse(cfg, "task.list", *p(state="sleeping"), code=EXIT_USAGE)  # not in the enum: nothing sent
    await refuse(cfg, "task.list", *p(limit=0), code=EXIT_USAGE)
    await refuse(cfg, "task.events", *p(task_id=foreign, limit=501), code=EXIT_USAGE)
    listed = {i["task_id"] for i in (await ok(cfg, "task.list"))["data"]["items"]}
    assert str(foreign) not in listed  # the foreign task is not in the owner's list either
    assert (await count(sessionmaker, Task), await count(sessionmaker, TaskHold), await count(sessionmaker, HarnessEvent)) == before
    assert (await task_row(sessionmaker, foreign)).state == "queued"


# ---- 10.3 asks.list + approvals.get ----------------------------------------------------------------------------------------------------

async def test_asks_list_and_approvals_get_match_the_panels_own_get_and_foreign_objects_are_not_found(
        cfg, app_client, headers, sessionmaker):
    assert (await same_as_panel(cfg, app_client, headers, "asks.list", "/api/tasks/asks"))["items"] == []  # nobody asks yet
    option = {"choice_id": str(uuid.uuid4()), "label": "Да"}
    task, waiting = await ask_a_question(sessionmaker, app_client, headers, choices=[option])
    asks = await same_as_panel(cfg, app_client, headers, "asks.list", "/api/tasks/asks")
    (item,) = asks["items"]
    wait = await wait_row(sessionmaker, task)
    db = await task_row(sessionmaker, task)
    assert (item["task_id"], item["question_id"], item["state"], item["revision"]) == (str(task), str(wait.question_id), db.state, str(db.revision))
    assert item["state"] == "waiting" and item["question"] == "Какой вариант выбрать?" and item["choices"] == [option]
    assert item["revision"] == waiting.revision

    aid, other = await make_approval(sessionmaker), await make_approval(sessionmaker)
    got = await same_as_panel(cfg, app_client, headers, "approvals.get", f"/api/approvals/{aid}", *p(approval_id=aid))
    stored = await row(sessionmaker, OwnerApproval, aid)
    assert got["data"]["approval_id"] == str(aid) and (got["data"]["status"], got["data"]["revision"]) == (stored.status, str(stored.revision)) == ("pending", "1")
    second = await same_as_panel(cfg, app_client, headers, "approvals.get", f"/api/approvals/{other}", *p(approval_id=other))
    assert second["data"]["approval_id"] == str(other) != got["data"]["approval_id"]  # each id returns its own approval

    foreign = await make_approval(sessionmaker, owner=FOREIGN_OWNER)  # the negative: foreign + unknown, nothing changes
    before = (await count(sessionmaker, OwnerApproval), (await row(sessionmaker, OwnerApproval, foreign)).revision)
    await not_found(cfg, "approvals.get", *p(approval_id=foreign))
    await not_found(cfg, "approvals.get", *p(approval_id=uuid.uuid4()))
    assert (await count(sessionmaker, OwnerApproval), (await row(sessionmaker, OwnerApproval, foreign)).revision) == before
    assert (await row(sessionmaker, OwnerApproval, foreign)).status == "pending"
    assert (await task_row(sessionmaker, task)).state == "waiting"  # reading the inbox did not touch the question's task


# ---- 10.4 nodes.list / node.get / operation.get / copies.list ----------------------------------------------------------------------------

async def test_nodes_node_operation_and_copies_reads_match_the_panels_own_get(
        cfg, app_client, headers, sessionmaker, owner_sessionmaker, node_id, tmp_path, store, ops):
    foreign_node = uuid.uuid4()
    async with transaction(owner_sessionmaker) as s:  # a node of ANOTHER owner
        s.add(RoyNode(node_id=foreign_node, name="foreign-node", owner_id=FOREIGN_OWNER, host="203.0.113.77", api_base="http://127.0.0.1:8001",
                      roles=["swarmdeck"], max_agents=1, token_hash="foreign-hash", ssh_port=22, ssh_user="w", ssh_fingerprint="SHA256:x", enabled=True))
    nodes = await same_as_panel(cfg, app_client, headers, "nodes.list", "/api/roy/nodes")
    names = {n["node_id"]: n for n in nodes["items"]}
    assert str(node_id) in names and str(foreign_node) not in names  # the owner sees only their own server
    stored = await row(sessionmaker, RoyNode, node_id)
    assert names[str(node_id)]["name"] == stored.name == "b1-own"

    profile = await same_as_panel(cfg, app_client, headers, "node.get", f"/api/roy/nodes/{node_id}", *p(node_id=node_id))
    assert profile["node"]["node_id"] == str(node_id) and (profile["node"]["name"], profile["node"]["host"]) == (stored.name, stored.host)
    assert "token_hash" not in json.dumps(profile) and "synthetic-node-hash" not in json.dumps(profile)  # no secret material is shown
    nodes_before = await count(sessionmaker, RoyNode)
    await not_found(cfg, "node.get", *p(node_id=foreign_node))
    await not_found(cfg, "node.get", *p(node_id=uuid.uuid4()))
    assert await count(sessionmaker, RoyNode) == nodes_before and (await row(sessionmaker, RoyNode, foreign_node)).enabled is True

    # operation.get: a REAL harness operation made through the CLI action node.check by the real OperationsExecutor (read while queued, then done)
    app_client._transport.app.state.harness_operations = ops
    _, ref = await to_active(app_client, headers, node_id, store, PROJECT)
    op_id = (await ok(cfg, "node.check", *p(server_id=node_id, preset="pytest", workspace_revision=ref, deadline_s=120)))["data"]["operation_id"]
    op = uuid.UUID(op_id)
    queued = await same_as_panel(cfg, app_client, headers, "operation.get", f"/api/harness/operations/{op}", *p(operation_id=op))
    db = await row(sessionmaker, HarnessOperation, op)
    assert queued["data"]["operation_id"] == op_id and (queued["data"]["state"], queued["data"]["kind"]) == (db.state, db.kind) == ("queued", "check.pytest")
    await drain(ops)  # the executor really ran pytest: the read now shows the finished operation
    finished = await same_as_panel(cfg, app_client, headers, "operation.get", f"/api/harness/operations/{op}", *p(operation_id=op))
    db = await row(sessionmaker, HarnessOperation, op)
    assert (finished["data"]["state"], finished["data"]["exit_status"]) == (db.state, db.exit_status) == ("completed", 0)
    assert finished["data"]["workspace_revision"] == db.workspace_revision == ref
    ops_before = await count(sessionmaker, HarnessOperation)
    await not_found(cfg, "operation.get", *p(operation_id=uuid.uuid4()))
    assert await count(sessionmaker, HarnessOperation) == ops_before and (await row(sessionmaker, HarnessOperation, op)).state == "completed"

    # copies.list: a real directory tree under the app's copies root
    root, proc = tmp_path / "copies-read", tmp_path / "proc-read"
    for name, payload in (("run-a", b"aaa"), ("run-b", b"bb")):
        (root / name).mkdir(parents=True)
        (root / name / "f").write_bytes(payload)
    proc.mkdir()
    state = app_client._transport.app.state
    state.copies_root, state.copies_proc = root, proc
    copies = await same_as_panel(cfg, app_client, headers, "copies.list", "/api/roy/copies")
    assert {c["name"]: c["size_bytes"] for c in copies["data"]["items"]} == {"run-a": 3, "run-b": 2} and copies["data"]["total_bytes"] == 5
    assert sorted(x.name for x in root.iterdir()) == ["run-a", "run-b"]  # listing deleted nothing


# ---- 10.5 rollback.receipt (a real revert made through the CLI, then read back) ----------------------------------------------------------

async def test_rollback_receipt_read_matches_the_panels_own_get_and_unknown_receipts_are_not_found(cfg, app_client, headers, sessionmaker):
    first = await publish_prompt(sessionmaker, "до отката", None)
    await ok(cfg, "rollback.capture", *p(reason="для чтения квитанции"), "-p", 'domains=["prompts"]')
    (item,) = (await ok(cfg, "rollback.points"))["data"]["items"]
    await publish_prompt(sessionmaker, "после правки", first.revision)
    cid = str(uuid.uuid4())
    done = frame(await _out(cfg, "rollback.revert", *p(rollback_point_id=item["rollback_point_id"], confirmed="true"),
                            "--revision", item["expected_revision"], "--yes", "--command-id", cid))["data"]["result"]
    assert done["revert_id"] == cid and await prompt_text(sessionmaker) == "до отката"

    receipt = await same_as_panel(cfg, app_client, headers, "rollback.receipt", f"/api/rollback/reverts/{cid}", *p(revert_id=cid))
    stored = await row(sessionmaker, RevertReceipt, uuid.UUID(cid))  # the DB row is what both clients show
    assert receipt["data"]["revert_id"] == str(stored.revert_id) == cid
    assert (receipt["data"]["state"], receipt["data"]["reverted_domains"]) == (stored.state, list(stored.reverted_domains)) == ("reverted", ["prompts"])
    assert receipt["data"]["rollback_point_id"] == str(stored.rollback_point_id) == item["rollback_point_id"]

    receipts, text_now = await count(sessionmaker, RevertReceipt), await prompt_text(sessionmaker)
    await not_found(cfg, "rollback.receipt", *p(revert_id=uuid.uuid4()))
    await refuse(cfg, "rollback.receipt", *p(revert_id="not-a-uuid"), code=EXIT_USAGE)
    assert await count(sessionmaker, RevertReceipt) == receipts and await prompt_text(sessionmaker) == text_now  # reads change nothing
    assert (await row(sessionmaker, RevertReceipt, uuid.UUID(cid))).state == "reverted"


# ---- 10.6 aliases.get / usage.raw / tokens.get / budget.get -------------------------------------------------------------------------------

async def test_aliases_get_matches_the_panels_own_get_with_a_real_source_and_model(cfg, app_client, headers, sessionmaker, keyed):
    kheaders, cred = keyed
    assert (await same_as_panel(cfg, app_client, headers, "aliases.get", "/api/settings/model-aliases"))["data"]["items"] == []  # no model yet
    source = await a_source(app_client, kheaders, cred)
    sid = source["source_id"]
    await ok(cfg, "source.model.put", *p(source_id=sid, alias="fast", upstream_model="acme/fast-1", max_output_cap=4096, default_max_output=512),
             "--revision", source["revision"])
    seen = await same_as_panel(cfg, app_client, headers, "aliases.get", "/api/settings/model-aliases")
    (group,) = seen["data"]["items"]  # one alias, one source
    assert group["alias"] == "fast"
    (entry,) = group["sources"]
    model = await row(sessionmaker, SourceModelRow, (uuid.UUID(sid), "fast"))
    db = await source_db(sessionmaker, sid)
    assert (entry["source_id"], entry["upstream_model"], entry["max_output_cap"], entry["default_max_output"]) == (
        sid, model.upstream_model, model.max_output_cap, model.default_max_output) == (sid, "acme/fast-1", 4096, 512)
    assert entry["revision"] == str(db.revision) and entry["paid"] is True and SECRET not in json.dumps(seen)  # the secret is never shown
    before = (await count(sessionmaker, SourceModelRow), (await source_db(sessionmaker, sid)).revision)
    await refuse(cfg, "aliases.get", *p(alias="fast"), code=EXIT_USAGE, text="alias")  # the row has no parameters: nothing is sent
    assert (await count(sessionmaker, SourceModelRow), (await source_db(sessionmaker, sid)).revision) == before


async def test_usage_raw_tokens_and_budget_reads_match_the_panels_own_get_over_real_ledger_entries(
        cfg, app_client, headers, sessionmaker, owner_engine, recorded_events):
    async with owner_engine.begin() as conn:
        root = await factory_task(conn, role="researcher", created_by=OWNER)
    ids = []
    for tokens in ((11, 2), (22, 4), (33, 6)):
        operation_id, _ = await final_event(owner_engine, sessionmaker, recorded_events, task_id=root, cost="0.01", outcome="success", tokens=tokens)
        ids.append(operation_id)
    assert await count(sessionmaker, UsageEventRow, UsageEventRow.task_id == root) == 3

    raw = await same_as_panel(cfg, app_client, headers, "usage.raw", "/api/usage/raw")
    mine = [e for e in raw["items"] if e["task_id"] == str(root)]
    assert sorted((e["tokens_in"], e["tokens_out"]) for e in mine) == [(11, 2), (22, 4), (33, 6)]  # the DB events, newest first
    assert {e["operation_id"] for e in mine} == {str(i) for i in ids}
    tail = await same_as_panel(cfg, app_client, headers, "usage.raw", "/api/usage/raw?tail=2", *p(tail=2))
    assert tail["items"] == raw["items"][:2] and len(tail["items"]) == 2  # tail cuts the same newest-first list
    ledger = (await count(sessionmaker, UsageEventRow))
    await refuse(cfg, "usage.raw", *p(tail=501), code=EXIT_USAGE)
    await refuse(cfg, "usage.raw", *p(tail=0), code=EXIT_USAGE)
    assert await count(sessionmaker, UsageEventRow) == ledger  # reading adds no event

    # tokens: the report is time-windowed (`now` is the server's clock); the request is identical on both sides, and the same ledger gives
    # the same numbers unless the clock crossed an hour boundary between the two GETs -- so compare the stable keys, not the clock windows
    via_cli = (await ok(cfg, "tokens.get", *p(days=3)))["data"]
    seen = await panel(app_client, headers, "/api/v1/royal/tokens?days=3")
    for key in ("days", "hours", "totals", "by_role", "by_model", "by_agent", "efficiency", "utc_offset_minutes"):
        assert via_cli[key] == seen[key], key
    assert via_cli["days"] == 3 and via_cli["hours"] == 24
    assert (via_cli["totals"]["tokens_in"], via_cli["totals"]["tokens_out"], via_cli["totals"]["calls"]) == (66, 12, 3)
    (agent,) = [a for a in via_cli["by_agent"] if a["task_id"] == str(root)]
    assert (agent["tokens_in"], agent["tokens_out"], agent["root_id"]) == (66, 12, str(root))
    hourly = (await ok(cfg, "tokens.get", *p(days=1, hours=6)))["data"]
    assert (hourly["days"], hourly["hours"], len(hourly["by_hour"])) == (1, 6, len(
        (await panel(app_client, headers, "/api/v1/royal/tokens?days=1&hours=6"))["by_hour"])) and hourly["totals"] == via_cli["totals"]
    await refuse(cfg, "tokens.get", *p(days=91), code=EXIT_USAGE)
    await refuse(cfg, "tokens.get", *p(hours=0), code=EXIT_USAGE)

    budget = await same_as_panel(cfg, app_client, headers, "budget.get", "/api/budget")
    async with transaction(sessionmaker) as s:
        policy = await s.get(BudgetPolicyRow, "paid_global", populate_existing=True)
    paid = next(x for x in budget["scopes"] if x["policy"]["scope"] == "paid_global")
    assert Decimal(paid["policy"]["limit"]) == policy.limit_amount and paid["policy"]["revision"] == str(policy.revision)
    assert budget["uncertain"] == [] and paid["blocked"] is False
    await refuse(cfg, "budget.get", *p(scope="paid_global"), code=EXIT_USAGE)  # the row has no parameters
    assert (await row(sessionmaker, BudgetPolicyRow, "paid_global")).revision == policy.revision  # reading changed nothing


# ---- 11. usage.get: the CLI read equals the panel's own GET, and the range / bucket are validated before any request ------------------

async def test_usage_get_matches_the_panels_own_get_over_real_ledger_entries_and_bad_ranges_are_usage_errors(
        cfg, app_client, headers, sessionmaker, owner_engine, recorded_events):
    async with owner_engine.begin() as conn:
        root = await factory_task(conn, role="researcher", created_by=OWNER)
    await final_event(owner_engine, sessionmaker, recorded_events, task_id=root, cost="0.02", outcome="success", tokens=(5, 1))
    await final_event(owner_engine, sessionmaker, recorded_events, task_id=root, cost=None, outcome="unknown", tokens=(None, None))
    ledger = await count(sessionmaker, UsageEventRow)

    # `as_of` is the server's clock at each request: compare everything except it (the ledger is identical for both reads)
    data = (await ok(cfg, "usage.get", *p(range="all")))["data"]
    seen = await panel(app_client, headers, "/api/usage?range=all")
    assert {k: v for k, v in data.items() if k != "as_of"} == {k: v for k, v in seen.items() if k != "as_of"}
    assert data["totals"]["cost_usd"] is None and data["totals"]["unknown_cost_count"] == 1  # the unknown price is not a zero
    assert Decimal(data["totals"]["known_cost_usd"]) == Decimal("0.02")
    by_day = (await ok(cfg, "usage.get", *p(range="7d", bucket="day")))["data"]
    again = await panel(app_client, headers, "/api/usage?range=7d&bucket=day")
    assert {k: v for k, v in by_day.items() if k != "as_of"} == {k: v for k, v in again.items() if k != "as_of"}
    await refuse(cfg, "usage.get", *p(range="forever"), code=EXIT_USAGE)
    await refuse(cfg, "usage.get", *p(bucket="week"), code=EXIT_USAGE)
    assert await count(sessionmaker, UsageEventRow) == ledger  # reading adds no event
