"""D4: `harness parity list|run` -- the typed core/server/finance action catalog -- through the REAL `harness.cli.main` and the REAL
`HttpSwarmdeckClient` (cookie jar, CSRF, error mapping). Only the socket hop is replaced by the stateful `ParityServer` below, which
keeps revisions, enforces `expected_revision`, replays `command_id` and records every mutation. The real backend on PostgreSQL is
covered by backend/tests/integration/test_harness_parity_core_pg.py.
"""

from __future__ import annotations

import io
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest
from test_cli_server_wiring import (
    COOKIE, CSRF, NODE, ROOT, FakeOwnerServer, Stdin, make_owner, wire_error, write_cfg,
)

from sqwidix import cli, parity_client
from sqwidix.client_session import EXIT_AUTH, EXIT_CONFLICT, EXIT_OK, EXIT_UNAVAILABLE, EXIT_USAGE
from sqwidix.parity_client import BY_ID, CATALOG, ParityError, build_request, finance_view

APPROVAL = "00000000-0000-0000-0000-0000000000b1"
OTHER = "00000000-0000-0000-0000-0000000000ff"
OP = "00000000-0000-0000-0000-0000000000c1"
CRED = "00000000-0000-0000-0000-0000000000d1"
HOLD = "00000000-0000-0000-0000-0000000000e1"


