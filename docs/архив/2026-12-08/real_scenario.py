"""Real end-to-end scenario for H-HERMES-ROOMS (file + sqlite + AF_UNIX + threads + asyncio).

Exercises one full room turn using the room-2 implementation only: inbound
authorization, profile routing, signed policy, subagent lifecycle, streamed
delivery, durable delivery obligation, readiness and control-socket liveness.
Writes evidence/h-hermes-rooms-scenario.json and prints a one-line summary.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from hermesrooms.authz import Authorization
from hermesrooms.control import ControlSocket, query_control
from hermesrooms.delivery import DeliveryLedger, compute_obligation_id
from hermesrooms.policy import RoomExecutionPolicy, bind_policy, build_policy, current_policy, reset_policy
from hermesrooms.readiness import collect_readiness
from hermesrooms.routing import match_route, parse_routes
from hermesrooms.session import LifecycleService, SubagentLaunchRequest, SubagentState
from hermesrooms.stream import SendResult, StreamConfig, StreamConsumer

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence" / "h-hermes-rooms-scenario.json"


class Adapter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.count = 0

    async def send(self, chat_id: str, text: str, *, finalize: bool = False, **kwargs: object) -> SendResult:
        self.calls.append(("send", text, finalize))
        self.count += 1
        return SendResult(True, f"msg-{self.count}")

    async def edit(self, chat_id: str, message_id: str, text: str, *, finalize: bool = False, **kwargs: object) -> SendResult:
        self.calls.append(("edit", text, finalize))
        return SendResult(True, message_id)


async def stream_turn(adapter: Adapter) -> tuple[list[tuple[str, str, bool]], bool]:
    consumer = StreamConsumer(adapter, "-100", StreamConfig(cursor="▋"))
    task = asyncio.create_task(consumer.run())
    for delta in ("Analyse", " the", " request"):
        consumer.on_delta(delta)
        await asyncio.sleep(0.01)
    consumer.finish("Analysis complete: 3 findings")
    await task
    return adapter.calls, consumer.delivered_final_matches("Analysis complete: 3 findings") is True


def main() -> dict[str, object]:
    spec_hash = hashlib.sha256((ROOT / "rooms" / "implementer" / "SPEC.md").read_bytes()).hexdigest()
    home = Path(tempfile.mkdtemp(prefix="h-hermes-rooms-scenario-"))
    result: dict[str, object] = {
        "package": "H-HERMES-ROOMS",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "spec_sha256": spec_hash,
        "steps": {},
    }
    steps: dict[str, object] = result["steps"]

    auth = Authorization(allowlists={"telegram": "owner-1"}, group_allowed_chats={"-100"})
    admitted = auth.is_authorized(
        {"platform": "telegram", "chat_id": "-100", "user_id": "owner-1", "chat_type": "group"}
    )
    denied = auth.is_authorized({"platform": "telegram", "chat_id": "-100", "user_id": "stranger"})
    steps["authorization"] = {"admitted": admitted, "denied": denied, "dm_behavior": auth.unauthorized_dm_behavior("telegram")}
    assert admitted is True and denied is False

    routes = parse_routes([{"name": "owner", "platform": "telegram", "profile": "served", "user_id": "owner-1"}])
    route = match_route(routes, "telegram", chat_id="-100", user_id="owner-1")
    assert route is not None and route.profile == "served"
    steps["routing"] = {"profile": route.profile, "specificity": route.specificity}

    mapping = build_policy(target_profile=route.profile, enabled_toolsets=["files", "bot_room"], max_iterations=8)
    policy = RoomExecutionPolicy.from_mapping(mapping)
    token = bind_policy(policy)
    try:
        assert current_policy() is policy
        steps["policy"] = {"digest": policy.policy_digest[:16], "toolsets": list(policy.enabled_toolsets)}
    finally:
        reset_policy(token)

    service = LifecycleService(lambda: {"session_id": "room-1", "provider": "own"})
    handle = service.launch(SubagentLaunchRequest(goal="Summarise the Hermes streaming contract", correlation_id="turn-1"))
    terminal = service.wait(handle, timeout_seconds=5.0)
    delegate = service.result(handle)
    service.shutdown(wait=True)
    assert terminal.completed and delegate.ready and terminal.state is SubagentState.SUCCEEDED
    steps["subagent"] = {"state": terminal.state.value, "result_hash": (delegate.result_hash or "")[:16]}

    adapter = Adapter()
    calls, matches = asyncio.run(stream_turn(adapter))
    assert matches is True and any(final for _method, _text, final in calls)
    steps["streaming"] = {"adapter_calls": len(calls), "final_matches": matches, "last_text": calls[-1][1]}

    ledger = DeliveryLedger(home / "state.db", owner=(424242, 100), alive=lambda pid, stamp: False)
    obligation_id = compute_obligation_id("agent:room-1", "msg-9", calls[-1][1])
    ledger.record(
        obligation_id=obligation_id, session_key="agent:room-1", platform="telegram",
        chat_id="-100", content=calls[-1][1], adapter_profile="served",
    )
    ledger.mark_attempting(obligation_id)
    ledger.mark_delivered(obligation_id)
    state = ledger.state(obligation_id)
    assert state is not None and state["state"] == "delivered"
    steps["delivery"] = {"obligation_id": obligation_id, "state": state["state"], "attempts": state["attempts"]}
    ledger.close()

    with sqlite3.connect(home / "state.db") as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT)")
    readiness = collect_readiness(
        home=home,
        configured_model="own/model",
        runtime_status={"gateway_state": "running", "platforms": {"telegram": {"state": "connected"}}},
    )
    assert readiness["status"] == "ok"
    steps["readiness"] = {"status": readiness["status"], "checks": len(readiness["checks"])}

    async def control() -> dict[str, object] | None:
        server = ControlSocket(home)
        assert await server.start() is True
        try:
            return await asyncio.to_thread(query_control, home, "identify")
        finally:
            await server.stop()

    identified = asyncio.run(control())
    assert identified is not None and identified["alive"] is True
    steps["control_socket"] = {"alive": identified["alive"], "protocol": identified["protocol"]}

    result["verdict"] = "PASS"
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    EVIDENCE.write_text(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    return result


if __name__ == "__main__":
    outcome = main()
    print(
        "SCENARIO PASS steps="
        f"{len(outcome['steps'])} evidence={EVIDENCE} spec_sha256={outcome['spec_sha256'][:16]}"
    )
