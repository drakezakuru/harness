from __future__ import annotations

import io
import json
import sys
import threading
import urllib.request
from pathlib import Path

from sqwidix.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, VerificationConfig, WorkspaceConfig
from sqwidix.cycle_protocol import validate_event
from sqwidix.findings import parse_findings_envelope
from sqwidix.limits import Limits
from sqwidix.loop import Deps
from sqwidix.model import ModelReply
from sqwidix.sidecar import SidecarServer
from sqwidix.verification import compute_allowlist_sha256


def test_real_sidecar_full_cycle_integration_with_fake_model(tmp_path: Path, monkeypatch) -> None:
    """ACC-01: Full duplex sidecar cycle (`plan -> approve -> stage -> ask -> answer -> steer -> write -> finish`)."""

    def _forbid_net(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("network call forbidden during local cycle integration")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_net)

    ws = tmp_path / "ws_int"
    ws.mkdir()
    (ws / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    sdir = tmp_path / "sess_int"
    cfg = Config(
        model=ModelConfig(model="fake-int"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=20, minutes=10),
        artifacts=ArtifactsConfig(ttl_days=1),
    )

    plan_script = [
        ModelReply(text='{"action": "read", "params": {"path": "app.py"}}', input_tokens=10, output_tokens=10),
        ModelReply(text='{"action": "finish", "params": {"summary": "Read-only plan prepared for app.py"}}', input_tokens=10, output_tokens=10),
    ]
    exec_script = [
        ModelReply(text='{"action": "stage_start", "params": {"stage_id": "apply", "title": "Apply fix", "total": 1}}', input_tokens=10, output_tokens=10),
        ModelReply(text='{"action": "ask_user", "params": {"text": "Confirm greeting text?"}}', input_tokens=10, output_tokens=10),
        ModelReply(text='{"action": "write", "params": {"path": "app.py", "content": "def greet():\\n    return \'hello\'\\n"}}', input_tokens=10, output_tokens=10),
        ModelReply(text='{"action": "stage_finish", "params": {"stage_id": "apply", "status": "done", "summary": "Updated app.py"}}', input_tokens=10, output_tokens=10),
        ModelReply(
            text=json.dumps({
                "action": "finish",
                "params": {
                    "summary": "Completed greeting fix",
                    "report": {"verdict": "pass", "summary": "All good", "findings": []},
                },
            }),
            input_tokens=15,
            output_tokens=15,
        ),
    ]
    all_replies = iter(plan_script + exec_script)

    class _IntegrationModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            return next(all_replies)

    out = io.StringIO()
    plan_ready_ev = threading.Event()
    question_ev = threading.Event()
    perm_ev = threading.Event()

    srv = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda c, cmd: Deps(model=_IntegrationModel(), approval_mode="careful"),
    )
    orig_emit = srv._emit_event

    def spy_emit(name: str, payload: dict, **kwargs):
        res = orig_emit(name, payload, **kwargs)
        if name == "plan.ready":
            plan_ready_ev.set()
        elif name == "question":
            question_ev.set()
        elif name == "permission.request":
            perm_ev.set()
        return res

    srv._emit_event = spy_emit  # type: ignore[method-assign]
    srv._emit_ready()

    srv.handle_command(
        json.dumps(
            {
                "v": 1,
                "id": "start-int",
                "cmd": "start",
                "cycle": "c-int-1",
                "session": "sess-int-1",
                "goal": "End to end integration verification",
                "role": "lead",
                "permission": "ask",
                "workspace": str(ws),
                "plan_before_edit": True,
                "deadline": {"kind": "minutes", "minutes": 10},
                "network": "denied",
                "usage_tracked": True,
            }
        )
    )

    assert plan_ready_ev.wait(timeout=5.0)
    srv.handle_command(json.dumps({"v": 1, "id": "steer-int", "cmd": "steer", "request_id": "req-1", "kind": "note", "text": "Keep concise"}))
    plan = next(frame for frame in map(json.loads, out.getvalue().splitlines()) if frame.get("event") == "plan.ready")
    srv.handle_command(json.dumps({"v": 1, "id": "plan-ok", "cmd": "plan.approve", "plan_id": plan["plan_id"], "decision": "approve"}))

    assert question_ev.wait(timeout=5.0)
    assert srv._question_store is not None
    qid = srv._question_store.pending()[0].question_id
    srv.handle_command(json.dumps({"v": 1, "id": "ans-int", "cmd": "answer", "question_id": qid, "text": "Use hello"}))

    assert perm_ev.wait(timeout=5.0)
    assert srv._pending_permission is not None
    pid = srv._pending_permission["permission_id"]
    srv.handle_command(json.dumps({"v": 1, "id": "perm-int", "cmd": "permission", "permission_id": pid, "decision": "allow_once"}))

    assert srv._worker is not None
    srv._worker.join(timeout=5.0)
    srv.handle_command(json.dumps({"v": 1, "id": "shut-int", "cmd": "shutdown"}))

    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    events = [f for f in frames if "event" in f]
    for ev in events:
        validate_event(ev)

    names = [e["event"] for e in events]
    assert "ready" in names
    assert "plan.ready" in names
    assert "stage.started" in names
    assert "question" in names
    assert "permission.request" in names
    assert "stage.finished" in names
    assert "finished" in names

    fin = [e for e in events if e["event"] == "finished"][-1]
    assert fin["stop_reason"] == "finish"
    assert fin["partial"] is False
    assert (ws / "app.py").read_text(encoding="utf-8") == "def greet():\n    return 'hello'\n"
    env = parse_findings_envelope({"verdict": "pass", "summary": fin["summary"], "findings": []})
    assert env.verdict == "pass"


