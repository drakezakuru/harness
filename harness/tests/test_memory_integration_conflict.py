"""Регрессия адресного слияния H-MEMORY: обе стороны конфликта сохранены и работают.

Конфликты 072318/091557 спорили за две строки: разрешённые разделы конфигурации
(`skills` из master против `memory` из H-MEMORY) и поля `Deps` (`session_factory`
из master против `memory` из H-MEMORY). Здесь проверяется, что после ручного
объединения живут обе стороны, а не одна из них.
"""

from __future__ import annotations

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from harness.config import parse
from harness.loop import run_task
from harness.session import Session


def test_config_accepts_both_skills_and_memory_sections(tmp_path):
    data = {
        "workspace": {"root": str(tmp_path / "work")},
        "session": {"dir": str(tmp_path / "sessions")},
        "skills": {},
        "memory": {"enabled": True},
    }
    cfg = parse(data)
    assert cfg.memory.enabled is True


def test_deps_keeps_both_session_factory_and_memory(tmp_path):
    model = FakeModel(lambda messages: act("finish", summary="готово"))
    deps, _ = make_deps(model, FakeBridge())
    assert hasattr(deps, "session_factory")
    assert hasattr(deps, "memory")
    assert deps.session_factory is None
    assert deps.memory is None


def test_run_task_uses_injected_session_factory(tmp_path):
    calls: list[tuple[object, str]] = []

    class RecordingSession(Session):
        pass

    def factory(base, session_id):
        calls.append((base, session_id))
        return RecordingSession(base, session_id)

    cfg = make_config(tmp_path)
    model = FakeModel(lambda messages: act("finish", summary="готово"))
    deps, _ = make_deps(model, FakeBridge(), session_factory=factory)
    report = run_task(cfg, deps, "задача", "s-factory")
    assert report.stop_reason == "finish"
    assert len(calls) == 1
    assert calls[0][1] == "s-factory"
