"""roy-watch — логика сторожа роя (фикс надзора 2026-10-17, ПЛАН-РОЯ-2026-10-17 «Фиксы надзора»).

Механика без LLM (ПД-1). Bash-обёртка `deploy/roy-watch` собирает факты по агентам (процесс,
mtime лога, соединения к мосту), а решения принимает этот модуль — поэтому вся классификация
тестируется напрямую (`backend/tests/unit/test_roy_watch_logic.py`):

- «завис» (stuck): процесс есть, но ни свежего пульса, ни роста лога, ни соединения к мосту
  → перезапуск с припиской «продолжи с места» (`restart_continue`);
- «умер» (dead): процесса нет → чистый перезапуск без приписки (`restart_clean`);
- сдавший (REPORT.md есть) и живой (есть хоть один свежий сигнал) не трогаются;
- **2 неудачных рестарта подряд → стоп + эскалация** (`escalate` один раз, дальше
  `escalated_hold` до выздоровления агента; счётчик сбрасывается, когда агент ожил).

Единый пульс (`services/heartbeat.py`, каталог `SWARMDECK_HEARTBEAT_DIR`) читается для ВСЕХ
участников: агенты, сторожа, сервисы. Свежий пульс агента — полноценный признак жизни
(наравне с логом и соединением), пульс со статусом `stuck` — признак зависания. Протухший
пульс НЕ-агента (сторож, сервис, таймер) roy-watch не перезапускает (это чужие владельцы:
supervisor, systemd) — по нему готовится эскалация (`build_service_alerts`).

Эскалация — событие в inbox почтальона (контракт тот же, что у `deploy/supervisor.py`:
`<unixts>_<seq>_<source>.json` с полями ts/source/severity/kind/subject/dedup_key/title/body)
плюс строка в alerts.jsonl. Дубль эскалации гасится состоянием (`escalated` латчится до
выздоровления), а не временем.

Модуль — только stdlib: CLI запускается системным python3 на сервере без venv
(`PYTHONPATH=<репо>/backend python3 -m swarmdeck.services.roy_watch …`), как heartbeat.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from swarmdeck.services import heartbeat

DEFAULT_STALE_SEC = 900  # как в deploy/roy-watch: лог молчит 15 минут при живом процессе — завис
DEFAULT_MAX_RESTARTS = 2  # неудачных рестарта подряд → стоп + эскалация супервизору
ESCALATION_RESET_SEC = 3 * 3600  # эскалация — не вечный стоп: через 3ч агента пробуют снова (решение владельца 2026-10-18)
SERVICE_STALE_SEC = 2400  # сторожа/сервисы стучат реже агентов (цикл supervisor'а — 30 мин + запас)
SELF_NAME = "roy-watch"

CLASSIFICATIONS = ("ok", "stuck", "dead", "done")
ACTIONS = ("skip", "restart_clean", "restart_continue", "escalate", "escalated_hold")

__all__ = [
    "ACTIONS",
    "CLASSIFICATIONS",
    "DEFAULT_MAX_RESTARTS",
    "DEFAULT_STALE_SEC",
    "SERVICE_STALE_SEC",
    "AgentObservation",
    "build_escalation_event",
    "classify",
    "load_state",
    "main",
    "plan",
    "plan_action",
    "save_state",
    "stale_service_pulses",
]


@dataclass(frozen=True)
class AgentObservation:
    """Факты об одном агенте роя, собранные bash-обёрткой (и пульс, если агент его пишет).

    `log_age_s` — возраст mtime agent.log в секундах, None — лога нет/не читается.
    `pulse_status`/`pulse_age_s` — из единого пульса (heartbeat), None — агент пульс не пишет
    (пульс необязателен: без него работают прежние признаки — лог и соединение к мосту).
    """

    name: str
    has_report: bool
    process_alive: bool
    log_age_s: float | None
    bridge_conn: int
    pulse_status: str | None = None
    pulse_age_s: float | None = None


def classify(obs: AgentObservation, *, stale_sec: float = DEFAULT_STALE_SEC) -> str:
    """ok | stuck | dead | done — решение сторожа по одному агенту.

    Приоритет: сдавший > мёртвый > зависший > живой. Пульс `stuck` от самого агента —
    прямое признание зависания; свежий пульс засчитывается как признак жизни наравне с
    ростом лога и соединением к мосту (любого свежего сигнала достаточно).
    """
    if obs.has_report:
        return "done"
    if not obs.process_alive:
        return "dead"
    if obs.pulse_status == "stuck":
        return "stuck"
    if obs.pulse_age_s is not None and obs.pulse_age_s <= stale_sec:
        return "ok"
    if obs.bridge_conn > 0:
        return "ok"
    if obs.log_age_s is not None and obs.log_age_s < stale_sec:
        return "ok"
    return "stuck"


def plan_action(
    classification: str,
    entry: dict[str, Any] | None,
    *,
    max_restarts: int = DEFAULT_MAX_RESTARTS,
    now: float | None = None,
) -> tuple[dict[str, Any], str]:
    """(новая запись состояния, действие) для одного агента.

    Запись состояния: `{"restarts": n, "escalated": bool, "escalated_at": ts}` — число подряд
    идущих неудачных рестартов и латч «эскалация уже ушла». Выздоровление (ok/done) сбрасывает оба.
    Эскалация не вечна: через ESCALATION_RESET_SEC латч снимается и агента пробуют снова —
    «нужен супервизор» ночью означает «никто не придёт», агент не должен умирать навсегда.
    Действия: skip | restart_clean (умер) | restart_continue (завис) | escalate (первый раз
    после max_restarts неудач) | escalated_hold (уже эскалировано — молчим, не трогаем).
    """
    if classification not in CLASSIFICATIONS:
        raise ValueError(f"неизвестная классификация: {classification!r}")
    restarts = int(entry.get("restarts", 0)) if isinstance(entry, dict) else 0
    escalated = bool(entry.get("escalated", False)) if isinstance(entry, dict) else False
    escalated_at = entry.get("escalated_at") if isinstance(entry, dict) else None
    if classification in ("ok", "done"):
        return {"restarts": 0, "escalated": False}, "skip"
    if escalated and isinstance(escalated_at, int | float) and now is not None and now - escalated_at >= ESCALATION_RESET_SEC:
        restarts, escalated, escalated_at = 0, False, None  # эскалация протухла — даём ещё одну серию рестартов
    if restarts >= max_restarts:
        stamp = time.time() if now is None else now
        return {"restarts": restarts, "escalated": True, "escalated_at": stamp}, "escalated_hold" if escalated else "escalate"
    action = "restart_clean" if classification == "dead" else "restart_continue"
    return {"restarts": restarts + 1, "escalated": False}, action


def build_escalation_event(
    *,
    name: str,
    reason: str,
    now: float,
    source: str = SELF_NAME,
    severity: str = "crit",
    kind: str = "agent",
) -> dict[str, Any]:
    """Событие эскалации для inbox почтальона — тот же контракт, что пишет deploy/supervisor.py."""
    return {
        "ts": now,
        "source": source,
        "severity": severity,
        "kind": kind,
        "subject": name,
        "dedup_key": f"{kind}:{name}",
        "title": f"[{severity}] {kind}:{name}",
        "body": reason,
    }


def load_state(path: Path) -> dict[str, Any]:
    """Состояние сторожа (счётчики рестартов и латчи эскалаций). Битый/отсутствующий — с нуля."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Атомарная запись состояния (tmp + os.replace): читатель не видит половину файла."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, ensure_ascii=False))
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_pulses(
    heartbeat_dir: Path | None,
    *,
    max_age_s: float,
    now: float,
) -> dict[str, heartbeat.Pulse]:
    """Пульсы всех участников из единого каталога; без каталога/сбой — пусто (пульс необязателен)."""
    if heartbeat_dir is None:
        return {}
    try:
        from datetime import UTC, datetime

        moment = datetime.fromtimestamp(now, tz=UTC)
        return {p.name: p for p in heartbeat.read_all(max_age_s, directory=Path(heartbeat_dir), now=moment)}
    except Exception:  # noqa: BLE001 — наблюдение не должно ломать сторожа
        return {}