class ParityServer(FakeOwnerServer):
    def __init__(self):
        super().__init__()
        self.rev = {ROOT: 3, APPROVAL: 1, CRED: 1, "limits": 1, "budget": 1}
        self.replayed: dict[str, dict] = {}
        self.effects: list[tuple[str, str]] = []
        self.approval = "pending"
        self.cred_enabled = False
        self.limits = {"max_steps": None, "max_tokens": None}
        self.price_unknown = True
        self.expire_session = False
        self.known_usd = Decimal("1.25")
        self.uncertain = [{"operation_id": OP, "upper_bound_usd": "0.50", "model": "m"}]
        self.copies = ["old-copy"]
        self.wire_probe = False
        self.limit = "5"
        self.policy_rev = 1
        self.token_queries: list[str] = []
        self.extra_agents: list[dict] = []

    def _receipt(self, data, entity, rev):
        return 200, {"schema_version": "0.2", "command_id": data["command_id"], "status": "completed", "entity_ref": entity,
                     "revision": str(rev), "replayed": False, "result": {}}, []

    def _stale(self, data, key):
        if data.get("expected_revision") != str(self.rev[key]):
            body = wire_error("stale_revision")
            body["error"]["current_revision"] = str(self.rev[key])
            return 409, body, []
        return None

    def handle(self, method, path, headers, body):
        route = path.split("?")[0]
        if route == "/api/auth/login" or not (route.startswith("/api/") and route != "/api/auth/session"):
            return super().handle(method, path, headers, body)
        data = json.loads(body) if body else {}
        self.calls.append((method, path, data))
        for i, (suffix, status, payload) in enumerate(self.fail_next):
            if route.endswith(suffix):
                del self.fail_next[i]
                return status, payload if payload is not None else wire_error("dependency_unavailable", True), []
        if self.expire_session or headers.get("cookie") != f"swarm_session={COOKIE}":
            return 401, wire_error("unauthenticated"), []
        if method != "GET" and headers.get("x-csrf-token") != CSRF:
            return 403, wire_error("forbidden"), []
        if self.wire_probe:
            return 200, {"schema_version": "0.2", "data": None, "items": [], "status": "completed", "command_id": data.get("command_id"),
                         "entity_ref": {"type": "x", "id": ROOT}, "revision": "2", "replayed": False, "result": {}}, []
        if route == "/api/budget/paid_global" and method == "PATCH":
            if data.get("expected_revision") != str(self.policy_rev):
                body = wire_error("stale_revision")
                body["error"]["current_revision"] = str(self.policy_rev)
                return 409, body, []
            self.limit = data["payload"]["limit_usd"]
            self.policy_rev += 1
            self.effects.append(("budget_limit", str(self.limit)))
            return self._receipt(data, {"type": "budget_policy", "id": "paid_global"}, self.policy_rev)
        if route == "/api/budget/settle" and method == "POST":
            payload = data["payload"]
            if payload["operation_id"] != OP or not self.uncertain:
                return 409, wire_error("state_conflict"), []
            self.uncertain = []
            self.known_usd += Decimal(payload["actual_cost_usd"])
            self.effects.append(("settle", payload["actual_cost_usd"]))
            return self._receipt(data, {"type": "usage_event", "id": OP}, 1)
        if route == "/api/budget" and method == "GET":
            unsettled = "0.50" if self.uncertain else "0"
            return 200, {"schema_version": "0.2", "scopes": [{"policy": {"scope": "paid_global", "revision": str(self.policy_rev), "currency": "USD",
                         "limit": self.limit, "window_seconds": 86400, "enabled": True, "configured": True}, "known_cost_usd": format(self.known_usd, "f"),
                         "unsettled_bounds_usd": unsettled, "held_bounds_usd": "0.25", "total_usd": "2.00", "remaining_usd": "3",
                         "blocked": False}], "uncertain": self.uncertain}, []
        if route == "/api/usage":
            totals = {"known_cost_usd": format(self.known_usd, "f"), "cost_usd": None if self.price_unknown else format(self.known_usd, "f"), "unknown_cost_count": 2 if self.price_unknown else 0,
                      "coverage": "partial" if self.price_unknown else "complete", "reserved_upper_bound_usd": "0.75" if self.uncertain else "0.25",
                      "uncertain_count": len(self.uncertain),
                      "registrations": 1, "captcha_solves": 2, "other_requests": 3, "not_sent_count": 4,
                      "credits_by_unit": [{"service": "prov-a", "unit": "points", "known_amount": "7", "unknown_count": 0},
                                          {"service": "prov-b", "unit": "credits", "known_amount": "0", "unknown_count": 2}]}
            return 200, {"schema_version": "0.2", "totals": totals, "series": [], "by_model": [], "by_account": [], "next_cursor": None}, []
        if route == "/api/v1/royal/tokens":
            self.token_queries.append(route + "?" + (path.split("?", 1) + [""])[1])
            return 200, {"totals": {}, "days": 7, "hours": 24, "by_agent": self.extra_agents + [
                {"task_id": ROOT, "role": "coder", "depth": 0, "state": "done", "root_id": ROOT, "tokens_in": 10, "tokens_out": 5, "calls": 2},
                {"task_id": OTHER, "role": "coder", "depth": 1, "state": "done", "root_id": ROOT, "tokens_in": 4, "tokens_out": 1, "calls": 1}]}, []
        if route == "/api/approvals" and method == "GET":
            return 200, {"schema_version": "0.2", "items": [{"approval_id": APPROVAL, "revision": str(self.rev[APPROVAL]), "status": self.approval}]}, []
        if route.startswith("/api/approvals/") and route.endswith("/decision"):
            if route.split("/")[3] != APPROVAL:
                return 404, wire_error("not_found"), []
            stale = self._stale(data, APPROVAL)
            if stale:
                return stale
            self.approval = "approved" if data["payload"]["decision"] == "approve" else "rejected"
            self.rev[APPROVAL] += 1
            self.effects.append(("approval", self.approval))
            return self._receipt(data, {"type": "approval", "id": APPROVAL}, self.rev[APPROVAL])
        if route.endswith("/pause") and route.startswith("/api/tasks/"):
            if data["command_id"] in self.replayed:
                return 200, {**self.replayed[data["command_id"]], "replayed": True}, []
            stale = self._stale(data, ROOT)
            if stale:
                return stale
            self.rev[ROOT] += 1
            self.effects.append(("pause", data["payload"]["reason"]))
            code, receipt, extra = self._receipt(data, {"type": "task", "id": ROOT}, self.rev[ROOT])
            self.replayed[data["command_id"]] = receipt
            return code, receipt, extra
        if route == f"/api/credentials/{CRED}" and method == "PATCH":
            if data.get("expected_revision") != str(self.rev[CRED]):
                return 409, {**wire_error("stale_revision"), "schema_version": "0.2"}, []
            self.cred_enabled = data["manual_enabled"]
            self.rev[CRED] += 1
            self.effects.append(("credential", str(self.cred_enabled)))
            return 200, {"schema_version": "0.2", "data": {"credential_id": CRED, "revision": str(self.rev[CRED]), "manual_enabled": self.cred_enabled}}, []
        if route == "/api/settings/agent-limits" and method == "PATCH":
            stale = self._stale(data, "limits")
            if stale:
                return stale
            self.limits = dict(data["payload"])
            self.rev["limits"] += 1
            self.effects.append(("limits", json.dumps(self.limits)))
            return self._receipt(data, {"type": "system", "id": "limits"}, self.rev["limits"])
        if route == "/api/tasks" and method == "GET":
            view = self._view(ROOT)
            view["revision"] = str(self.rev[ROOT])
            return 200, {"schema_version": "0.2", "items": [view], "next_cursor": None}, []
        if route == "/api/settings/agent-limits":
            return 200, {"schema_version": "0.2", "revision": str(self.rev["limits"]), **self.limits}, []
        if route == "/api/roy/copies" and method == "GET":
            return 200, {"schema_version": "0.2", "data": {"items": [{"name": n, "size_bytes": 1, "active": False} for n in self.copies],
                                                          "total_bytes": len(self.copies)}}, []
        if route.startswith("/api/roy/copies/") and method == "DELETE":
            if data.get("confirm") != route.rsplit("/", 1)[1] or data["confirm"] not in self.copies:
                return 422, wire_error("validation_error"), []
            self.copies.remove(data["confirm"])
            self.effects.append(("copy", data["confirm"]))
            return 200, {"schema_version": "0.2", "data": {"name": data["confirm"], "freed_bytes": 1}}, []
        if route == "/api/harness/servers/" + NODE + "/worker":
            self.effects.append(("worker", data["payload"]["action"]))
            return 202, {"schema_version": "0.2", "command_id": data["command_id"], "status": "accepted",
                         "entity_ref": {"type": "harness_operation", "id": OP}, "revision": "1", "operation_id": OP, "replayed": False,
                         "result": {"operation_id": OP, "state": "queued"}}, []
        self.calls.pop()  # not a parity route: the contract-v1 base server answers it (and records it itself)
        return super().handle(method, path, headers, body)


