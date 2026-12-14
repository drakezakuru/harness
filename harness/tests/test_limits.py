"""Лимиты (T-33): мягкие, hard_usd, max_children, max_depth; по умолчанию выключены."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, RecordingNotifier, act, make_config, make_deps
from sqwidix.config import ConfigError, parse
from sqwidix.limits import Budget, Limits, check
from sqwidix.loop import run_task


def test_defaults_have_no_limits_except_depth():
    lim = parse({}).limits
    assert (lim.steps, lim.minutes, lim.usd, lim.hard_usd, lim.max_children, lim.max_depth) == (None, None, None, None, None, 3)
    assert check(lim, 10_000, Budget()) is None


def test_off_string_and_missing_are_the_same():
    lim = parse({"limits": {"steps": "off", "hard_usd": "off", "max_children": "off"}}).limits
    assert lim == Limits()


@pytest.mark.parametrize("bad", [0, -1, True, "много"])
def test_bad_limit_values_rejected(bad):
    with pytest.raises(ConfigError):
        parse({"limits": {"hard_usd": bad}})


def test_max_depth_cannot_be_off():
    with pytest.raises(ConfigError):
        parse({"limits": {"max_depth": "off"}})


def test_hard_usd_checked_first_and_independent_of_soft_usd():
    lim = Limits(usd=100.0, hard_usd=1.0, steps=1)
    b = Budget(); b.add_usd(1.0)
    hit = check(lim, 5, b)
    assert hit.kind == "hard_usd" and hit.hard


def test_minutes_with_fake_clock():
    t = [0.0]
    b = Budget(lambda: t[0])
    lim = Limits(minutes=1.0)
    assert check(lim, 0, b) is None
    t[0] = 61.0
    assert check(lim, 0, b).kind == "minutes"


def test_soft_step_limit_gives_final_turn_with_partial_report(cfg_steps):
    cfg = cfg_steps
    model = FakeModel([act("wait_children"), act("wait_children"), act("finish", summary="успел немного")])
    notifier = RecordingNotifier()
    deps, _ = make_deps(model, FakeBridge(), notifier)
    report = run_task(cfg, deps, "t", "s1")
    assert (report.stop_reason, report.partial, report.summary) == ("steps", True, "успел немного")
    # S133-05: на последнем шаге мягкого лимита — протокольный текст, а не совет.
    final_turn = model.calls[2][-1]["content"]
    assert "ФИНАЛЬНЫЙ ХОД" in final_turn
    assert "инструменты больше не исполняются" in final_turn
    assert "partial=true" in final_turn and "что сделано" in final_turn
    assert len(notifier.sent) == 1 and "лимит шагов" in notifier.sent[0]


def test_soft_limit_final_turn_without_finish_builds_report_without_model(cfg_steps):
    model = FakeModel([act("wait_children"), act("wait_children"), act("wait_children")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg_steps, deps, "t", "s1")
    assert (report.stop_reason, report.partial) == ("steps", True) and "без модели" in report.limitations
    assert len(model.calls) == 3


@pytest.fixture
def cfg_steps(tmp_path):
    return make_config(tmp_path, limits={"steps": 2})


def test_hard_usd_stops_without_final_turn_even_when_soft_usd_is_off(tmp_path):
    cfg = make_config(tmp_path, limits={"hard_usd": 2.0}, model={"input_usd_per_mtok": 1_000_000.0})
    model = FakeModel([act("wait_children")] * 5, tokens=(1, 0))  # каждый вызов = 1 USD
    notifier = RecordingNotifier()
    deps, _ = make_deps(model, FakeBridge(), notifier)
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "hard_usd" and report.partial
    assert len(model.calls) == 2                       # третий вызов (финальный ход) не делался
    assert len(notifier.sent) == 1 and "жёсткий потолок" in notifier.sent[0]


def test_unlimited_run_does_not_stop(tmp_path):
    # A genuinely progressing run isolates the unlimited step-budget contract.
    cfg = make_config(tmp_path, limits={"no_progress_steps": 40})
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    for i in range(40):
        (ws / f"part-{i}.txt").write_text(f"part {i}")
    model = FakeModel([act("read", path=f"part-{i}.txt") for i in range(40)]
                      + [act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "t", "s1").steps == 41


def _spawner(n_spawns, role="researcher"):
    def script(messages):
        if "ролью researcher" in messages[0]["content"] or "ролью coder" in messages[0]["content"]:
            return act("finish", summary="готово")
        count = sum(1 for m in messages if m["role"] == "assistant")
        if count < n_spawns:
            return act("spawn", role=role, goal=f"подзадача {count}")
        return act("finish", summary="конец") if count > n_spawns else act("wait_children")
    return script


def test_max_children_rejects_extra_spawn(tmp_path):
    cfg = make_config(tmp_path, limits={"max_children": 2})
    model = FakeModel(_spawner(3))
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "t", "s1")
    root = [c for c in model.calls if "роль" not in c[0]["content"].split("\n")[0] or "lead" in c[0]["content"].split("\n")[0]]
    observations = [m["content"] for m in root[-1] if m["role"] == "user"]
    assert sum("создан" in o for o in observations) == 2
    assert any("лимит порождения" in o and "не более 2" in o for o in observations)


def test_max_depth_rejects_spawn_beyond_depth(tmp_path):
    # max_depth=1: root (глубина 0) может породить детей глубины 1, но дети порождать не могут по правам
    cfg = make_config(tmp_path, limits={"max_depth": 1})
    model = FakeModel(_spawner(1))
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "t", "s1").stop_reason == "finish"
    cfg0 = make_config(tmp_path / "x", limits={"max_depth": 1})
    from sqwidix.children import ChildManager
    from sqwidix.port import ToolError
    mgr = ChildManager(lambda *a: None, cfg0.limits, depth=1, parent_rights=frozenset({"spawn"}))
    with pytest.raises(ToolError, match="глубина"):
        mgr.spawn("researcher", "g")


def test_child_cannot_exceed_parent_rights():
    from sqwidix.children import child_rights, ROLES
    assert "write" not in child_rights("coder", ROLES["researcher"])
    assert "spawn" not in child_rights("researcher", ROLES["lead"])
    assert "finish" in child_rights("researcher", frozenset())