def stale_service_pulses(
    pulses: dict[str, heartbeat.Pulse],
    agent_names: set[str],
    *,
    self_name: str = SELF_NAME,
) -> list[heartbeat.Pulse]:
    """Протухшие пульсы НЕ-агентов (сторожа, сервисы, таймеры): roy-watch их не перезапускает,
    а эскалирует (сломанный supervisor виден именно так — по отсутствию его пульса)."""
    out = []
    for name, pulse in sorted(pulses.items()):
        if name == self_name or name in agent_names:
            continue
        if pulse.stale:
            out.append(pulse)
    return out


def _write_events(
    events: list[dict[str, Any]],
    *,
    postman_inbox: Path | None,
    alerts_file: Path | None,
) -> None:
    """Эскалации: всегда строкой в alerts.jsonl, плюс файлом в inbox почтальона, если каталог есть
    (та же схема, что у deploy/supervisor.py: `<unixts>_<seq>_<source>.json`)."""
    if not events:
        return
    for event in events:
        if alerts_file is not None:
            try:
                Path(alerts_file).parent.mkdir(parents=True, exist_ok=True)
                with open(alerts_file, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, ensure_ascii=False) + "\n")
            except OSError:
                pass
    if postman_inbox is not None and Path(postman_inbox).is_dir():
        for seq, event in enumerate(events, 1):
            try:
                out = Path(postman_inbox) / f"{int(event['ts'])}_{seq:03d}_{event['source']}.json"
                out.write_text(json.dumps(event, ensure_ascii=False, indent=1), encoding="utf-8")
            except OSError:
                pass