@pytest.fixture
def stand(tmp_path):
    cfg, _, _ = write_cfg(tmp_path)
    return cfg, ParityServer()


def run(stand, argv, *, server=None):
    cfg, srv = stand
    srv = server or srv
    out, err = io.StringIO(), io.StringIO()
    client = make_owner(srv)
    code = cli.main(["parity", *argv, "--config", cfg] if argv[0] == "run" else ["parity", *argv], owner_factory=lambda c: client,
                    stdin=Stdin(""), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def mutations(srv):
    return [c for c in srv.calls if c[0] != "GET" and c[1] != "/api/auth/login"]


def test_catalog_is_listed_offline_and_covers_every_slice_area():
    code, out, _ = run((None, None), ["list", "--json"], server=ParityServer())
    assert code == EXIT_OK
    frame = json.loads(out)
    assert frame["type"] == "parity.catalog" and len(frame["actions"]) == len(CATALOG) >= 60
    areas = {a["area"] for a in frame["actions"]}
    assert areas >= {"chat", "plans", "tasks", "asks", "approvals", "servers", "copies", "rollback", "models", "keys", "tools", "finance"}
    assert all(a["path"].startswith("/api/") for a in frame["actions"])  # no free-form URL anywhere
    assert {a["id"] for a in frame["actions"]} == set(BY_ID)


def test_every_mutation_without_a_revision_or_confirmation_is_refused_before_any_request():
    for action in CATALOG:
        if not action.mutation:
            continue
        params = {}
        for p in action.params:
            if p.required:
                params[p.name] = {"uuid": CRED, "enum": p.enum[:1] and p.enum[0], "bool": "true", "int": str(max(p.lo, 1)), "money": "1",
                                  "moneynull": "1", "intnull": str(max(p.lo, 1)), "name": "n", "digest": "a" * 64, "json": "[]",
                                  "revision": "1"}.get(p.type, "x")
        if action.confirm:
            with pytest.raises(ParityError, match="confirmation_required"):
                build_request(action.id, params, revision="1" if action.rev == "required" else None)
        if action.rev == "required":
            with pytest.raises(ParityError, match="revision"):
                build_request(action.id, params, confirmed=True)


def test_pause_mutates_the_server_with_expected_revision_and_a_stale_view_is_a_conflict(stand):
    _, srv = stand
    argv = ["run", "task.pause", "-p", f"task_id={ROOT}", "-p", "reason=review", "--json"]
    code, out, err = run(stand, [*argv, "--revision", "9"])
    assert code == EXIT_CONFLICT and "stale_revision" in err and srv.effects == []
    code, out, err = run(stand, [*argv, "--revision", "3", "--command-id", "00000000-0000-4000-8000-0000000000aa"])
    assert code == EXIT_OK and srv.effects == [("pause", "review")]
    frame = json.loads(out)
    assert frame["type"] == "parity.result" and frame["mutation"] is True and frame["data"]["revision"] == "4"
    # the same command id replays the stored receipt: no second effect
    code, out, _ = run(stand, [*argv, "--revision", "3", "--command-id", "00000000-0000-4000-8000-0000000000aa"])
    assert code == EXIT_OK and json.loads(out)["data"]["replayed"] is True and srv.effects == [("pause", "review")]
    body = [c for c in mutations(srv) if c[1].endswith("/pause")][1][2]
    assert body["schema_version"] == "0.2" and body["expected_revision"] == "3" and body["payload"] == {"reason": "review"}


def test_confirmation_is_required_for_a_decision_and_nothing_is_sent_without_it(stand):
    _, srv = stand
    argv = ["run", "approvals.decide", "-p", f"approval_id={APPROVAL}", "-p", "decision=approve", "--revision", "1", "--json"]
    code, _, err = run(stand, argv)
    assert code == EXIT_USAGE and "confirmation_required" in err and mutations(srv) == []
    code, _, _ = run(stand, [*argv, "--yes"])
    assert code == EXIT_OK and srv.approval == "approved" and srv.effects == [("approval", "approved")]
    code, _, err = run(stand, [*argv, "--yes"])  # the view is stale now
    assert code == EXIT_CONFLICT and srv.effects == [("approval", "approved")]


def test_wrong_owner_or_unknown_object_is_a_usage_failure_without_effect(stand):
    _, srv = stand
    code, _, err = run(stand, ["run", "approvals.decide", "-p", f"approval_id={OTHER}", "-p", "decision=reject", "--revision", "1", "--yes"])
    assert code == EXIT_USAGE and "not_found" in err and srv.effects == []


def test_expired_session_and_csrf_failure_are_auth_exits_and_change_nothing(stand):
    _, srv = stand
    srv.expire_session = True
    code, _, err = run(stand, ["run", "approvals.list", "--json"])
    assert code == EXIT_AUTH and srv.effects == []
    srv.expire_session = False
    stand2 = (stand[0], ParityServer())
    stand2[1]._session = lambda: {"schema_version": "0.2", "owner_id": "x", "csrf_token": "wrong", "expires_at": "2099-01-01T00:00:00Z"}
    code, _, err = run(stand2, ["run", "limits.set", "-p", "max_steps=100", "-p", "max_tokens=null", "--revision", "1"])
    assert code == EXIT_AUTH and stand2[1].effects == []


def test_limits_accept_explicit_null_but_reject_out_of_range_and_missing_values(stand):
    _, srv = stand
    code, _, _ = run(stand, ["run", "limits.set", "-p", "max_steps=100", "-p", "max_tokens=null", "--revision", "1"])
    assert code == EXIT_OK and srv.limits == {"max_steps": 100, "max_tokens": None}
    for bad in (["-p", "max_steps=5", "-p", "max_tokens=300"], ["-p", "max_steps=100"], ["-p", "max_steps=x", "-p", "max_tokens=300"]):
        assert run(stand, ["run", "limits.set", *bad, "--revision", "2"])[0] == EXIT_USAGE
    assert srv.rev["limits"] == 2


def test_key_enable_uses_the_versioned_body_and_never_prints_a_secret(stand):
    _, srv = stand
    code, out, _ = run(stand, ["run", "credential.enable", "-p", f"credential_id={CRED}", "-p", "manual_enabled=true", "--revision", "1", "--yes", "--json"])
    assert code == EXIT_OK and srv.cred_enabled is True
    assert [c[2] for c in mutations(srv)][0] == {"schema_version": "0.2", "expected_revision": "1", "manual_enabled": True}
    assert "secret" not in out
    assert BY_ID["credentials.list"].mutation is False
    assert not any(p.name == "secret" for a in CATALOG for p in a.params)  # key material is never accepted by the typed surface


def test_copy_delete_needs_the_exact_name_twice_and_a_confirmation(stand):
    _, srv = stand
    argv = ["run", "copies.delete", "-p", "name=old-copy", "-p", "confirm_name=old-copy"]
    assert run(stand, argv)[0] == EXIT_USAGE and srv.effects == []
    assert run(stand, [*argv, "--yes"])[0] == EXIT_OK and srv.effects == [("copy", "old-copy")]
    assert run(stand, ["run", "copies.delete", "-p", "name=../etc", "-p", "confirm_name=../etc", "--yes"])[0] == EXIT_USAGE


def test_worker_action_is_enum_checked_and_accepted_is_reported_as_an_operation(stand):
    _, srv = stand
    assert run(stand, ["run", "node.worker", "-p", f"server_id={NODE}", "-p", "action=rm -rf", "--yes"])[0] == EXIT_USAGE
    code, out, _ = run(stand, ["run", "node.worker", "-p", f"server_id={NODE}", "-p", "action=restart", "--yes", "--json"])
    assert code == EXIT_OK and srv.effects == [("worker", "restart")]
    assert json.loads(out)["data"]["status"] == "accepted"


@pytest.mark.parametrize("argv", [
    ["run", "nope.x"], ["run", "task.get"], ["run", "task.get", "-p", "task_id=../../etc"], ["run", "task.get", "-p", f"task_id={ROOT}", "-p", "x=1"],
    ["run", "task.get", "-p", f"task_id={ROOT}", "-p", f"task_id={ROOT}"], ["run", "task.get", "-p", "bad"],
    ["run", "task.get", "-p", "task_id=00000000-0000-0000-0000-0000000000AB"], ["run", "task.get", "-p", f"task_id={ROOT}", "--revision", "1"],
    ["run", "task.list", "-p", "limit=0"], ["run", "task.list", "-p", "limit=true"], ["run", "usage.get", "-p", "range=forever"],
    ["run", "tool.update", "-p", f"tool_id={CRED}", "-p", "price_per_call_usd=-1", "--revision", "1"],
    ["run", "chat.send", "-p", f"session_id={ROOT}", "-p", "text= "],
])
def test_malformed_input_is_a_usage_error_and_no_request_leaves(stand, argv):
    _, srv = stand
    before = len(srv.calls)
    code, _, _ = run(stand, argv)
    assert code == EXIT_USAGE and all(c[1] == "/api/auth/login" for c in srv.calls[before:])


def test_finance_view_keeps_known_unknown_and_exposure_apart_and_never_invents_zero(stand):
    code, out, _ = run(stand, ["run", "budget.view", "--json"])
    assert code == EXIT_OK
    view = json.loads(out)
    assert view["known_usd"] == "1.25" and view["unknown"]["is_unknown"] is True and view["unknown"]["total_usd"] is None
    assert view["unknown"]["count"] == 2 and view["unknown"]["coverage"] == "partial" and view["exposure_usd"] == "0.75"
    scope = view["scopes"][0]
    assert scope["limit_usd"] == "5" and scope["known_usd"] == "1.25" and scope["exposure_usd"] == "0.75" and scope["remaining_usd"] == "3"
    assert [a["task_id"] for a in view["children"][0]["agents"]] == [ROOT, OTHER]  # root + children
    assert view["attribution"] == {"jev": "not_recorded", "children": "tokens_only", "children_partial": False,
                                   "tokens_window": {"days": 7, "hours": 24}}
    # non-USD credits stay per (service, unit) with their unknown part; they are not folded into USD or into each other
    assert view["credits_by_unit"] == [{"service": "prov-a", "unit": "points", "known_amount": "7", "unknown_count": 0},
                                       {"service": "prov-b", "unit": "credits", "known_amount": "0", "unknown_count": 2}]
    assert view["other_components"] == {"registrations": 1, "captcha_solves": 2, "other_requests": 3, "not_sent_count": 4}
    srv = ParityServer()
    srv.price_unknown = False
    assert json.loads(run(stand, ["run", "budget.view", "--json"], server=srv)[1])["unknown"] == {
        "count": 0, "total_usd": "1.25", "is_unknown": False, "coverage": "complete", "uncertain": view["unknown"]["uncertain"]}


def test_finance_view_marks_children_partial_when_the_server_list_is_cut_at_its_limit(stand):
    _, srv = stand
    srv.extra_agents = [{"task_id": f"{i:032x}", "role": "coder", "depth": 1, "state": "done", "root_id": ROOT, "tokens_in": 1, "tokens_out": 1,
                         "calls": 1} for i in range(48)]  # 48 + the 2 standard rows == the server's TOP_AGENTS (50)
    view = json.loads(run(stand, ["run", "budget.view", "-p", "range=7d", "--json"])[1])
    assert view["attribution"]["children_partial"] is True and len(view["children"][0]["agents"]) == 50
    assert srv.token_queries[-1].endswith("?days=7")  # the token window follows the requested range


def test_finance_view_refuses_revision_and_extra_params_instead_of_ignoring_them(stand):
    _, srv = stand
    for argv in (["--revision", "3"], ["--command-id", OP], ["-p", "bucket=day"]):
        code, _, _ = run(stand, ["run", "budget.view", *argv, "--json"])
        assert code == EXIT_USAGE, argv
    assert not srv.calls or all(c[1].startswith("/api/auth") for c in srv.calls)


def test_finance_view_refuses_an_unknown_range_before_any_request(stand):
    _, srv = stand
    code, _, err = run(stand, ["run", "budget.view", "-p", "range=forever", "--json"])
    assert code == EXIT_USAGE and not [c for c in srv.calls if c[1].startswith("/api/budget")]


def test_task_answer_sends_explicit_nulls_for_the_unused_half_and_refuses_an_empty_answer():
    choice = "00000000-0000-0000-0000-0000000000f1"
    q = "00000000-0000-0000-0000-0000000000f2"
    base = {"task_id": ROOT, "question_id": q}
    only_text = build_request("task.answer", {**base, "text": "да"}, revision="3", command_id=OP).body["payload"]
    assert only_text == {"question_id": q, "choice_id": None, "text": "да"}
    only_choice = build_request("task.answer", {**base, "choice_id": choice}, revision="3", command_id=OP).body["payload"]
    assert only_choice == {"question_id": q, "choice_id": choice, "text": None}
    with pytest.raises(ParityError):
        build_request("task.answer", base, revision="3")


def _sample(action):
    out = {}
    for p in action.params:
        out[p.name] = {"uuid": ROOT, "name": "old-copy", "digest": "a" * 64, "bool": "true", "money": "1.5", "moneynull": "1.5", "json": "[]",
                       "revision": "5"}.get(p.type) or (p.enum[0] if p.type == "enum" else str(max(p.lo, 1)) if p.type in ("int", "intnull") else "текст")
        if p.name == "confirm_name":
            out[p.name] = "old-copy"
        if p.type == "json":
            out[p.name] = {"domains": ["prompts"], "models": [], "scopes": ["paid_global"], "disabled": ["browser"]}[p.name]
    return out


@pytest.mark.parametrize("action", [a for a in CATALOG if a.style != "composite"], ids=lambda a: a.id)
def test_every_catalog_action_reaches_its_exact_route_method_and_body_through_the_real_cli_and_client(stand, action):
    """Wire level for ALL rows: the real CLI + real HttpSwarmdeckClient send exactly the catalog's method/path and a body of the right shape."""
    _, srv = stand
    srv.wire_probe = True
    params = _sample(action)
    argv = ["run", action.id, "--params-json", json.dumps(params), "--json", "--yes"]
    if action.rev == "required":
        argv += ["--revision", "5"]
    code, out, err = run(stand, argv)
    assert code == EXIT_OK, err
    sent = [c for c in srv.calls if c[1] != "/api/auth/login" and not c[1].startswith("/api/auth/session")]
    assert len(sent) == 1
    method, path, body = sent[0]
    assert method == action.method and path.split("?")[0] == build_request(action.id, params, revision="5" if action.rev == "required" else None, confirmed=True).path.split("?")[0]
    if action.style == "command":
        assert set(body) == {"schema_version", "command_id", "expected_revision", "payload"}
        assert body["expected_revision"] == ("5" if action.rev == "required" else None)
    elif action.style == "versioned":
        assert body["schema_version"] == "0.2"
    elif action.style in ("read", "none"):
        assert body in ({}, None)
    assert json.loads(out)["action"] == action.id


def test_budget_limit_and_settle_change_the_server_and_the_view_follows(stand):
    _, srv = stand
    before = json.loads(run(stand, ["run", "budget.view", "--json"])[1])
    assert before["scopes"][0]["limit_usd"] == "5" and before["unknown"]["uncertain"]
    argv = ["run", "budget.set", "-p", "scope=paid_global", "-p", "limit_usd=7.50", "-p", "enabled=true", "--json"]
    assert run(stand, argv)[0] == EXIT_USAGE  # no revision
    assert run(stand, [*argv, "--revision", "1"])[0] == EXIT_USAGE  # no confirmation
    assert run(stand, [*argv, "--revision", "4", "--yes"])[0] == EXIT_CONFLICT and srv.effects == []
    assert run(stand, [*argv, "--revision", "1", "--yes"])[0] == EXIT_OK and srv.effects == [("budget_limit", "7.50")]
    settle = ["run", "budget.settle", "-p", f"operation_id={OP}", "-p", "actual_cost_usd=0.40", "--yes", "--json"]
    assert run(stand, [a for a in settle if a != "--yes"])[0] == EXIT_USAGE  # needs confirmation
    assert run(stand, settle)[0] == EXIT_OK
    assert run(stand, settle)[0] == EXIT_CONFLICT  # nothing uncertain any more
    after = json.loads(run(stand, ["run", "budget.view", "--json"])[1])
    assert after["scopes"][0]["limit_usd"] == "7.50" and after["scopes"][0]["revision"] == "2"
    assert after["known_usd"] == "1.65" and after["unknown"]["uncertain"] == [] and after["scopes"][0]["unsettled_usd"] == "0"
    assert run(stand, ["run", "budget.settle", "-p", f"operation_id={OP}", "-p", "actual_cost_usd=-1", "--yes"])[0] == EXIT_USAGE


def test_finance_view_with_missing_numbers_is_null_not_zero():
    view = finance_view({"scopes": [{"policy": {"scope": "paid_global"}, "known_cost_usd": "1"}]}, {"totals": {}}, {})
    assert view["scopes"][0]["exposure_usd"] is None and view["scopes"][0]["limit_usd"] is None and view["known_usd"] is None


def test_without_owner_section_parity_run_refuses_and_sends_nothing(tmp_path):
    cfg = tmp_path / "plain.toml"
    cfg.write_text(f'[workspace]\nroot = "{tmp_path}"\n[session]\ndir = "{tmp_path / "s"}"\n')
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["parity", "run", "approvals.list", "--config", str(cfg)], stdout=out, stderr=err, stdin=Stdin(""))
    assert code == EXIT_USAGE and "[owner]" in err.getvalue() and out.getvalue() == ""


