"""AC-12..AC-16: daemon pool, prompt policy, delivery ledger, authz, routing and readiness."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextvars import ContextVar

import pytest

from hermesrooms.authz import Authorization, BotLoopGuard, coerce_allow_set
from hermesrooms.delivery import (
    FLOOD_MARKER,
    DeliveryLedger,
    compute_obligation_id,
    is_flood_error,
    retry_not_before,
)
from hermesrooms.policy import (
    RoomExecutionPolicy,
    RoomExecutionPolicyError,
    bind_policy,
    build_policy,
    current_policy,
    reset_policy,
)
from hermesrooms.readiness import collect_readiness
from hermesrooms.routing import match_route, parse_routes
from hermesrooms.tools import DaemonPool

SCOPE = ContextVar("scope", default="unset")


def test_ac12_daemon_pool_context_and_concurrency() -> None:
    token = SCOPE.set("caller-scope")
    try:
        pool = DaemonPool(max_workers=2)
        assert all(thread.daemon for thread in pool.threads)
        assert SCOPE.get() == "caller-scope"
        assert pool.submit(lambda: SCOPE.get()).result(timeout=3.0) == "caller-scope"
        SCOPE.set("changed-scope")
        assert pool.submit(lambda: SCOPE.get()).result(timeout=3.0) == "changed-scope"

        release = threading.Event()
        active = 0
        peak = 0
        guard = threading.Lock()

        def slow():
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            release.wait(timeout=5.0)
            with guard:
                active -= 1
            return True

        futures = [pool.submit(slow) for _ in range(4)]
        release.wait(timeout=1.0)
        assert peak == 2
        release.set()
        assert all(future.result(timeout=3.0) for future in futures)
        pool.shutdown(wait=True)
    finally:
        SCOPE.reset(token)


def test_ac13_signed_execution_policy_and_context_bind() -> None:
    mapping = build_policy(
        target_profile="served",
        enabled_toolsets=["files", "browser"],
        approval_mode="smart",
        max_iterations=5,
    )
    policy = RoomExecutionPolicy.from_mapping(mapping)
    assert policy.enabled_toolsets == ("bot_room", "browser", "files")
    assert policy.approval_mode == "smart"

    for corrupt in (
        {**mapping, "max_iterations": 6},
        {**mapping, "enabled_toolsets": ["files"]},
        {**mapping, "version": 2},
        {**mapping, "approval_mode": "yolo"},
    ):
        with pytest.raises(RoomExecutionPolicyError):
            RoomExecutionPolicy.from_mapping(corrupt)

    assert current_policy() is None
    token = bind_policy(policy)
    assert current_policy() is policy
    reset_policy(token)
    assert current_policy() is None


def test_ac14_delivery_ledger_states_retry_and_owner_sweep() -> None:
    clock = [1000.0]
    ledger = DeliveryLedger(":memory:", clock=lambda: clock[0], owner=(111, 100), alive=lambda pid, stamp: pid == 111)
    obligation_id = "abc123"
    assert compute_obligation_id("s", "m", "hi") == compute_obligation_id("s", "m", "hi")
    ledger.record(
        obligation_id=obligation_id, session_key="agent:s", platform="telegram",
        chat_id="42", content="hi", adapter_profile="primary",
    )
    assert ledger.state(obligation_id)["state"] == "pending"
    ledger.mark_attempting(obligation_id)
    assert ledger.state(obligation_id)["state"] == "attempting"
    ledger.mark_failed(obligation_id, "flood_control:30")
    assert ledger.state(obligation_id)["state"] == "failed"

    assert is_flood_error("Flood control exceeded. Retry in 185 seconds") is True
    assert retry_not_before(1000.0, "flood_control:30", 0) == 1030.0
    assert retry_not_before(1000.0, "chat_not_found", 0) is None
    assert retry_not_before(1000.0, "boom", 2) is None
    assert retry_not_before(1000.0, "boom", 0) == 1030.0

    live = ledger.sweep_recoverable(now=1200.0, alive=lambda pid, stamp: True)
    assert live == []
    claimed = ledger.sweep_recoverable(now=1200.0, alive=lambda pid, stamp: False)
    assert len(claimed) == 1
    assert claimed[0]["needs_marker"] is True
    assert claimed[0]["marker"] == FLOOD_MARKER
    assert ledger.state(obligation_id)["state"] == "attempting"

    assert ledger.release_runtime_claim(obligation_id, "send_path_degraded") is True
    assert ledger.state(obligation_id)["state"] == "failed"
    assert ledger.pending_retries(now=1000.0) == []
    ledger.mark_delivered(obligation_id)
    assert ledger.state(obligation_id)["state"] == "delivered"
    ledger.close()


def test_ac15_authorization_default_deny_wildcard_and_bot_loop_guard() -> None:
    auth = Authorization(
        allowlists={"telegram": "123", "GATEWAY_ALLOWED_USERS": "456"},
        group_allowed_chats=["-100"],
    )
    assert auth.is_authorized({"platform": "telegram", "user_id": "123"}) is True
    assert auth.is_authorized({"platform": "telegram", "user_id": "999"}) is False
    assert auth.is_authorized({"platform": "telegram", "chat_type": "group", "chat_id": "-100"}) is True
    assert auth.unauthorized_dm_behavior("telegram") == "ignore"
    assert coerce_allow_set('["a", "b"]') == {"a", "b"}
    assert coerce_allow_set("a,b") == {"a", "b"}

    open_auth = Authorization()
    assert open_auth.is_authorized({"platform": "telegram", "user_id": "anyone"}) is False
    assert open_auth.unauthorized_dm_behavior("telegram") == "pair"
    assert open_auth.unauthorized_dm_behavior("email") == "ignore"

    guarded = Authorization(
        allowlists={"telegram": "*"},
        bot_guard=BotLoopGuard(budget=1, cooldown_seconds=60.0, clock=lambda: 0.0),
    )
    bot_source = {"platform": "telegram", "user_id": "bot", "chat_id": "c", "is_bot": True}
    assert guarded.is_authorized(bot_source) is True
    assert guarded.is_authorized(bot_source) is False


def test_ac16_profile_routing_specificity_and_readiness(tmp_path) -> None:
    routes = parse_routes(
        [
            {"name": "chat", "platform": "telegram", "profile": "p1", "chat_id": "42"},
            {"name": "user", "platform": "telegram", "profile": "p2", "user_id": "7"},
            {"name": "bot-only", "platform": "telegram", "profile": "p3", "bot_profile": "secondary"},
        ]
    )
    best = match_route(routes, "telegram", chat_id="42", user_id="7")
    assert best is not None and best.profile == "p2"
    chat_route = match_route(routes, "telegram", chat_id="42", user_id="8")
    assert chat_route is not None and chat_route.profile == "p1"
    assert match_route(routes, "telegram", chat_id="42", user_id="2", adapter_profile="default") is chat_route
    assert match_route(routes, "telegram", chat_id="99", user_id="9", adapter_profile="default") is None

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"gateway": {}}), encoding="utf-8")
    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("CREATE TABLE sessions (id TEXT)")
    runtime = {"gateway_state": "running", "platforms": {"telegram": {"state": "connected"}}}
    report = collect_readiness(home=home, configured_model="own/model", runtime_status=runtime)
    assert report["status"] == "ok"
    assert report["checks"]["gateway"]["connected_platforms"] == 1
    assert str(home) not in json.dumps(report)
    degraded = collect_readiness(home=home, configured_model="", runtime_status=runtime)
    assert degraded["status"] == "degraded"