def plan(
    agents: list[AgentObservation],
    *,
    state: dict[str, Any],
    pulses: dict[str, heartbeat.Pulse] | None = None,
    stale_sec: float = DEFAULT_STALE_SEC,
    max_restarts: int = DEFAULT_MAX_RESTARTS,
    now: float | None = None,
    self_name: str = SELF_NAME,
) -> tuple[dict[str, Any], list[dict[str, str]], list[dict[str, Any]]]:
    """Один проход сторожа: (новое состояние, действия по агентам, события эскалаций).

    Действие по агенту: {"name", "action", "reason"} — reason человекочитаемый, для журнала.
    Эскалации (2 неудачных рестарта агента; протухший пульс сторожа/сервиса) возвращаются
    событиями контракта почтальона — пишет их CLI/bash-сторона.
    """
    moment = time.time() if now is None else now
    pulses = pulses or {}
    agents_state = state.setdefault("agents", {})
    services_state = state.setdefault("services", {})
    actions: list[dict[str, str]] = []
    events: list[dict[str, Any]] = []
    for raw_obs in agents:
        pulse = pulses.get(raw_obs.name)
        obs = raw_obs if pulse is None or pulse.error else replace(
            raw_obs, pulse_status=pulse.status, pulse_age_s=pulse.age_s
        )
        cls = classify(obs, stale_sec=stale_sec)
        if cls == "dead":
            reason = "умер (нет процесса, нет REPORT)"
        elif cls == "stuck":
            details = []
            if obs.pulse_status == "stuck":
                details.append("пульс сообщает stuck")
            if obs.log_age_s is None:
                details.append("лога нет")
            elif obs.log_age_s >= stale_sec:
                details.append(f"лог молчит {int(obs.log_age_s)}с")
            if obs.bridge_conn <= 0:
                details.append("к мосту не подключён")
            reason = "завис (" + ", ".join(details or ["нет свежих сигналов"]) + ")"
        else:
            reason = "сдал (REPORT есть)" if cls == "done" else "жив"
        entry, action = plan_action(cls, agents_state.get(obs.name), max_restarts=max_restarts, now=moment)
        agents_state[obs.name] = entry
        if action == "escalate":
            events.append(build_escalation_event(
                name=obs.name, now=moment,
                reason=f"roy-watch: {obs.name} {reason}; {max_restarts} рестарта не помогли — "
                       f"перезапуски прекращены, нужен супервизор",
            ))
        actions.append({"name": obs.name, "action": action, "reason": reason})
    agent_names = {obs.name for obs in agents}
    for pulse in stale_service_pulses(pulses, agent_names, self_name=self_name):
        entry = services_state.setdefault(pulse.name, {})
        if entry.get("escalated"):
            continue
        entry["escalated"] = True
        age = "?" if pulse.age_s is None else f"{int(pulse.age_s)}с"
        events.append(build_escalation_event(
            name=pulse.name, now=moment, kind="service",
            reason=f"roy-watch: пульс участника «{pulse.name}» протух ({age} без стука"
                   + (f", ошибка файла: {pulse.error}" if pulse.error else "")
                   + ") — перезапуск не мой, эскалация супервизору",
        ))
    for name in list(services_state):
        pulse = pulses.get(name)
        if pulse is not None and not pulse.stale:
            services_state[name] = {}  # участник ожил — латч эскалации снимается
    return state, actions, events