def test_network_loss_on_a_mutation_is_reported_unknown_and_shows_the_command_id(stand):
    _, srv = stand
    srv.fail_next.append(("/pause", 502, b"bad gateway"))
    code, _, err = run(stand, ["run", "task.pause", "-p", f"task_id={ROOT}", "-p", "reason=x", "--revision", "3"])
    assert code != EXIT_OK and "command_id=" in err and srv.effects == []


def test_unsupported_by_server_maps_to_unavailable(stand):
    _, srv = stand
    srv.fail_next.append(("/api/approvals", 422, wire_error("unsupported_feature")))
    code, _, _ = run(stand, ["run", "approvals.list"])
    assert code == EXIT_UNAVAILABLE


def test_catalog_module_exposes_no_raw_http_entry_point():
    assert not any(name in dir(parity_client) for name in ("raw", "passthrough", "request_path"))
    assert all(a.path.startswith("/api/") and ".." not in a.path for a in CATALOG)


# ---- TLS launcher for the desktop tests (harness-app/tests/parity-*.ts): the same stateful server over a real loopback socket -----
# Usage: python3 -c "import sys; sys.path[:0]=[<harness-app>/scripts, <harness>/tests]; import synthetic_owner; import test_parity_core_cli as t; t.serve_tls(DIR)"
# (importing scripts/synthetic_owner first installs its pytest stub when pytest is absent). SYNTHETIC: not a backend, not a model.

