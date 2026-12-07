from __future__ import annotations

import io
import json
import threading
from pathlib import Path

from sqwidix.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, WorkspaceConfig
from sqwidix.limits import Limits
from sqwidix.loop import Deps
from sqwidix.model import ModelReply
from sqwidix.questions import QuestionStore
from sqwidix.sidecar import SidecarServer


def test_questions_jsonl_fifo_queue_persists_across_reload(tmp_path: Path) -> None:
    sdir = tmp_path / "qstore"
    store = QuestionStore(sdir)
    q1 = store.ask(text="First question", step=1, branch="main")
    q2 = store.ask(text="Second question", step=2, branch="main")
    assert [q.question_id for q in store.pending()] == [q1.question_id, q2.question_id]

    store.answer(q1.question_id, text="First answer")
    reloaded = QuestionStore(sdir)
    assert [q.question_id for q in reloaded.pending()] == [q2.question_id]
    assert reloaded.head() is not None and reloaded.head().question_id == q2.question_id


def test_sidecar_waiting_user_non_terminal_resumes_on_answer(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sdir = tmp_path / "sess"
    cfg = Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=10, minutes=5),
        artifacts=ArtifactsConfig(ttl_days=1),
    )

    replies = [
        ModelReply(text='{"action": "ask_user", "params": {"text": "Continue with SQLite?"}}', input_tokens=5, output_tokens=5),
        ModelReply(text='{"action": "finish", "params": {"summary": "done with user choice"}}', input_tokens=5, output_tokens=5),
    ]

    class _AskModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            return replies.pop(0)

    out = io.StringIO()
    asked_event = threading.Event()
    srv = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda c, cmd: Deps(model=_AskModel(), approval_mode="careful"),
    )

    orig_emit = srv._emit_event

    def spy_emit(name: str, payload: dict, **kwargs):
        res = orig_emit(name, payload, **kwargs)
        if name == "question":
            asked_event.set()
        return res

    srv._emit_event = spy_emit  # type: ignore[method-assign]

    srv.handle_command(
        json.dumps(
            {
                "v": 1,
                "id": "cmd-ask",
                "cmd": "start",
                "cycle": "c-ask",
                "goal": "Ask user safely",
                "role": "lead",
                "permission": "ask",
                "workspace": str(ws),
                "deadline": {"kind": "minutes", "minutes": 5},
                "network": "denied",
                "usage_tracked": True,
            }
        )
    )
    assert asked_event.wait(timeout=3.0)
    assert srv.state == "waiting_user"

    srv.handle_command(json.dumps({"v": 1, "id": "cmd-st", "cmd": "status"}))
    frames_mid = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    status_resp = [f for f in frames_mid if f.get("cmd") == "status" and f.get("ok")][-1]
    pq = status_resp["result"]["pending_questions"]
    assert len(pq) == 1

    srv.handle_command(
        json.dumps(
            {
                "v": 1,
                "id": "cmd-ans",
                "cmd": "answer",
                "question_id": pq[0]["question_id"],
                "text": "Yes, use SQLite",
            }
        )
    )
    assert srv._worker is not None
    srv._worker.join(timeout=5.0)
    assert srv.exit_code == 0
    assert srv.state == "completed"