def _parse_observation(raw: Any) -> AgentObservation:
    """Одна запись --agents-json → AgentObservation; битая запись — ошибка, а не молчание."""
    if not isinstance(raw, dict):
        raise ValueError("агент — объект")
    name = raw.get("name")
    heartbeat._check_name(name)  # то же правило имён, что у пульсов
    log_age = raw.get("log_age_s")
    pulse_age = raw.get("pulse_age_s")
    return AgentObservation(
        name=name,
        has_report=bool(raw.get("has_report")),
        process_alive=bool(raw.get("process_alive")),
        log_age_s=None if log_age is None else float(log_age),
        bridge_conn=int(raw.get("bridge_conn") or 0),
        pulse_status=raw.get("pulse_status") if raw.get("pulse_status") in heartbeat.STATUSES else None,
        pulse_age_s=None if pulse_age is None else float(pulse_age),
    )


def main(argv: list[str] | None = None) -> int:
    """CLI для deploy/roy-watch: `plan` читает факты JSON'ом, отвечает TSV `name<TAB>action<TAB>reason`,
    состояние хранит в --state-file, эскалации пишет в --alerts-file и --postman-inbox (если каталог есть),
    свой пульс пишет в --heartbeat-dir (если задан)."""
    parser = argparse.ArgumentParser(prog="swarmdeck.services.roy_watch", description="Логика сторожа roy-watch")
    sub = parser.add_subparsers(dest="cmd", required=True)
    plan_cmd = sub.add_parser("plan", help="спланировать действия по агентам (TSV в stdout)")
    plan_cmd.add_argument("--agents-json", required=True, help="JSON-массив наблюдений за агентами")
    plan_cmd.add_argument("--state-file", required=True)
    plan_cmd.add_argument("--heartbeat-dir", default=os.environ.get("SWARMDECK_HEARTBEAT_DIR", ""))
    plan_cmd.add_argument("--stale-sec", type=float, default=DEFAULT_STALE_SEC)
    plan_cmd.add_argument("--max-restarts", type=int, default=DEFAULT_MAX_RESTARTS)
    plan_cmd.add_argument("--postman-inbox", default="")
    plan_cmd.add_argument("--alerts-file", default="")
    plan_cmd.add_argument("--self-name", default=SELF_NAME)
    args = parser.parse_args(argv)
    if args.cmd == "plan":
        try:
            agents = [_parse_observation(raw) for raw in json.loads(args.agents_json)]
        except (ValueError, TypeError) as exc:
            print(f"roy-watch: битый --agents-json: {exc}", file=sys.stderr)
            return 2
        now = time.time()
        heartbeat_dir = Path(args.heartbeat_dir) if args.heartbeat_dir else None
        pulses = read_pulses(heartbeat_dir, max_age_s=max(args.stale_sec, SERVICE_STALE_SEC), now=now)
        state, actions, events = plan(
            agents, state=load_state(Path(args.state_file)), pulses=pulses,
            stale_sec=args.stale_sec, max_restarts=args.max_restarts,
            now=now, self_name=args.self_name,
        )
        save_state(Path(args.state_file), state)
        _write_events(
            events,
            postman_inbox=Path(args.postman_inbox) if args.postman_inbox else None,
            alerts_file=Path(args.alerts_file) if args.alerts_file else None,
        )
        if heartbeat_dir is not None:
            summary = f"агентов {len(agents)}, эскалаций {len(events)}"
            heartbeat.try_beat(args.self_name, "alive", summary, directory=heartbeat_dir)
        for row in actions:
            print(f"{row['name']}\t{row['action']}\t{row['reason']}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