def serve_tls(directory: str) -> None:
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlsplit

    import synthetic_owner

    work = Path(directory)
    work.mkdir(parents=True, exist_ok=True)
    cert, key = synthetic_owner.certificate(work)
    holder = {"server": ParityServer()}

    class Api(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw_in = self.rfile.read(length) if length else None
            status, payload, headers = holder["server"].handle(self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, raw_in)
            raw = b"" if status == 204 else payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _serve

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            srv = holder["server"]
            if urlsplit(self.path).path == "/reset":
                holder["server"] = srv = ParityServer()
                srv.wire_probe = "probe=1" in self.path  # generic stand: any authenticated, CSRF-checked /api route answers 200 and is logged
            out = json.dumps({"synthetic": True, "effects": srv.effects, "rev": srv.rev, "approval": srv.approval, "limits": srv.limits,
                              "known_usd": format(srv.known_usd, "f"), "limit": srv.limit, "copies": srv.copies, "cred_enabled": srv.cred_enabled,
                              "mutations": [[m, p.split("?")[0]] for m, p, _ in srv.calls if m != "GET"],
                              "calls": [[m, p.split("?")[0], b] for m, p, b in srv.calls if not p.startswith("/api/auth")]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    # The packaged GUI run shares its process/thread budget with Electron and the CLI children: a request thread needs little stack and
    # must never outlive its request (a refused thread start once surfaced as a dead owner API in the GUI run).
    threading.stack_size(256 * 1024)
    ThreadingHTTPServer.daemon_threads = True
    api = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    api.socket = context.wrap_socket(api.socket, server_side=True)
    control = ThreadingHTTPServer(("127.0.0.1", 0), Control)
    threading.Thread(target=api.serve_forever, daemon=True).start()
    info = {"synthetic": True, "api": f"https://127.0.0.1:{api.server_address[1]}", "control": f"http://127.0.0.1:{control.server_address[1]}",
            "cert": str(cert), "password": __import__("test_cli_server_wiring").PASSWORD, "root": ROOT, "approval": APPROVAL, "credential": CRED,
            "operation": OP, "node": NODE}
    (work / "owner.json").write_text(json.dumps(info))
    print(json.dumps(info), flush=True)
    control.serve_forever()