def test_sidecar_review_triage_and_trusted_verification_before_terminal(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "note.txt"
    target.write_text("plain fixture text\n", encoding="utf-8")
    checks = {"fixture": (str(Path(sys.executable).resolve()), "-I", "-c",
                          "import sys; sys.stdout.write('first ' + 'x'*150_000 + ' checked')")}
    cfg = Config(workspace=WorkspaceConfig(root=str(workspace)), session=SessionConfig(dir=str(tmp_path / "state")),
                 verification=VerificationConfig(checks), limits=Limits(steps=10, minutes=2))
    calls = iter([
        {"action": "finish", "params": {"summary": "Implementation finished"}},
        {"verdict": "fail", "summary": "Review the fixture wording", "findings": [
            {"finding_id": "f-fixture", "severity": "low", "title": "Wording", "reason": "Needs owner review",
             "file": "note.txt", "line_start": 1, "line_end": 1},
        ]},
    ])

    class Model:
        def check(self):
            return True

        def complete(self, messages):
            return ModelReply(text=json.dumps(next(calls)), input_tokens=1, output_tokens=1)

    out = io.StringIO()
    waiting = threading.Event()
    srv = SidecarServer(cfg, stdout=out, stderr=io.StringIO(), deps_factory=lambda _cfg, _cmd: Deps(model=Model()))
    emit = srv._emit_event

    def observe(event, payload, **kwargs):
        data = emit(event, payload, **kwargs)
        if event == "findings" and payload.get("awaiting_triage"):
            waiting.set()
        return data

    srv._emit_event = observe  # type: ignore[method-assign]

    def command(identifier, cmd, **params):
        srv.handle_command(json.dumps({"v": 1, "id": identifier, "cmd": cmd, **params}))

    command("review-start", "start", cycle="review-int", session="review-int", workspace=str(workspace),
            goal="Review the local wording fixture", permission="full", role="lead", network="denied",
            deadline={"kind": "minutes", "minutes": 1}, verification_policy={
                "allowlist_sha256": compute_allowlist_sha256(checks), "review": True, "triage_timeout_s": 4,
            })
    assert waiting.wait(5), out.getvalue()
    assert srv.state == "waiting_review"
    command("review-dismiss", "findings.triage", finding_id="f-fixture", action="dismiss", reason="Fixture accepted")
    assert srv._worker is not None
    srv._worker.join(timeout=5)
    assert not srv._worker.is_alive()
    frames = [json.loads(line) for line in out.getvalue().splitlines()]
    events = [validate_event(frame) for frame in frames if "event" in frame]
    review_updates = [event for event in events if event["event"] == "findings"]
    assert review_updates[0]["findings"][0]["verified_location"] is True
    assert review_updates[0]["awaiting_triage"] and not review_updates[-1]["awaiting_triage"]
    assert review_updates[-1]["findings"][0]["status"] == "dismissed"
    reply = next(frame for frame in frames if frame.get("id") == "review-dismiss")
    assert reply["ok"] and reply["result"]["status"] == "dismissed"
    terminal = next(event for event in events if event["event"] == "finished")
    assert [(item["check_id"], item["status"]) for item in terminal["evidence"]] == [("fixture", "pass")]
    artifact_id = terminal["evidence"][0]["artifact_id"]
    assert Path(artifact_id).name == artifact_id and artifact_id.startswith("verify-")
    artifact, = tmp_path.rglob(artifact_id)
    log = artifact.read_text()
    assert "first " in log and log.endswith(" checked") and "150014 bytes" in log
    assert "150014 bytes" not in out.getvalue()
    assert terminal["partial"] and terminal["stop_reason"] == "verification_failed"
    assert target.read_text(encoding="utf-8") == "plain fixture text\n"
