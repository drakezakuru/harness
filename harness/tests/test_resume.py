"""Сохранение границы хода, `--resume`, уведомление при фатальной остановке (T-34)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, RecordingNotifier, act, make_config, make_deps
from sqwidix.config import ConfigError, read_secret_file
from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.notify import TelegramNotifier, fatal_message
from sqwidix.session import Session, SessionError


def cp(cfg, sid="s1"):
    return json.loads((Path(cfg.session.dir) / sid / "checkpoint.json").read_text(encoding="utf-8"))


def _read_parts(cfg, count):
    # Distinct meaningful results keep repetition policy out of this persistence fixture.
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (ws / f"part-{i}.txt").write_text(f"part {i}")
    return [act("read", path=f"part-{i}.txt") for i in range(count)]


def test_checkpoint_written_at_each_completed_turn_with_legacy_cadence(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, limits={"no_progress_steps": 40})
    written: list[int] = []
    orig = Session.write_checkpoint
    monkeypatch.setattr(Session, "write_checkpoint", lambda self, st: (written.append(st["step"]), orig(self, st))[1])
    model = FakeModel(_read_parts(cfg, 25) + [act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "t", "s1")
    assert written == list(range(1, 27))  # 25 completed reads and the terminal checkpoint
    assert cp(cfg)["finished"] is True


def test_resume_continues_from_last_checkpoint_with_counters(tmp_path):
    cfg = make_config(tmp_path, model={"input_usd_per_mtok": 1_000_000.0},
                      limits={"no_progress_steps": 40})
    script = _read_parts(cfg, 12) + [ModelError("упала сеть")]
    model1 = FakeModel(script, tokens=(1, 0))
    notifier = RecordingNotifier()
    deps, _ = make_deps(model1, FakeBridge(), notifier)
    r1 = run_task(cfg, deps, "t", "s1")
    assert r1.stop_reason == "model_error" and len(notifier.sent) == 1 and "--resume s1" in notifier.sent[0]
    saved = cp(cfg)
    assert saved["step"] == 12 and saved["finished"] is False and saved["usd"] == pytest.approx(12.0)

    model2 = FakeModel([act("finish", summary="дошёл до конца")], tokens=(1, 0))
    deps2, _ = make_deps(model2, FakeBridge(), RecordingNotifier())
    r2 = resume_task(cfg, deps2, "s1")
    assert (r2.stop_reason, r2.summary, r2.steps) == ("finish", "дошёл до конца", 13)
    assert r2.usd == pytest.approx(13.0)                      # счётчик расхода не обнулился
    first = model2.calls[0]
    assert first[0]["role"] == "system" and "Задача: t" in first[1]["content"]
    assert sum(1 for m in first if m["role"] == "assistant") == 12   # история восстановлена
    assert "возобновлён" in first[-1]["content"] and "сверь состояние" in first[-1]["content"]


def test_resume_keeps_near_no_streak_and_metrics(tmp_path):
    # Мост включён явно: с 0.1.4.0 JEV по умолчанию off (решение владельца 2026-12-11).
    cfg = make_config(tmp_path, jev={"mode": "on", "every_n_steps": 1})
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    (root / "a.txt").write_text("unchanged")
    rejected_edit = act("edit", path="a.txt", search="missing", replace="1")
    # A proven pre-mutation failure tests JEV state without an uncertain external write.
    model = FakeModel([rejected_edit] * 2 + [ModelError("обрыв")])
    deps, _ = make_deps(model, FakeBridge([0.5, 0.5, 0.5]), confirm=lambda *_: True)
    run_task(cfg, deps, "t", "s1")
    assert cp(cfg)["jev"]["streak"] == 2
    model2 = FakeModel([rejected_edit, act("finish", summary="x", partial=True)])
    bridge2 = FakeBridge([0.5])
    deps2, _ = make_deps(model2, bridge2, confirm=lambda *_: True)
    resume_task(cfg, deps2, "s1")
    assert "блок" in model2.calls[1][-1]["content"]          # третье «почти-нет» подряд после resume — блок


def test_resume_errors(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    with pytest.raises(SessionError, match="нет чекпоинта"):
        resume_task(cfg, deps, "no-such")
    with pytest.raises(SessionError):
        resume_task(cfg, deps, "../побег")
    run_task(cfg, make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())[0], "t", "s1")
    with pytest.raises(SessionError, match="завершена штатно"):
        resume_task(cfg, deps, "s1")
    (Path(cfg.session.dir) / "bad").mkdir()
    (Path(cfg.session.dir) / "bad" / "checkpoint.json").write_text("{не json")
    with pytest.raises(SessionError, match="повреждён"):
        resume_task(cfg, deps, "bad")


def test_checkpoint_is_atomic_and_redacts_secrets(cfg):
    s = Session(Path(cfg.session.dir), "s2").create()
    s.write_checkpoint({"step": 1, "messages": [{"role": "user", "content": "ключ sk-ABCDEFGHIJKLMNOPQRSTUVWX и password=hunter22hunter"}]})
    raw = s.checkpoint_path.read_text(encoding="utf-8")
    assert "sk-ABCDEF" not in raw and "hunter22" not in raw
    assert not s.checkpoint_path.with_suffix(".tmp").exists()


def test_checkpoint_owns_version_and_history_cursor(cfg):
    session = Session(Path(cfg.session.dir), "version-owner").create()
    session.append_step({"kind": "fixture", "step": 1})
    session.write_checkpoint({"version": 99, "session_seq": 999, "step": 1})
    saved = session.read_checkpoint()
    assert saved["version"] == 3 and saved["session_seq"] == 1
    assert session.checkpoint_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("version", [True, 3.0, "3", 99, None])
def test_resume_rejects_invalid_version_before_model(cfg, version):
    session = Session(Path(cfg.session.dir), "bad-version").create()
    session.checkpoint_path.write_text(json.dumps({
        "version": version, "role": "lead", "goal": "keep", "step": 0,
        "protocol_errors": 0, "messages": [], "finished": False,
    }))
    model = FakeModel([act("finish", summary="not called")])
    deps, _ = make_deps(model, FakeBridge())
    before = session.checkpoint_path.read_bytes()
    with pytest.raises(SessionError, match="неизвестной версии"):
        resume_task(cfg, deps, session.id)
    assert model.calls == [] and session.checkpoint_path.read_bytes() == before


def test_checkpoint_failed_publication_keeps_whole_state(cfg, monkeypatch):
    from sqwidix import atomic_write
    from sqwidix.port import ToolError

    session = Session(Path(cfg.session.dir), "atomic-cp").create()
    session.write_checkpoint({"step": 1, "goal": "keep"})
    before = session.checkpoint_path.read_bytes()
    replace = atomic_write.os.replace

    def refuse(src, dst, *args, **kwargs):
        if Path(dst).name == "checkpoint.json":
            raise OSError("synthetic interrupted publication")
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(atomic_write.os, "replace", refuse)
    with pytest.raises(ToolError):
        session.write_checkpoint({"step": 2, "goal": "new"})
    assert session.checkpoint_path.read_bytes() == before
    assert Session(Path(cfg.session.dir), session.id).read_checkpoint()["step"] == 1


def test_resume_restores_goal_decisions_todos_and_pending_question(tmp_path, monkeypatch, trusted_tmp_workspace):
    from sqwidix.goal import GoalSpec, parse_checks
    from sqwidix.loop import AgentLoop

    cfg = make_config(tmp_path)
    spec = GoalSpec("проверить marker", parse_checks(["contains:marker"]))
    items = [{"content": "проверить файл", "status": "in_progress", "priority": "high"}]
    first = FakeModel([
        act("todo_write", items=items), act("write", path="note.txt", content="marker"),
        act("ask_user", text="Какой следующий шаг?", background=True), ModelError("synthetic pause"),
    ])
    deps, _ = make_deps(first, FakeBridge(), goal=spec, approval_mode="careful", confirm=lambda *_: "session")
    assert run_task(cfg, deps, spec.objective, "state-cp").partial
    saved = cp(cfg, "state-cp")
    assert saved["todos"] == items and saved["pending_questions"]
    assert saved["saved_approvals"]["session"]
    assert saved["goal_spec"] == spec.to_dict()
    restored = []
    model_step = AgentLoop._model_step

    def inspect(self, **kwargs):
        restored.append(self.state())
        return model_step(self, **kwargs)

    monkeypatch.setattr(AgentLoop, "_model_step", inspect)
    again = FakeModel([act("read", path="note.txt"), act("finish", summary="проверено")])
    resumed, _ = make_deps(again, FakeBridge(), approval_mode="careful", confirm=lambda *_: "session")
    report = resume_task(cfg, resumed, "state-cp")
    assert report.stop_reason == "finish" and report.goal_verified is True
    for field in ("goal", "goal_spec", "saved_approvals", "todos", "pending_questions", "write_seq"):
        assert restored[0][field] == saved[field]
    assert report.steps == saved["step"] + 2 and len(again.calls) == 2


def test_notification_for_each_fatal_kind_but_not_for_clean_finish(tmp_path):
    n = RecordingNotifier()
    run_task(make_config(tmp_path / "a"), make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge(), n)[0], "t", "s")
    assert n.sent == []
    n = RecordingNotifier()
    run_task(make_config(tmp_path / "b", limits={"steps": 1}), make_deps(FakeModel([act("wait_children"), act("finish", summary="p")]), FakeBridge(), n)[0], "t", "s")
    assert len(n.sent) == 1


def test_notification_failure_does_not_change_the_stop(cfg):
    n = RecordingNotifier(ok=False)
    deps, lines = make_deps(FakeModel(["мусор"] * 5), FakeBridge(), n)
    r = run_task(cfg, deps, "t", "s1")
    assert r.stop_reason == "protocol_errors" and any("не отправлено" in l for l in lines)


def test_notification_text_has_no_task_content_or_secrets():
    text = fatal_message("s1", "5 ошибок протокола подряд", 7, 0.1234)
    assert "harness run --resume s1" in text and "шаг: 7" in text


def test_children_do_not_notify(tmp_path):
    cfg = make_config(tmp_path)

    def script(messages):
        if "ролью researcher" in messages[0]["content"]:
            return "мусор"
        last = messages[-1]["content"]
        if "root.1" in last and "создан" in last:
            return act("wait_children")
        if "partial" in last:
            return act("finish", summary="ребёнок не справился")
        return act("spawn", role="researcher", goal="x")

    n = RecordingNotifier()
    r = run_task(cfg, make_deps(FakeModel(script), FakeBridge(), n)[0], "t", "s1")
    assert r.stop_reason == "finish" and n.sent == []   # упал ребёнок, а не корень


def test_secret_file_permissions(tmp_path):
    f = tmp_path / "notify.env"
    f.write_text("TELEGRAM_BOT_TOKEN=000000000:FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE\nTELEGRAM_CHAT_ID=1\n")
    os.chmod(f, 0o644)
    with pytest.raises(ConfigError, match="600") as e:
        read_secret_file(f)
    assert "FAKEFAKE" not in str(e.value)
    os.chmod(f, 0o600)
    assert read_secret_file(f)["TELEGRAM_CHAT_ID"] == "1"
    with pytest.raises(ConfigError):
        TelegramNotifier(str(tmp_path / "нет.env"))
    f.write_text("OTHER=1\n")
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        TelegramNotifier(str(f))


def test_checkpoint_v3_stage_roundtrip_on_resume(cfg):
    model = FakeModel([act("stage_start", stage_id="plan", title="Plan changes", total=2), act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "stage cp v3", "s-v3")
    saved = cp(cfg, "s-v3")
    assert saved["version"] == 3
    assert saved["stage"]["id"] == "plan"
    assert saved["stages"][0]["total"] == 2
