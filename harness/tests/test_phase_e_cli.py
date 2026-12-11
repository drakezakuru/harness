"""Phase E (0.1.4.0): headless single-JSON, ephemeral runs, config dump, help and ask_user."""

from __future__ import annotations

import io
import json
import socket
import threading
import time
import tomllib
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_deps
from sqwidix.actions import ProtocolError, validate
from sqwidix.cli import EXIT_USAGE, main
from sqwidix.cli_parser import INTERNAL_COMMANDS, _build_parser
from sqwidix.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, WorkspaceConfig, parse as parse_config
from sqwidix.config_dump import REDACTED, dump_json, dump_toml, redact_config
from sqwidix.cycle_protocol import ProtocolValidationError, validate_event
from sqwidix.limits import Limits
from sqwidix.loop import AgentLoop, Deps
from sqwidix.model import ModelReply
from sqwidix.questions import QuestionError, QuestionStore
from sqwidix.session import MemorySession
from sqwidix.sidecar import SidecarServer
from sqwidix.tui import render_question_block


def write_cfg(tmp_path: Path, extra: str = "") -> str:
    path = tmp_path / "config.toml"
    path.write_text(
        f'[workspace]\nroot = "{tmp_path}/work"\n[session]\ndir = "{tmp_path}/sessions"\n{extra}',
        encoding="utf-8",
    )
    return str(path)


