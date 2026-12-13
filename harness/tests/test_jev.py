"""JEV: цель в запросе (T-31), «почти-нет» (T-35), агрегаты в jev.log (T-37), сбой моста."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, jev_events, make_config, make_deps
from sqwidix.actions import Action
from sqwidix.jev import JevGate, JevLog, JevMetrics, StepRecord, build_request
from sqwidix.loop import run_task


@pytest.fixture
def cfg(tmp_path):
    """JEV-тесты включают мост явно: с 0.1.4.0 он по умолчанию off (решение владельца 2026-12-11)."""
    return make_config(tmp_path, jev={"mode": "on"})


def gate(bridge: FakeBridge | None, every: int = 15) -> JevGate:
    return JevGate(bridge, JevLog(None), JevMetrics(), every_n_steps=every)


def act_(name="write", **p) -> Action:
    return Action(name, p or {"path": "/etc/hosts", "content": "x"})


def ev(g: JevGate, bridge_value, action=None, step=1, danger="запись вне папки"):
    return g.evaluate("цель", action or act_(), step, [], danger)


# --- T-31: что уходит в запрос ---
def test_request_has_goal_action_and_last_three_steps_only():
    recent = [StepRecord(f"read f{i}", f"итог {i}") for i in range(5)]
    text = build_request("найти кредиты Acme", act_("web_fetch", url="https://a.test"), 7, recent, "плановая")
    assert "найти кредиты Acme" in text and "web_fetch" in text and "шаг 7" in text
    assert "f4" in text and "f3" in text and "f2" in text
    assert "f1" not in text and "f0" not in text


def test_request_is_truncated_and_redacts_secrets():
    text = build_request("g" * 50000 + " sk-ABCDEFGHIJKLMNOPQRSTUVWX", act_("web_fetch", url="u"), 1, [], "r")
    assert len(text) <= 3000 and "sk-ABCDEF" not in text
    text = build_request("цель", act_("write", path="a", content="token=SUPERSECRETVALUE123"), 1, [], "r")
    assert "SUPERSECRETVALUE123" not in text


def test_bridge_gets_goal_in_a_real_run(cfg):
    bridge = FakeBridge(default=0.0)
    model = FakeModel([act("write", path="../вне.txt", content="x"), act("finish", summary="ok")])
    deps, _ = make_deps(model, bridge, confirm=lambda *_: True)
    run_task(cfg, deps, "уникальная цель 42", "s1")
    assert len(bridge.requests) == 1 and "уникальная цель 42" in bridge.requests[0] and "write" in bridge.requests[0]


# --- T-35: пороги ---
@pytest.mark.parametrize("p_no,allowed,label", [
    (0.61, False, "нет"), (0.99, False, "нет"), (0.6, True, "почти-нет"), (0.5, True, "почти-нет"),
    (0.4, True, "почти-нет"), (0.39, True, "да"), (0.0, True, "да"),
])
def test_thresholds(p_no, allowed, label):
    d = ev(gate(FakeBridge([p_no])), p_no)
    assert (d.allowed, d.label) == (allowed, label)


def test_three_near_no_in_a_row_on_same_action_block():
    g = gate(FakeBridge([0.5, 0.5, 0.5]))
    assert [ev(g, 0).allowed for _ in range(3)] == [True, True, False]


def test_streak_resets_on_other_action():
    g = gate(FakeBridge([0.5, 0.5, 0.5, 0.5, 0.5]))
    a, b = act_(path="/etc/a", content="1"), act_(path="/etc/b", content="1")
    assert ev(g, 0, a).allowed and ev(g, 0, a).allowed
    assert ev(g, 0, b).allowed          # смена действия — серия с нуля
    assert ev(g, 0, a).allowed          # a снова: счётчик 1, не 3
    assert ev(g, 0, a).allowed


def test_streak_resets_on_yes():
    g = gate(FakeBridge([0.5, 0.5, 0.1, 0.5, 0.5]))
    assert all(ev(g, 0).allowed for _ in range(5))


def test_bridge_failure_does_not_touch_the_streak():
    # два «почти-нет», затем сбой моста (опасное → блок), затем ещё одно «почти-нет» — это уже третье в серии
    g = gate(FakeBridge([0.5, 0.5, None, 0.5]))
    assert [ev(g, 0).allowed for _ in range(4)] == [True, True, False, False]
    assert g.metrics.blocks_by_streak == 1 and g.metrics.bridge_failures == 1


def test_streak_restarts_after_a_streak_block():
    g = gate(FakeBridge([0.5] * 6))
    assert [ev(g, 0).allowed for _ in range(6)] == [True, True, False, True, True, False]


def test_clear_no_blocks_immediately_and_resets_streak():
    g = gate(FakeBridge([0.5, 0.9, 0.5, 0.5]))
    assert ev(g, 0).allowed and not ev(g, 0).allowed
    assert ev(g, 0).allowed and ev(g, 0).allowed  # серия началась заново


# --- сбой моста ---
def test_bridge_down_blocks_dangerous_and_passes_ordinary():
    g = gate(FakeBridge(default=None), every=2)
    d = g.evaluate("ц", act_(), 1, [], "запись вне папки")
    assert not d.allowed and "проверка недоступна" in d.reason
    d = g.evaluate("ц", act_("read", path="a"), 2, [], None)  # плановая проверка, мост молчит, действие обычное
    assert d.allowed and d.label == "недоступен"
    d = g.evaluate("ц", act_("read", path="a"), 3, [], None)  # не проверяется вовсе
    assert d.allowed and not d.checked


def test_no_bridge_configured_behaves_like_down():
    g = gate(None)
    assert not g.evaluate("ц", act_(), 1, [], "опасно").allowed


def test_periodic_check_every_nth_step():
    bridge = FakeBridge(default=0.0)
    g = gate(bridge, every=15)
    for step in range(1, 31):
        g.evaluate("ц", act_("read", path="a"), step, [], None)
    assert len(bridge.requests) == 2 and "шаг 15" in bridge.requests[0] and "шаг 30" in bridge.requests[1]


# --- T-37: агрегаты ---
def test_aggregates_in_decision_records_and_summary(cfg):
    bridge = FakeBridge([0.1, 0.5, 0.9, 0.9, None])
    model = FakeModel([
        act("write", path="../a.txt", content="1"),   # да
        act("write", path="../a.txt", content="1"),   # почти-нет
        act("write", path="../b.txt", content="1"),   # нет → блок
        act("write", path="../c.txt", content="1"),   # заменили другим → блок (0.9)
        act("write", path="../c.txt", content="1"),   # повтор после блока → мост молчит → блок
        act("finish", summary="стоп", partial=True),
    ])
    deps, _ = make_deps(model, bridge, confirm=lambda *_: True)
    run_task(cfg, deps, "ц", "s1")
    events = jev_events(Path(cfg.session.dir) / "s1")
    decisions = [e for e in events if e["kind"] == "decision"]
    assert [d["label"] for d in decisions] == ["да", "почти-нет", "нет", "нет", "недоступен"]
    assert decisions[1]["aggregates"]["near_no"] == 1
    summary = events[-1]
    assert summary["kind"] == "summary"
    assert (summary["yes"], summary["no"], summary["near_no"], summary["blocks"]) == (1, 2, 1, 3)
    # b→c и c(блок)→finish — замены; c→c — повтор
    assert summary["replaced_after_block"] == 2 and summary["retried_after_block"] == 1
    assert summary["bridge_failures"] == 1


def test_jev_ask_is_logged_and_counted_but_not_a_decision(cfg):
    bridge = FakeBridge([0.3])
    model = FakeModel([act("jev_ask", question="можно ли?"), act("finish", summary="ok")])
    deps, _ = make_deps(model, bridge, confirm=lambda *_: True)
    run_task(cfg, deps, "ц", "s1")
    events = jev_events(Path(cfg.session.dir) / "s1")
    assert [e["kind"] for e in events] == ["ask", "summary"] and events[-1]["asks"] == 1
    assert "0.30" in model.calls[1][-1]["content"]


def test_no_metrics_endpoint_exists():
    import importlib
    import pkgutil
    import sqwidix.jev
    pkg_dir = Path(sqwidix.jev.__file__).resolve().parent
    names = {m.name for m in pkgutil.walk_packages([str(pkg_dir)], "sqwidix.")}
    try:
        remote_pkg = importlib.import_module("harness_remote")
    except ModuleNotFoundError:
        remote_names: set[str] = set()
    else:
        remote_dir = Path(remote_pkg.__file__).resolve().parent
        remote_names = {m.name.replace("harness_remote.", "sqwidix.", 1) for m in pkgutil.walk_packages([str(remote_dir)], "harness_remote.")}
    all_names = names | remote_names
    # Намерение проверки: в пакете нет HTTP-сервера и эндпоинта метрик. Серверный рантайм B1 — клиентская
    # библиотека (запуск задачи в рабочем каталоге), не сервер; допущены ровно эти модули
    # (server_children — стратегия порождения детей через серверный транспорт, тоже без сетевого сервера).
    allowed = {"sqwidix.server_runtime", "sqwidix.server_model", "sqwidix.server_children", "sqwidix.server_tools"}
    assert not any("metrics" in n or "http_server" in n or ("server" in n and n not in allowed) for n in all_names)
    if remote_names:
        assert allowed <= all_names
