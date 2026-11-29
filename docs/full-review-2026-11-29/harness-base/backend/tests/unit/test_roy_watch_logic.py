"""roy-watch: классификация «завис/умер/жив/сдал», счётчик неудачных рестартов (2 → стоп +
эскалация), единый пульс (агенты читаются из него, протухшие сторожа/сервисы эскалируются),
контракт события почтальона и CLI `plan`. Чистые функции + файлы в tmp_path; сеть и БД не нужны."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from swarmdeck.services import heartbeat, roy_watch
from swarmdeck.services.roy_watch import AgentObservation

NOW_TS = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC).timestamp()
NOW = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC)


def obs(name="roy-x", **kw):
    base = {"has_report": False, "process_alive": True, "log_age_s": 10.0, "bridge_conn": 1}
    return AgentObservation(name=name, **(base | kw))


# ── classify: завис vs умер vs жив vs сдал ────────────────────────────────────


def test_done_agent_is_never_touched():
    assert roy_watch.classify(obs(has_report=True, process_alive=False, log_age_s=None, bridge_conn=0)) == "done"


def test_dead_when_no_process_regardless_of_pulse():
    assert roy_watch.classify(obs(process_alive=False, log_age_s=5, bridge_conn=3)) == "dead"
    # свежий пульс без процесса — не воскрешает: писать мог зависший до смерти, решает процесс
    assert roy_watch.classify(obs(process_alive=False, pulse_status="alive", pulse_age_s=1.0)) == "dead"


def test_alive_on_any_single_fresh_signal():
    assert roy_watch.classify(obs()) == "ok"                                  # свежий лог + мост
    assert roy_watch.classify(obs(log_age_s=899.9, bridge_conn=0)) == "ok"    # лог свежий, моста нет
    assert roy_watch.classify(obs(log_age_s=5000.0, bridge_conn=2)) == "ok"   # мост есть, лог молчит
    assert roy_watch.classify(obs(log_age_s=5000.0, bridge_conn=0, pulse_age_s=30.0)) == "ok"  # пульс свежий


def test_stuck_when_process_alive_but_everything_silent():
    assert roy_watch.classify(obs(log_age_s=901.0, bridge_conn=0)) == "stuck"
    assert roy_watch.classify(obs(log_age_s=None, bridge_conn=0)) == "stuck"  # лога вообще нет


def test_agent_own_pulse_stuck_is_a_confession():
    assert roy_watch.classify(obs(pulse_status="stuck", pulse_age_s=20.0, bridge_conn=1)) == "stuck"


def test_stale_pulse_is_not_a_sign_of_life():
    assert roy_watch.classify(obs(log_age_s=5000.0, bridge_conn=0, pulse_age_s=2000.0)) == "stuck"


def test_stale_sec_is_a_parameter():
    assert roy_watch.classify(obs(log_age_s=100.0, bridge_conn=0), stale_sec=60) == "stuck"
    assert roy_watch.classify(obs(log_age_s=100.0, bridge_conn=0), stale_sec=200) == "ok"


# ── plan_action: 2 неудачных рестарта → стоп + эскалация ──────────────────────


def test_dead_gets_clean_restart_stuck_gets_continue():
    assert roy_watch.plan_action("dead", None)[1] == "restart_clean"
    assert roy_watch.plan_action("stuck", None)[1] == "restart_continue"


def test_two_failed_restarts_then_escalate_once_then_hold():
    entry, action = roy_watch.plan_action("stuck", None)
    assert action == "restart_continue" and entry == {"restarts": 1, "escalated": False}
    entry, action = roy_watch.plan_action("stuck", entry)
    assert action == "restart_continue" and entry["restarts"] == 2
    entry, action = roy_watch.plan_action("stuck", entry)
    assert action == "escalate"
    assert entry["restarts"] == 2 and entry["escalated"] is True and isinstance(entry["escalated_at"], float)
    entry, action = roy_watch.plan_action("dead", entry)  # и «умер» после — уже не трогаем
    assert action == "escalated_hold" and entry["restarts"] == 2


def test_escalation_auto_resets_after_three_hours():
    """Эскалация — не вечный стоп: через 3 часа агента пробуют снова (решение владельца 2026-10-18)."""
    t0 = 1_000_000.0
    entry = {"restarts": 2, "escalated": True, "escalated_at": t0}
    _entry, action = roy_watch.plan_action("dead", entry, now=t0 + 3600)
    assert action == "escalated_hold"  # час спустя — ещё держим
    entry, action = roy_watch.plan_action("dead", entry, now=t0 + roy_watch.ESCALATION_RESET_SEC + 1)
    assert action == "restart_clean" and entry == {"restarts": 1, "escalated": False}  # пора — новая серия рестартов


def test_recovery_resets_the_counter_and_the_latch():
    entry, action = roy_watch.plan_action("ok", {"restarts": 2, "escalated": True})
    assert action == "skip" and entry == {"restarts": 0, "escalated": False}
    entry, action = roy_watch.plan_action("dead", entry)  # после выздоровления рестарт снова разрешён
    assert action == "restart_clean" and entry["restarts"] == 1


def test_max_restarts_is_a_parameter():
    entry, action = roy_watch.plan_action("dead", {"restarts": 0, "escalated": False}, max_restarts=1)
    assert action == "restart_clean"
    _entry, action = roy_watch.plan_action("dead", entry, max_restarts=1)
    assert action == "escalate"


def test_unknown_classification_rejected():
    with pytest.raises(ValueError):
        roy_watch.plan_action("sleeping", None)


# ── plan: пульсы агентов, эскалации, сервисы ──────────────────────────────────


def pulse(name, *, age=10.0, status="alive", stale=False, error=None):
    return heartbeat.Pulse(name=name, ts=NOW, status=status, note="", pid=1, age_s=age, stale=stale, error=error)


def test_plan_merges_agent_pulses_into_classification():
    agents = [obs("roy-a", log_age_s=9999.0, bridge_conn=0)]  # без пульса был бы stuck
    _state, actions, events = roy_watch.plan(agents, state={}, pulses={"roy-a": pulse("roy-a")}, now=NOW_TS)
    assert [(a["name"], a["action"]) for a in actions] == [("roy-a", "skip")]
    assert events == []


def test_plan_restarts_and_escalates_with_events():
    agents = [obs("roy-b", process_alive=False, log_age_s=None, bridge_conn=0)]
    state: dict = {}
    _s, actions, events = roy_watch.plan(agents, state=state, now=NOW_TS)
    assert actions[0]["action"] == "restart_clean" and events == []
    _s, actions, events = roy_watch.plan(agents, state=state, now=NOW_TS + 300)
    assert actions[0]["action"] == "restart_clean" and events == []
    _s, actions, events = roy_watch.plan(agents, state=state, now=NOW_TS + 600)
    assert actions[0]["action"] == "escalate"
    assert len(events) == 1 and events[0]["subject"] == "roy-b" and events[0]["source"] == "roy-watch"
    assert events[0]["severity"] == "crit" and "2 рестарта не помогли" in events[0]["body"]
    _s, actions, events = roy_watch.plan(agents, state=state, now=NOW_TS + 900)
    assert actions[0]["action"] == "escalated_hold" and events == []  # эскалация не дублируется


def test_plan_escalates_stale_service_pulses_but_not_agents_or_self():
    agents = [obs("roy-c")]
    pulses = {
        "roy-c": pulse("roy-c"),                             # агент — не сервисная эскалация
        "roy-watch": pulse("roy-watch", stale=True, age=9999.0),  # себя не эскалируем
        "supervisor": pulse("supervisor", stale=True, age=9999.0),
        "scheduler": pulse("scheduler"),                     # свежий — молчим
    }
    state: dict = {}
    _s, _actions, events = roy_watch.plan(agents, state=state, pulses=pulses, now=NOW_TS)
    assert [e["subject"] for e in events] == ["supervisor"] and events[0]["kind"] == "service"
    # латч: повторный проход молчит; свежий пульс снимает латч
    _s, _a, events = roy_watch.plan(agents, state=state, pulses=pulses, now=NOW_TS + 300)
    assert events == []
    pulses["supervisor"] = pulse("supervisor")
    _s, _a, events = roy_watch.plan(agents, state=state, pulses=pulses, now=NOW_TS + 600)
    assert events == [] and state["services"]["supervisor"] == {}


def test_plan_reasons_are_human_readable():
    _s, actions, _e = roy_watch.plan(
        [obs("roy-d", log_age_s=1500.0, bridge_conn=0), obs("roy-e", process_alive=False, log_age_s=None)],
        state={}, now=NOW_TS)
    assert "завис" in actions[0]["reason"] and "1500" in actions[0]["reason"]
    assert "умер" in actions[1]["reason"]


# ── события, состояние, CLI ───────────────────────────────────────────────────


def test_escalation_event_matches_supervisor_contract():
    event = roy_watch.build_escalation_event(name="roy-z", reason="причина", now=NOW_TS)
    assert event["source"] == "roy-watch" and event["severity"] == "crit"
    assert event["dedup_key"] == "agent:roy-z" and event["title"] == "[crit] agent:roy-z"
    assert event["body"] == "причина" and event["ts"] == NOW_TS


def test_state_roundtrip_and_corrupt_state(tmp_path):
    path = tmp_path / "state.json"
    roy_watch.save_state(path, {"agents": {"roy-x": {"restarts": 1, "escalated": False}}})
    assert roy_watch.load_state(path)["agents"]["roy-x"]["restarts"] == 1
    path.write_text("{битый json", encoding="utf-8")
    assert roy_watch.load_state(path) == {}
    assert roy_watch.load_state(tmp_path / "нет-файла.json") == {}


def test_cli_plan_restart_and_escalation_files(tmp_path):
    heartbeat_dir = tmp_path / "hb"
    heartbeat.beat("supervisor", "alive", directory=heartbeat_dir)  # «сейчас» CLI — реальное время
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    agents = [
        {"name": "roy-ok", "has_report": False, "process_alive": True, "log_age_s": 5, "bridge_conn": 1},
        {"name": "roy-dead", "has_report": False, "process_alive": False, "log_age_s": None, "bridge_conn": 0},
        {"name": "roy-done", "has_report": True, "process_alive": False, "log_age_s": None, "bridge_conn": 0},
    ]
    argv = [
        "plan", "--agents-json", json.dumps(agents),
        "--state-file", str(tmp_path / "state.json"),
        "--heartbeat-dir", str(heartbeat_dir),
        "--postman-inbox", str(inbox),
        "--alerts-file", str(tmp_path / "alerts.jsonl"),
    ]
    assert roy_watch.main(argv) == 0  # первый проход — рестарт мёртвого
    assert roy_watch.main(argv) == 0  # второй
    assert roy_watch.main(argv) == 0  # третий — эскалация
    events = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(inbox.glob("*.json"))]
    assert [e["subject"] for e in events] == ["roy-dead"]
    assert "умер" in events[0]["body"] and "эскалация" not in events[0]["title"].lower()
    lines = (tmp_path / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1  # и в jsonl ровно одна строка (дедуп по латчу, не по времени)
    own = heartbeat.read_all(3600, directory=heartbeat_dir)
    assert "roy-watch" in [p.name for p in own]  # сторож пишет свой пульс


def test_cli_plan_tsv_and_bad_json(tmp_path, capsys):
    agents = [{"name": "roy-h", "has_report": False, "process_alive": False, "log_age_s": None, "bridge_conn": 0}]
    rc = roy_watch.main(["plan", "--agents-json", json.dumps(agents),
                         "--state-file", str(tmp_path / "s.json")])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("roy-h\trestart_clean\t") and "умер" in out
    assert roy_watch.main(["plan", "--agents-json", "[{битый",
                           "--state-file", str(tmp_path / "s.json")]) == 2