def run_cli(tmp_path: Path, script: list, *args: str, config: str | None = None) -> tuple[int, str, str]:
    deps, _ = make_deps(FakeModel(script), FakeBridge())
    out, err = io.StringIO(), io.StringIO()
    code = main(["run", "--offline", "--mode", "ultra", "--config", config or write_cfg(tmp_path), *args],
                deps, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


# --- S132-09: run --output-format json ------------------------------------------------


def test_output_format_json_emits_one_final_object(tmp_path: Path) -> None:
    deps, _ = make_deps(FakeModel([act("finish", summary="готово", assumptions=["допущение"])],
                                 tokens=(3, 4)), FakeBridge())
    out, err = io.StringIO(), io.StringIO()
    code = main(["run", "--offline", "--mode", "ultra", "--config", write_cfg(tmp_path),
                 "задача", "--output-format", "json"], deps, stdout=out, stderr=err)
    assert code == 0, err.getvalue()
    lines = [line for line in out.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert set(payload) == {"session_id", "response", "stats", "error", "warnings"}
    assert payload["response"] == "готово"
    assert payload["session_id"]
    assert payload["stats"]["steps"] == 1
    assert payload["stats"]["tokens_in"] == 3 and payload["stats"]["tokens_out"] == 4
    assert isinstance(payload["stats"]["duration_s"], float)
    assert payload["error"] is None
    assert payload["warnings"] == ["допущение"]
    # Diagnostics still go to stderr, stdout stays a single parseable object.
    assert "finish" in err.getvalue()


def test_output_format_json_reports_usage_error_as_object(tmp_path: Path) -> None:
    code, out, err = run_cli(tmp_path, [], "--output-format", "json")
    assert code == EXIT_USAGE
    assert "задача" in err
    payload = json.loads(out)
    assert payload["session_id"] == "" and payload["response"] == ""
    assert payload["error"]["type"] == "invalid_prompt"
    assert payload["error"]["code"] == EXIT_USAGE
    assert payload["warnings"] == []


def test_json_flag_still_means_jsonl(tmp_path: Path) -> None:
    code, out, err = run_cli(tmp_path, [act("finish", summary="jsonl")], "t", "--json")
    assert code == 0, err
    frames = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert [frame["type"] for frame in frames][:2] == ["thread.started", "turn.started"]
    assert frames[-1]["type"] == "turn.completed"
    assert "response" not in frames[-1]


def test_output_format_jsonl_matches_json_flag(tmp_path: Path) -> None:
    code, out, err = run_cli(tmp_path, [act("finish", summary="jsonl")], "t", "--output-format", "jsonl")
    assert code == 0, err
    frames = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert frames[-1]["type"] == "turn.completed"


def test_json_and_output_format_json_conflict(tmp_path: Path) -> None:
    code, out, err = run_cli(tmp_path, [act("finish", summary="x")], "t", "--json", "--output-format", "json")
    assert code == EXIT_USAGE
    assert "--json" in err and "--output-format" in err
    assert out == ""


# --- S132-10: run --ephemeral ---------------------------------------------------------


def test_ephemeral_writes_no_session_files(tmp_path: Path) -> None:
    code, out, err = run_cli(tmp_path, [act("finish", summary="эфемерно")], "t",
                             "--ephemeral", "--output-format", "json")
    assert code == 0, err
    payload = json.loads(out)
    assert payload["session_id"].startswith("eph-")
    assert payload["response"] == "эфемерно"
    assert not (tmp_path / "sessions").exists(), list((tmp_path / "sessions").rglob("*"))


def test_ephemeral_handoff_answers_code_2(tmp_path: Path) -> None:
    cfg = write_cfg(tmp_path)
    code, out, err = run_cli(tmp_path, [act("finish", summary="эфемерно")], "t",
                             "--ephemeral", "--output-format", "json", config=cfg)
    assert code == 0, err
    session_id = json.loads(out)["session_id"]
    out2, err2 = io.StringIO(), io.StringIO()
    handoff = main(["handoff", session_id, "--config", cfg], None, stdout=out2, stderr=err2)
    assert handoff == 2
    assert "эфемерная" in err2.getvalue()
    assert not (tmp_path / "sessions").exists()


def test_ephemeral_rejects_resume(tmp_path: Path) -> None:
    code, out, err = run_cli(tmp_path, [], "--ephemeral", "--resume", "old", "--output-format", "json")
    assert code == EXIT_USAGE
    assert "эфемерная" in err
    payload = json.loads(out)
    assert payload["error"]["type"] == "ephemeral_resume"


def test_memory_session_keeps_artifacts_out_of_the_session_dir(tmp_path: Path) -> None:
    session = MemorySession(tmp_path / "sessions", "eph-test").create()
    artifact = session.save_artifact("output", "large output")
    assert artifact.is_file() and artifact.read_text(encoding="utf-8") == "large output"
    assert not (tmp_path / "sessions").exists()
    assert session.jev_log_path is None
    assert session.read_checkpoint() == {}


# --- S138-11: config dump -------------------------------------------------------------


def test_config_dump_default_toml_parses(tmp_path: Path) -> None:
    out = io.StringIO()
    code = main(["config", "dump", "--default"], None, stdout=out, stderr=io.StringIO())
    assert code == 0
    text = out.getvalue()
    assert "secrets redacted" in text
    parsed = tomllib.loads(text)
    assert parsed["model"]["model"] == "local"
    assert parsed["limits"]["max_depth"] == 3


def test_config_dump_json_is_effective_and_keeps_paths(tmp_path: Path) -> None:
    cfg = write_cfg(tmp_path, extra='[model]\nmodel = "effective"\nkey_file = "/etc/sqwidix/model.env"\n')
    out = io.StringIO()
    code = main(["config", "dump", "--config", cfg, "--json"], None, stdout=out, stderr=io.StringIO())
    assert code == 0
    payload = json.loads(out.getvalue())
    assert payload["model"]["model"] == "effective"
    # A path is not a secret: it is what the owner verifies.
    assert payload["model"]["key_file"] == "/etc/sqwidix/model.env"


def test_config_dump_redacts_secret_keys() -> None:
    data = {"model": {"token": "abc", "api_key": "k", "key_file": "/tmp/key", "password_file": "/tmp/pw"},
            "owner": {"client_secret": "s", "api_base": "https://owner.invalid"}}
    clean = redact_config(data)
    assert clean["model"]["token"] == REDACTED
    assert clean["model"]["api_key"] == REDACTED
    assert clean["owner"]["client_secret"] == REDACTED
    assert clean["model"]["key_file"] == "/tmp/key"
    assert clean["model"]["password_file"] == "/tmp/pw"
    assert clean["owner"]["api_base"] == "https://owner.invalid"


def test_config_dump_keeps_numeric_token_budgets_and_stays_parseable() -> None:
    """*_tokens with a numeric/off value is a budget, not a credential.

    Redacting it made the dump fail the strict loader (found while merging Phase C):
    `max_output_tokens` and `skills.context_budget_tokens` must survive verbatim.
    """
    data = {"model": {"max_output_tokens": 32768, "max_output_tokens_off": "off"},
            "skills": {"context_budget_tokens": 1500}}
    clean = redact_config(data)
    assert clean["model"]["max_output_tokens"] == 32768
    assert clean["model"]["max_output_tokens_off"] == "off"
    assert clean["skills"]["context_budget_tokens"] == 1500
    cfg = parse_config({"model": {"max_output_tokens": 32768}, "skills": {"context_budget_tokens": 1500}})
    roundtrip = parse_config(json.loads(dump_json(cfg)))
    assert roundtrip.model.max_output_tokens == 32768
    assert roundtrip.skills.context_budget_tokens == 1500
    # A20: [limits].tokens is rejected on input — the dump must not emit it.
    assert "tokens" not in dump_json(cfg).split('"limits"', 1)[1].split("}", 1)[0]


def test_config_dump_unknown_key_still_fails_startup(tmp_path: Path) -> None:
    cfg = write_cfg(tmp_path, extra='[model]\nunknown_key = 1\n')
    out, err = io.StringIO(), io.StringIO()
    code = main(["config", "dump", "--config", cfg], None, stdout=out, stderr=err)
    assert code == EXIT_USAGE
    assert "неизвестные ключи" in err.getvalue()
    assert out.getvalue() == ""


def test_config_dump_does_not_touch_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("config dump must stay offline")

    monkeypatch.setattr(socket, "socket", forbidden)
    out = io.StringIO()
    assert main(["config", "dump", "--default"], None, stdout=out, stderr=io.StringIO()) == 0
    assert json.loads(dump_json())["model"]["model"] == "local"
    assert "model" in dump_toml()


def test_dump_default_config_top_level_flag() -> None:
    out = io.StringIO()
    code = main(["--dump-default-config", "--format", "json"], None, stdout=out, stderr=io.StringIO())
    assert code == 0
    assert json.loads(out.getvalue())["model"]["model"] == "local"


# --- S137-27: grouped help ------------------------------------------------------------


def test_help_shows_user_commands_and_hides_internal_ones(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    text = capsys.readouterr().out
    user_part, internal_part = text.split("внутренние команды", 1)
    for name in ("run", "chat", "sessions", "config", "doctor"):
        assert name in user_part
    for name in ("cycle", "sidecar", "parity", "desktop-workspace", "desktop-resources", "execution-policy"):
        assert name not in user_part
        assert name in internal_part


def test_internal_commands_still_parse_and_run() -> None:
    parser = _build_parser()
    assert parser.parse_args(["cycle", "ls"]).cmd == "cycle"
    assert parser.parse_args(["sidecar", "--json"]).cmd == "sidecar"
    assert parser.parse_args(["parity", "list"]).cmd == "parity"
    assert parser.parse_args(["desktop-resources", "show"]).cmd == "desktop-resources"
    assert {name for name, _ in INTERNAL_COMMANDS} >= {"cycle", "diagnostics", "sidecar", "parity"}


# --- S133-08 / S139-01: structured ask_user -------------------------------------------


def structured_questions(count: int = 2) -> list[dict]:
    return [
        {
            "text": f"Вопрос {index}",
            "header": f"h{index}"[:24],
            "options": [
                {"id": "yes", "label": "Да", "preview": "```\nok\n```", "notes": "заметка"},
                {"id": "no", "label": "Нет"},
            ],
            "multiple": index % 2 == 0,
            "custom": True,
            "background": True,
        }
        for index in range(count)
    ]


def test_ask_user_accepts_six_structured_questions() -> None:
    action = validate("ask_user", {"questions": structured_questions(6)})
    assert len(action.params["questions"]) == 6
    with pytest.raises(ProtocolError, match="1..6"):
        validate("ask_user", {"questions": structured_questions(7)})


def test_ask_user_requires_exactly_text_or_questions() -> None:
    with pytest.raises(ProtocolError, match="ровно один"):
        validate("ask_user", {})
    with pytest.raises(ProtocolError, match="ровно один"):
        validate("ask_user", {"text": "a", "questions": structured_questions(1)})


def test_ask_user_options_carry_preview_and_notes() -> None:
    action = validate("ask_user", {
        "text": "Формат?",
        "header": "format",
        "multiple": True,
        "custom": False,
        "options": [
            {"id": "json", "label": "JSON", "preview": '{"a": 1}', "notes": "машинный"},
            {"id": "yaml", "label": "YAML"},
        ],
        "notes": "для скрипта",
    })
    assert action.params["options"][0]["preview"] == '{"a": 1}'
    assert action.params["options"][0]["notes"] == "машинный"


def test_ask_user_rejects_unknown_option_fields() -> None:
    with pytest.raises(ProtocolError):
        validate("ask_user", {"text": "x", "options": [{"id": "a", "label": "A", "evil": "x"},
                                                       {"id": "b", "label": "B"}]})


def test_question_store_batch_multiple_and_custom(tmp_path: Path) -> None:
    store = QuestionStore(tmp_path / "q")
    q = store.ask(
        text="Выберите",
        step=1,
        options=[{"id": "a", "label": "A", "preview": "p", "notes": "n"},
                 {"id": "b", "label": "B"}, {"id": "c", "label": "C"}],
        multiple=True,
        custom=False,
        notes="owner note",
    )
    with pytest.raises(QuestionError, match="custom"):
        store.answer(q.question_id, text="свободный")
    answered = store.answer(q.question_id, option_id="a,c")
    assert answered.answer_option_id == "a,c"

    batch = store.ask(text="batch", step=2, questions=structured_questions(2), background=True)
    assert batch.background is True and len(batch.questions) == 2
    reloaded = QuestionStore(tmp_path / "q")
    saved = reloaded.get(batch.question_id)
    assert saved is not None
    assert saved.questions[0]["options"][0]["preview"] == "```\nok\n```"
    assert saved.questions[0]["header"] == "h0"


def test_background_ask_user_does_not_block_the_run(tmp_path: Path) -> None:
    script = [
        act("ask_user", questions=structured_questions(2)),
        act("finish", summary="продолжил"),
    ]
    code, out, err = run_cli(tmp_path, script, "t", "--output-format", "json")
    assert code == 0, err
    payload = json.loads(out)
    assert payload["response"] == "продолжил"
    assert payload["stats"]["steps"] == 2
    session_dir = next((tmp_path / "sessions").iterdir())
    rows = [json.loads(line) for line in (session_dir / "questions.jsonl").read_text().splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["background"] is True and len(rows[0]["questions"]) == 2
    assert rows[0]["questions"][0]["header"] == "h0"


def test_background_answers_are_delivered_after_answer(tmp_path: Path) -> None:
    store = QuestionStore(tmp_path / "q")
    question = store.ask(text="Продолжать?", step=1, background=True)
    store.answer(question.question_id, text="да")

    class FakeLoop:
        def __init__(self) -> None:
            self._question_store = store
            self._background_answered: list[str] = []
            self.observed: list[str] = []
            self.checkpoints = 0

        def _observe(self, text: str) -> None:
            self.observed.append(text)

        def _checkpoint(self) -> None:
            self.checkpoints += 1

    loop = FakeLoop()
    AgentLoop._deliver_background_answers(loop)  # type: ignore[arg-type]
    assert "да" in loop.observed[0]
    assert loop.checkpoints == 1
    AgentLoop._deliver_background_answers(loop)  # type: ignore[arg-type]
    assert len(loop.observed) == 1  # idempotent: no duplicate observation


def test_sidecar_accepts_background_answer_while_running(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(tmp_path / "sess")),
        limits=Limits(steps=10, minutes=5),
        artifacts=ArtifactsConfig(ttl_days=1),
    )
    answered = threading.Event()
    final_messages: list[list[dict[str, str]]] = []

    class BackgroundModel:
        def __init__(self) -> None:
            self.calls = 0

        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            self.calls += 1
            if self.calls == 1:
                return ModelReply(
                    text=json.dumps({"action": "ask_user", "params": {
                        "text": "Продолжать?",
                        "background": True,
                    }}, ensure_ascii=False),
                    input_tokens=1, output_tokens=1,
                )
            if self.calls == 2:
                assert answered.wait(timeout=3.0)
                return ModelReply(text=json.dumps({"action": "read", "params": {"path": "README"}}),
                                  input_tokens=1, output_tokens=1)
            final_messages.append([dict(item) for item in messages])
            return ModelReply(text=json.dumps({"action": "finish", "params": {"summary": "готово"}}),
                              input_tokens=1, output_tokens=1)

    out = io.StringIO()
    srv = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(model=BackgroundModel(), approval_mode="careful"),
    )
    srv.handle_command(json.dumps({
        "v": 1, "id": "cmd-bg", "cmd": "start", "cycle": "c-bg", "goal": "background question",
        "role": "lead", "permission": "ask", "workspace": str(ws),
        "deadline": {"kind": "minutes", "minutes": 5}, "network": "denied", "usage_tracked": True,
    }))
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        store = srv._question_store
        if store is not None and store.pending():
            break
        time.sleep(0.02)
    else:
        pytest.fail("background question was not queued")
    srv.handle_command(json.dumps({"v": 1, "id": "cmd-status", "cmd": "status"}))
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    status = [frame for frame in frames if frame.get("cmd") == "status" and frame.get("ok")][-1]
    pending = status["result"]["pending_questions"]
    assert len(pending) == 1 and pending[0]["background"] is True
    srv.handle_command(json.dumps({
        "v": 1, "id": "cmd-ans", "cmd": "answer", "question_id": pending[0]["question_id"],
        "text": "да, продолжай",
    }))
    answered.set()
    assert srv._worker is not None
    srv._worker.join(timeout=5.0)
    assert srv.state == "completed"
    assert final_messages and "да, продолжай" in json.dumps(final_messages[0], ensure_ascii=False)


def test_question_event_accepts_preview_and_structured_payload() -> None:
    event = {
        "v": 1, "event": "question", "event_id": "e1", "seq": 1, "cycle": "c", "ts": "2026-12-11T00:00:00Z",
        "agent": "root", "question_id": "q1", "text": "Выберите",
        "options": [{"id": "a", "label": "A", "preview": "p", "notes": "n"}, {"id": "b", "label": "B"}],
        "header": "h", "multiple": True, "custom": True, "background": False, "notes": "n", "questions": [],
    }
    assert validate_event(event)["header"] == "h"

    structured = {**event, "options": [], "questions": structured_questions(2)}
    validate_event(structured)
    bad = {**event, "options": [{"id": "a", "label": "A", "evil": "x"}]}
    with pytest.raises(ProtocolValidationError):
        validate_event(bad)


# --- TUI preview side by side ----------------------------------------------------------


def test_render_question_preview_side_by_side() -> None:
    question = {
        "question": "Формат?",
        "header": "format",
        "notes": "для скрипта",
        "options": [
            {"id": "json", "label": "JSON", "preview": '{"a": 1}', "notes": "машинный"},
            {"id": "yaml", "label": "YAML", "preview": "a: 1", "notes": "читаемый"},
        ],
    }
    text = render_question_block(question, width=88)
    lines = text.splitlines()
    assert any("JSON" in line and "YAML" in line for line in lines)
    assert any("машинный" in line and "читаемый" in line for line in lines)
    assert '{"a": 1}' in text and "a: 1" in text
    assert "заметка владельца" in text


def test_render_batch_questions_in_order() -> None:
    text = render_question_block({"text": "Batch", "questions": structured_questions(2)}, width=80)
    assert "1) [h0] Вопрос 0" in text
    assert "2) [h1] Вопрос 1" in text
    assert "   1) Да" in text
