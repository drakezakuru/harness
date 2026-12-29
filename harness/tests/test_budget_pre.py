"""L8-BUDGET-PRE: бюджет до вызова модели — токены, wall-clock, циклы review→fix.

Проверка идёт ДО вызова; превышение — отказ с кодом. Расход детей входит в бюджет
дерева; лимит ребёнка не отбрасывается. Зацикленный job упирается в потолок и не
съедает окно у остальных. Доллары справочны. Все модели — детерминированные фикстуры.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import (
    FakeBridge,
    FakeModel,
    RecordingNotifier,
    act,
    make_config,
    make_deps,
)

from sqwidix.children import ChildManager, ChildReport
from sqwidix.config import ConfigError, parse
from sqwidix.limits import Budget, Limits, bad_limit, check, child_limits, decide
from sqwidix.loop import FATAL_REASONS, _budget_prior, _build, resume_task, run_task
from sqwidix.model import ModelReply
from sqwidix.port import ToolError
from sqwidix.server_children import ServerChildren
from sqwidix.server_model import ServerChatReply, ServerModel
from sqwidix.server_runtime import ServerRuntimeError, run_server_task
from sqwidix.session import Session, SessionError

# --- decide: чистая проверка до вызова ------------------------------------------------------------------

def test_decide_run_when_no_budget_set():
    d = decide(Limits(), Budget())
    assert (d.verdict, d.code) == ("run", None)


def test_decide_tokens_exhausted_is_cheaper_with_code():
    b = Budget(); b.add_tokens(40, 60)
    d = decide(Limits(tokens=100), b)
    assert (d.verdict, d.code) == ("cheaper", "tokens_exhausted")
    assert decide(Limits(tokens=101), b).verdict == "run"


def test_decide_seconds_exhausted_is_later_with_code():
    t = [0.0]
    b = Budget(lambda: t[0])
    assert decide(Limits(seconds=10.0), b).verdict == "run"
    t[0] = 10.0
    d = decide(Limits(seconds=10.0), b)
    assert (d.verdict, d.code) == ("later", "seconds_exhausted")


def test_decide_cycles_exhausted_is_deny_with_code():
    b = Budget(); b.add_cycle(); b.add_cycle()
    d = decide(Limits(cycles=2), b)
    assert (d.verdict, d.code) == ("deny", "cycles_exhausted")
    assert decide(Limits(cycles=3), b).verdict == "run"


def test_decide_cycles_checked_before_tokens_and_seconds():
    t = [999.0]
    b = Budget(lambda: t[0]); b.add_tokens(999, 999); b.add_cycle()
    d = decide(Limits(cycles=1, tokens=1, seconds=1.0), b)
    assert d.code == "cycles_exhausted"


def test_decide_ignores_dollars_they_are_reference_only():
    b = Budget(); b.add_usd(1_000_000.0)
    assert decide(Limits(usd=1.0, hard_usd=0.5), b).verdict == "run"


def test_budget_counters_thread_safe():
    b = Budget()
    barrier = threading.Barrier(8)

    def work():
        barrier.wait()
        for _ in range(500):
            b.add_tokens(2, 3)
            b.add_cycle()

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert (b.tokens_in, b.tokens_out, b.tokens_total, b.cycles) == (8000, 12000, 20000, 4000)


def test_budget_priors_for_resume():
    b = Budget(tokens_prior=100, cycles_prior=3)
    assert (b.tokens_total, b.cycles) == (100, 3)


# --- child_limits: лимит ребёнка не отбрасывается --------------------------------------------------------

def test_child_limits_stricter_child_survives():
    assert child_limits(Limits(tokens=1000), Limits(tokens=100)).tokens == 100


def test_child_limits_parent_not_dropped_when_child_looser():
    assert child_limits(Limits(tokens=100), Limits(tokens=1000)).tokens == 100


def test_child_limits_none_does_not_drop_set_limit():
    assert child_limits(Limits(tokens=None), Limits(tokens=50)).tokens == 50
    assert child_limits(Limits(tokens=50), Limits(tokens=None)).tokens == 50
    assert child_limits(Limits(seconds=5.0), Limits()).seconds == 5.0
    assert child_limits(Limits(cycles=2), Limits(cycles=9)).cycles == 2


def test_child_limits_depth_is_min_and_none_child_is_parent():
    assert child_limits(Limits(max_depth=3), Limits(max_depth=1)).max_depth == 1
    parent = Limits(tokens=7, cycles=2)
    assert child_limits(parent, None) is parent


def test_child_manager_passes_child_limits_to_runner():
    seen: dict[str, Limits | None] = {}

    def runner(child_id, role, goal, depth, rights, *, limits=None):
        seen[child_id] = limits
        return ChildReport(child_id, role, "ok", False, "finish")

    mgr = ChildManager(runner, Limits(tokens=1000), depth=0, parent_rights=frozenset({"spawn"}))
    mgr.spawn("coder", "a", limits=Limits(tokens=5))
    mgr.spawn("researcher", "b")
    mgr.wait_children()
    assert seen["root.1"] == Limits(tokens=5)
    assert seen["root.2"] is None


def test_child_manager_child_limits_checkpoint_roundtrip():
    mgr = ChildManager(lambda *a, **k: None, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    mgr.spawn("coder", "a", limits=Limits(tokens=5, cycles=2))
    st = mgr.state()
    assert st["child_limits"]["root.1"]["tokens"] == 5
    other = ChildManager(lambda *a, **k: None, Limits(), depth=0, parent_rights=frozenset({"spawn"}))
    other.restore(st)
    assert other.state() == st
    foreign = {**st, "child_limits": {"root.1": {"tokens": "много"}}}
    with pytest.raises(ToolError, match="child_snapshot_invalid"):
        other.restore(foreign)
    assert other.state() == st  # повреждённый снимок отклонён до мутации состояния


def test_overlapping_rounds_cannot_spend_same_cycle():
    entered, release = threading.Event(), threading.Event()
    budget = Budget()

    def runner(child_id, role, goal, depth, rights, *, limits=None):
        if goal == "first":
            entered.set()
            assert release.wait(5)
        return ChildReport(child_id, role, goal, False, "finish")

    def manager(goal):
        mgr = ChildManager(runner, Limits(cycles=1), depth=0,
                           parent_rights=frozenset({"spawn"}), budget=budget)
        mgr.spawn("coder", goal)
        return mgr

    first, second = manager("first"), manager("second")
    owner = threading.Thread(target=first.wait_children)
    owner.start()
    try:
        assert entered.wait(5)
        with pytest.raises(ToolError, match="cycles_exhausted"):
            second.wait_children()
        assert second.state()["queue"] == [["root.1", "coder", "second"]]
    finally:
        release.set()
        owner.join(5)
    assert not owner.is_alive()
    assert budget.cycles == 1


# --- отказ до вызова в цикле ----------------------------------------------------------------------------

def test_token_budget_input_is_rejected_by_a20(tmp_path):
    """A20: a token budget is not an input surface; config and spawn fail loudly."""
    with pytest.raises(ConfigError, match="A20"):
        parse({"workspace": {"root": str(tmp_path / "work")}, "limits": {"tokens": 30}})
    from sqwidix.limits import parse_physical_limits

    with pytest.raises(ValueError, match="A20"):
        parse_physical_limits({"tokens": 30})


def test_soft_limit_final_turn_still_respects_time_budget(tmp_path):
    # Мягкий лимит шагов даёт финальный ход, но бюджет времени запрещает и его.
    t = [0.0]

    def script(messages):
        t[0] += 10.0
        return act("wait_children")

    cfg = make_config(tmp_path, limits={"steps": 1, "seconds": 15.0})
    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier(), clock=lambda: t[0])
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "seconds_exhausted"
    assert len(model.calls) == 2  # финальный ход состоялся, но бюджет истёк на ответе


def test_seconds_ceiling_refuses_before_call_with_fake_clock(tmp_path):
    t = [0.0]

    def script(messages):
        t[0] += 10.0
        return act("wait_children")

    cfg = make_config(tmp_path, limits={"seconds": 25.0})
    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier(), clock=lambda: t[0])
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "seconds_exhausted" and report.partial
    assert len(model.calls) == 3  # 0→10→20→30; на 30 с вызов уже запрещён


def test_cycles_ceiling_stops_review_fix_loop(tmp_path):
    def script(messages):
        if "ролью researcher" in messages[0]["content"]:
            return act("finish", summary="готово")
        count = sum(1 for m in messages if m["role"] == "assistant")
        return act("spawn", role="researcher", goal=f"раунд {count}") if count % 2 == 0 else act("wait_children")

    cfg = make_config(tmp_path, limits={"cycles": 2})
    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "cycles_exhausted" and report.partial
    root_calls = [c for c in model.calls if "ролью lead" in c[0]["content"]]
    assert len(root_calls) == 4  # spawn/wait/spawn/wait; пятый вызов запрещён потолком циклов


def test_soft_limit_final_turn_still_respects_token_budget(tmp_path):
    # Мягкий лимит шагов даёт финальный ход, но бюджет токенов запрещает и его.
    cfg = make_config(tmp_path, limits={"steps": 1, "tokens": 15})
    model = FakeModel([act("wait_children")] * 5, tokens=(10, 5))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "tokens_exhausted"
    assert len(model.calls) == 1  # финальный ход не оплачен: токены кончились до него


def test_parallel_children_cannot_both_spend_last_turn(tmp_path):
    import time

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            time.sleep(0.03)
            return act("finish", summary="child")
        count = sum(m["role"] == "assistant" for m in messages)
        if count < 2:
            return act("spawn", role="coder", goal=str(count))
        return act("wait_children")

    # Legacy token fuse stays available for restored session state (A20 removed the
    # config/spawn input surface, not the internal counter).
    cfg = replace(make_config(tmp_path), limits=Limits(tokens=60))
    model = FakeModel(script, tokens=(10, 5))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg, deps, "tree", "s1")
    assert report.stop_reason == "tokens_exhausted"
    assert len(model.calls) == 4  # 3 root calls, only one admitted child


def test_unknown_usage_blocks_next_call_and_survives_resume(tmp_path):
    cfg = replace(make_config(tmp_path), limits=Limits(tokens=60))
    first = ServerModel(lambda _: ServerChatReply(act("wait_children")))
    deps, _ = make_deps(first, FakeBridge(), RecordingNotifier())
    assert run_task(cfg, deps, "tree", "s1").stop_reason == "tokens_unknown"
    assert first.calls == 1

    second = ServerModel(lambda _: ServerChatReply(act("finish", summary="unexpected"), 1, 1))
    deps, _ = make_deps(second, FakeBridge(), RecordingNotifier())
    assert resume_task(cfg, deps, "s1").stop_reason == "tokens_unknown"
    assert second.calls == 0


def test_budgeted_server_child_is_rejected_before_transport():
    class Transport:
        def spawn(self, *_):
            pytest.fail("server child would run outside the tree budget")

    children = ServerChildren(Transport(), Limits(cycles=1), depth=0, parent_rights=frozenset({"spawn"}))
    with pytest.raises(ToolError, match="physical_tree_budget_unavailable"):
        children.spawn("researcher", "child")


# --- бюджет дерева: расход детей входит ----------------------------------------------------------------

def test_child_tokens_count_into_tree_budget(tmp_path):
    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            count = sum(1 for m in messages if m["role"] == "assistant")
            return act("write", path="a.txt", content="1") if count == 0 else act("finish", summary="ребёнок готов")
        count = sum(1 for m in messages if m["role"] == "assistant")
        return act("spawn", role="coder", goal="подзадача") if count == 0 else act("wait_children")

    cfg = make_config(tmp_path, limits={"tokens": 350})
    model = FakeModel(script, tokens=(100, 0))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg, deps, "t", "s1")
    # root: spawn(100)+wait(100)=200; ребёнок: write(100)+finish(100)=200; итого 400 >= 350.
    assert report.stop_reason == "tokens_exhausted"
    assert len(model.calls) == 4
    assert (Path(cfg.workspace.root) / "a.txt").read_text() == "1"


def test_child_own_stricter_limit_not_dropped(tmp_path):
    cfg = make_config(tmp_path, limits={"tokens": 10_000})  # родитель щедрый
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    session = Session(Path(cfg.session.dir), "s1").create()
    model = FakeModel([act("write", path="a.txt", content="1"), act("finish", summary="ok")], tokens=(10, 5))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    loop = _build(cfg, deps, session)
    report = loop._run_child("root.1", "coder", "child", 1, frozenset({"write", "finish"}), limits=Limits(tokens=15))
    assert report.stop_reason == "tokens_exhausted"  # ребёнок упёрся в СВОЙ потолок 15, не в родительские 10000
    assert len(model.calls) == 1


def test_spawn_action_rejects_token_budget_and_keeps_stricter_time_limit(tmp_path):
    """A20: токены — не бюджет ни на каком входе; строгий лимит ребёнка живёт в секундах/шагах."""
    cfg = make_config(tmp_path, limits={"seconds": 25.0})
    model = FakeModel([
        act("spawn", role="coder", goal="bounded", limits={"tokens": 30}),
        act("spawn", role="coder", goal="bounded", limits={"seconds": 0.0000001}),
        act("wait_children"),
        act("finish", summary="root finished"),
    ], tokens=(10, 5))
    deps, _ = make_deps(model)

    report = run_task(cfg, deps, "tree", "s1")

    assert report.stop_reason == "finish"
    assert len(model.calls) == 4  # ребёнок ни разу не дошёл до модели: оба потолка сработали до вызова
    assert "A20" in model.calls[1][-1]["content"]  # поправка после отказа называет правило
    # второй spawn: ребёнок упёрся в СВОЙ потолок времени, а не в родительские 25 с
    assert "бюджет времени" in model.calls[-1][-1]["content"]


# --- зацикленный job не съедает окно у остальных --------------------------------------------------------

def test_looping_job_hits_ceiling_and_next_job_gets_full_window(tmp_path):
    t = [0.0]

    def loop_script(messages):
        t[0] += 10.0
        return act("wait_children")

    cfg1 = make_config(tmp_path / "j1", limits={"seconds": 25.0})
    deps1, _ = make_deps(FakeModel(loop_script), FakeBridge(), RecordingNotifier(), clock=lambda: t[0])
    r1 = run_task(cfg1, deps1, "зацикленная", "s1")
    assert r1.stop_reason == "seconds_exhausted" and t[0] == 30.0

    # Второй job: глобальные часы не сбрасываются, но его Budget мерит СВОЁ окно.
    def finish_script(messages):
        t[0] += 5.0
        return act("finish", summary="успел")

    cfg2 = make_config(tmp_path / "j2", limits={"seconds": 25.0})
    deps2, _ = make_deps(FakeModel(finish_script), FakeBridge(), RecordingNotifier(), clock=lambda: t[0])
    r2 = run_task(cfg2, deps2, "нормальная", "s1")
    assert (r2.stop_reason, r2.partial, r2.summary) == ("finish", False, "успел")


# --- серверная модель: токены считаются, деньги нет ----------------------------------------------------

def test_server_model_tokens_count_but_money_stays_zero(tmp_path):
    cfg = make_config(tmp_path, limits={"tokens": 30}, model={"input_usd_per_mtok": 1000.0, "output_usd_per_mtok": 2000.0})
    replies = [ServerChatReply(act("wait_children"), 10, 5)] * 5
    model = ServerModel(lambda messages: replies.pop(0))
    deps, _ = make_deps(model)  # type: ignore[arg-type]
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "tokens_exhausted" and report.usd == 0.0
    assert model.calls == 2 and model.tokens_in_total == 20


# --- resume сохраняет бюджет ---------------------------------------------------------------------------

def test_resume_carries_tokens_prior(tmp_path):
    cfg = make_config(tmp_path, limits={"tokens": 100})
    model = FakeModel([act("wait_children")] * 5, tokens=(60, 0))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    r1 = run_task(cfg, deps, "t", "s1")
    assert r1.stop_reason == "tokens_exhausted"
    cp = json.loads((Path(cfg.session.dir) / "s1" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cp["tokens_total"] == 120 and cp["finished"] is False

    cfg2 = make_config(tmp_path, limits={"tokens": 120})
    model2 = FakeModel([act("finish", summary="ok")])
    deps2, _ = make_deps(model2, FakeBridge(), RecordingNotifier())
    r2 = resume_task(cfg2, deps2, "s1")
    assert r2.stop_reason == "tokens_exhausted" and len(model2.calls) == 0  # 120 токенов перенесены, вызов запрещён


def test_resume_rejects_checkpoint_that_silently_inflates_tree_budget(tmp_path):
    # Отрицательный prior в чекпоинте тихо увеличил бы бюджет дерева: лимит 50 стал бы 1050.
    # Возобновление обязано отказать до вызова модели, а не «обнулить» расход.
    cfg = make_config(tmp_path, limits={"tokens": 50})
    Session(Path(cfg.session.dir), "s1").create().write_checkpoint({
        "step": 0, "protocol_errors": 0, "messages": [{"role": "user", "content": "Задача: t"}],
        "goal": "t", "role": "lead", "tokens_total": -1000, "cycles": -3,
    })
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    with pytest.raises(SessionError, match="бюджет"):
        resume_task(cfg, deps, "s1")
    assert model.calls == []


@pytest.mark.parametrize("key,value", [
    ("tokens_total", "много"), ("cycles", True), ("elapsed_s", float("nan")), ("usd", -1.0),
])
def test_resume_rejects_corrupt_budget_prior_without_model_call(tmp_path, key, value):
    cfg = make_config(tmp_path, limits={"tokens": 50})
    Session(Path(cfg.session.dir), "s1").create().write_checkpoint({
        "step": 0, "protocol_errors": 0, "messages": [{"role": "user", "content": "Задача: t"}],
        "goal": "t", "role": "lead", key: value,
    })
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    with pytest.raises(SessionError, match="бюджет"):
        resume_task(cfg, deps, "s1")
    assert model.calls == []


def test_generation2_resume_on_changed_default_model_still_checks_budget(tmp_path):
    # Поколение 2: после смены дефолтной модели задача перезапускается на own/gpt-6.1-sol.
    # Бюджет дерева переносится и проверяется ДО вызова на новой модели: смена модели не меняет
    # правила бюджета. (Сам факт запуска на own/gpt-6.1-sol — конфигурация контроллера, не пакета.)
    cfg1 = make_config(tmp_path, model={"model": "deepseek-v4.1-flash-1017"}, limits={"tokens": 100})
    model1 = FakeModel([act("wait_children")] * 5, tokens=(60, 0))
    deps1, _ = make_deps(model1, FakeBridge(), RecordingNotifier())
    r1 = run_task(cfg1, deps1, "t", "s1")
    assert r1.stop_reason == "tokens_exhausted"

    cfg2 = make_config(tmp_path, model={"model": "own/gpt-6.1-sol"}, limits={"tokens": 120})
    assert cfg2.model.model == "own/gpt-6.1-sol" and cfg1.model.model != cfg2.model.model
    model2 = FakeModel([act("finish", summary="ok")])
    deps2, _ = make_deps(model2, FakeBridge(), RecordingNotifier())
    r2 = resume_task(cfg2, deps2, "s1")
    assert r2.stop_reason == "tokens_exhausted" and len(model2.calls) == 0  # бюджет 120 перенесён, вызов запрещён


# --- конфигурация и серверный рантайм ------------------------------------------------------------------

def test_config_parses_new_budget_keys():
    lim = parse({"limits": {"seconds": 30.0, "cycles": 4}}).limits
    assert (lim.seconds, lim.cycles) == (30.0, 4)
    assert parse({"limits": {"seconds": "off", "cycles": "off"}}).limits == parse({}).limits


@pytest.mark.parametrize("key,bad", [("seconds", -1), ("cycles", "много"), ("protocol_errors", 2)])
def test_config_rejects_bad_budget_values(key, bad):
    with pytest.raises(ConfigError):
        parse({"limits": {key: bad}})


def test_run_server_task_meters_but_does_not_limit_tokens(tmp_path):
    work, sessions = tmp_path / "work", tmp_path / "sessions"
    work.mkdir()
    report = run_server_task(
        goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r",
        chat=lambda _: ServerChatReply(act("finish", summary="ok"), 100_000, 200_000),
        max_steps=3,
    )
    assert report.stop_reason == "finish"
    assert (report.tokens_in, report.tokens_out) == (100_000, 200_000)


@pytest.mark.parametrize("kw", [{"max_steps": 0}, {"max_seconds": -1}, {"max_cycles": True}])
def test_run_server_task_rejects_bad_budget_arguments(tmp_path, kw):
    work, sessions = tmp_path / "work", tmp_path / "sessions"
    work.mkdir()
    with pytest.raises(ServerRuntimeError, match="bad_max"):
        run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r",
                        chat=lambda m: ServerChatReply(act("finish", summary="ok")), **kw)


@pytest.mark.parametrize("name", ["max_steps", "max_minutes", "max_seconds", "max_cycles"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), "много"])
def test_run_server_task_rejects_non_finite_budget_arguments_before_model_call(tmp_path, name, value):
    # nan/inf проходили `value <= 0`: max_minutes=nan молча разрешал вызов модели,
    # остальные — доходили до decide и давали post-hoc invalid_limit вместо bad_<имя>.
    work, sessions = tmp_path / "work", tmp_path / "sessions"
    work.mkdir()
    calls = []

    def chat(messages):
        calls.append(messages)
        return ServerChatReply(act("finish", summary="ok"), 1, 0)

    with pytest.raises(ServerRuntimeError, match=f"bad_{name}"):
        run_server_task(goal="g", role="coder", workdir=work, session_dir=sessions, session_id="r",
                        chat=chat, **{name: value})
    assert calls == []  # отказ на входе, модель не вызывалась


def test_modelreply_tokens_feed_budget_directly():
    b = Budget()
    reply = ModelReply("x", 7, 8)
    b.add_tokens(reply.input_tokens, reply.output_tokens)
    assert b.tokens_total == 15


def test_child_limits_propagate_down_the_tree(monkeypatch, tmp_path):
    import sqwidix.loop as loop_mod
    from sqwidix.loop import AgentLoop, Report

    cfg = make_config(tmp_path, limits={"tokens": 10000})
    deps, _ = make_deps(FakeModel([]), FakeBridge(), RecordingNotifier())
    session = Session(Path(cfg.session.dir), "s1").create()
    root = _build(cfg, deps, session)
    child = AgentLoop(root.s, agent_id="root.1", role="coder", goal="x", depth=1,
                      allowed=frozenset({"finish"}), limits=child_limits(root.limits, Limits(tokens=15)))
    assert child.limits.tokens == 15

    seen: list[Limits | None] = []

    class Spy:
        def __init__(self, *args, **kwargs):
            seen.append(kwargs.get("limits"))

        def run(self):
            return Report("ok", False, "finish", 0, 0.0, "s1", "")

    monkeypatch.setattr(loop_mod, "AgentLoop", Spy)
    child._run_child("root.1.1", "coder", "y", 2, frozenset({"finish"}))
    assert seen == [Limits(tokens=15)]


# --- нечисловые лимиты не могут тихо отключить бюджет ----------------------------------------------------

@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_config_rejects_non_finite_budget_values(value):
    # nan/inf проходили проверку `value <= 0` и превращали лимит в «никогда не исчерпан».
    with pytest.raises(ConfigError):
        parse({"limits": {"seconds": value}})


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_decide_fails_closed_on_non_finite_limit(value):
    # Даже программно сконструированный нечисловой лимит не должен молча разрешать вызов.
    d = decide(Limits(seconds=value), Budget(lambda: 10_000.0))
    assert (d.verdict, d.code) == ("deny", "invalid_limit")


def test_injected_non_finite_limit_refuses_before_model_call(tmp_path):
    cfg = make_config(tmp_path, limits={"tokens": 100})
    cfg = replace(cfg, limits=Limits(seconds=float("nan"), tokens=100))
    model = FakeModel([act("finish", summary="ok")], tokens=(1, 0))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg, deps, "t", "s1")
    assert report.stop_reason == "invalid_limit" and report.partial
    assert model.calls == []  # отказ до вызова модели
    assert "invalid_limit" in FATAL_REASONS


def test_child_checkpoint_rejects_non_finite_or_negative_limits():
    from sqwidix.children import _parse_child_limits

    corrupt = (float("nan"), float("inf"), float("-inf"), -1, 0)
    for value in corrupt:
        for key in ("tokens", "seconds", "cycles", "steps", "minutes", "usd", "hard_usd", "max_children", "max_depth"):
            bad = {"root.1": {key: value}}
            assert _parse_child_limits(bad, {"root.1"}) is None, (key, value)
    good = {"root.1": {"tokens": 15, "seconds": 3.0, "cycles": 2, "max_depth": 1}}
    assert _parse_child_limits(good, {"root.1"}) == {
        "root.1": Limits(tokens=15, seconds=3.0, cycles=2, max_depth=1)
    }


def test_child_non_finite_limit_in_checkpoint_refuses_before_model_call(tmp_path):
    # Повреждённый снимок детей — типизированный отказ до вызова модели и без частичного restore.
    from sqwidix.children import ChildManager

    cfg = make_config(tmp_path, limits={"tokens": 30})
    mgr = ChildManager(lambda *a, **k: None, Limits(), depth=0, parent_rights=frozenset({"spawn"}),
                       owner_session_id="s1")
    mgr.spawn("coder", "x", limits=Limits(tokens=5))
    children_state = mgr.state()
    children_state["child_limits"]["root.1"] = {"tokens": float("inf"), "seconds": float("nan")}
    session = Session(Path(cfg.session.dir), "s1").create()
    session.write_checkpoint({
        "step": 0, "protocol_errors": 0, "messages": [{"role": "user", "content": "Задача: t"}],
        "goal": "t", "role": "lead", "tokens_total": 40, "children": children_state,
    })
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    with pytest.raises(SessionError, match="child_snapshot_invalid"):
        resume_task(cfg, deps, "s1")
    assert model.calls == []


# --- огромные целые лимиты: проверка не должна падать OverflowError --------------------------------------

BIG_INT = 10 ** 400  # Bremermann-limit: math.isfinite(int) бросает OverflowError


@pytest.mark.parametrize("key", ["tokens", "cycles", "seconds"])
def test_decide_accepts_huge_int_limit_without_overflow(key):
    # Python int произвольной точности: большой предел — значит «практически без лимита», не crash.
    assert decide(Limits(**{key: BIG_INT}), Budget()).verdict == "run"


@pytest.mark.parametrize("key", ["tokens", "cycles", "seconds"])
def test_decide_rejects_bool_limit_before_model_call(key):
    d = decide(Limits(**{key: True}), Budget())
    assert (d.verdict, d.code) == ("deny", "invalid_limit")


def test_config_rejects_token_budget_even_huge_and_unrepresentable_seconds():
    with pytest.raises(ConfigError, match="A20"):
        parse({"limits": {"tokens": BIG_INT}})
    with pytest.raises(ConfigError):
        parse({"limits": {"seconds": BIG_INT}})


def test_huge_int_tokens_limit_does_not_crash_worker_before_call(tmp_path):
    cfg = make_config(tmp_path, limits={"tokens": BIG_INT})
    model = FakeModel([act("finish", summary="ok")], tokens=(1, 0))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg, deps, "t", "s1")
    assert (report.stop_reason, report.partial) == ("finish", False)
    assert len(model.calls) == 1


def test_child_checkpoint_accepts_huge_int_limit_without_overflow():
    from sqwidix.children import _parse_child_limits

    parsed = _parse_child_limits({"root.1": {"tokens": BIG_INT, "cycles": BIG_INT}}, {"root.1"})
    assert parsed["root.1"].tokens == BIG_INT and parsed["root.1"].cycles == BIG_INT


def test_run_server_task_huge_int_limits_do_not_crash(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    report = run_server_task(
        goal="g", role="coder", workdir=work, session_dir=tmp_path / "s", session_id="r",
        chat=lambda m: ServerChatReply(act("finish", summary="ok"), 1, 0), max_steps=BIG_INT, max_cycles=BIG_INT,
    )
    assert report.stop_reason == "finish" and report.model_calls == 1
    with pytest.raises(ServerRuntimeError, match="bad_max_seconds"):
        run_server_task(
            goal="g", role="coder", workdir=work, session_dir=tmp_path / "s", session_id="r2",
            chat=lambda m: ServerChatReply(act("finish", summary="ok"), 1, 0), max_seconds=BIG_INT,
        )


# --- огромные целые prior в чекпоинте: resume не должен падать до проверки бюджета -------------------

def test_budget_prior_huge_int_only_for_integer_counters():
    # `math.isfinite(float(10**400))` бросал OverflowError ещё до проверки бюджета.
    assert _budget_prior({"tokens_total": BIG_INT}, "tokens_total", "s1", integer=True) == BIG_INT
    assert _budget_prior({"cycles": BIG_INT}, "cycles", "s1", integer=True) == BIG_INT
    for key in ("elapsed_s", "usd"):
        with pytest.raises(SessionError, match="слишком велико"):
            _budget_prior({key: BIG_INT}, key, "s1")


@pytest.mark.parametrize("key,limit,reason", [
    ("tokens_total", {"tokens": 100}, "tokens_exhausted"),
    ("cycles", {"cycles": 2}, "cycles_exhausted"),
])
def test_resume_huge_int_prior_refuses_before_model_call(tmp_path, key, limit, reason):
    cfg = make_config(tmp_path, limits=limit)
    Session(Path(cfg.session.dir), "s1").create().write_checkpoint({
        "step": 0, "protocol_errors": 0, "messages": [{"role": "user", "content": "Задача: t"}],
        "goal": "t", "role": "lead", key: BIG_INT,
    })
    model = FakeModel([act("finish", summary="ok")], tokens=(1, 0))
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = resume_task(cfg, deps, "s1")
    assert report.stop_reason == reason and report.partial
    assert model.calls == []  # отказ до вызова, а не crash и не пост-фактум запись


@pytest.mark.parametrize("key", ["elapsed_s", "usd"])
def test_resume_rejects_unrepresentable_float_prior_without_crash(tmp_path, key):
    cfg = make_config(tmp_path, limits={"tokens": 100})
    Session(Path(cfg.session.dir), "s1").create().write_checkpoint({
        "step": 0, "protocol_errors": 0, "messages": [{"role": "user", "content": "Задача: t"}],
        "goal": "t", "role": "lead", key: BIG_INT,
    })
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    with pytest.raises(SessionError, match="слишком велико"):
        resume_task(cfg, deps, "s1")
    assert model.calls == []


# --- негодный лимит ребёнка не должен тихо отбрасываться --------------------------------

@pytest.mark.parametrize("key", ["tokens", "seconds", "cycles", "steps", "minutes", "usd", "hard_usd", "max_children"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, "много"])
def test_child_limits_keep_invalid_child_value_fail_closed(key, value):
    # min(10, nan) == 10: ребёнок молча получал родительский бюджет и вызывал модель.
    merged = child_limits(Limits(**{key: 10}), Limits(**{key: value}))
    assert bad_limit(merged) == key  # nan != nan, поэтому сравниваем имя сломанного измерения
    assert getattr(merged, key) != 10
    assert decide(merged, Budget()).code == "invalid_limit"


@pytest.mark.parametrize("key", ["tokens", "minutes"])
def test_child_limits_keep_invalid_parent_value_fail_closed(key):
    value = float("nan")
    merged = child_limits(Limits(**{key: value}), Limits(**{key: 10}))
    assert bad_limit(merged) == key
    assert decide(merged, Budget()).code == "invalid_limit"


@pytest.mark.parametrize("key", ["steps", "minutes", "usd", "hard_usd", "max_children", "max_depth"])
def test_check_hard_stops_on_corrupt_soft_limit(key):
    hit = check(Limits(**{key: float("nan")}), 0, Budget())
    assert hit is not None and (hit.kind, hit.hard) == ("invalid_limit", True)
    assert "некорректный лимит" in hit.detail


def test_corrupt_soft_limit_refuses_before_model_call(tmp_path):
    cfg = make_config(tmp_path, limits={"tokens": 100})
    cfg = replace(cfg, limits=Limits(tokens=100, minutes=float("nan")))
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    report = run_task(cfg, deps, "t", "s1")
    assert (report.stop_reason, report.partial) == ("invalid_limit", True)
    assert model.calls == []  # ни финальный ход, ни обычный не оплачены сломанным лимитом


def test_child_corrupt_limit_refuses_before_model_call(tmp_path):
    cfg = make_config(tmp_path, limits={"tokens": 10})
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    session = Session(Path(cfg.session.dir), "s1").create()
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), RecordingNotifier())
    loop = _build(cfg, deps, session)
    report = loop._run_child("root.1", "coder", "child", 1,
                             frozenset({"write", "finish"}), limits=Limits(tokens=float("nan")))
    assert (report.stop_reason, report.partial) == ("invalid_limit", True)
    assert model.calls == []  # лимит ребёнка не подменён родительскими 10 токенами
