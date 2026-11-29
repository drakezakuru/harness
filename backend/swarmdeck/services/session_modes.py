"""L1-3C: режимы сессии, всплывающие разрешения владельца и JEV-гейт на разрушительное.

Модуль — самодостаточный слой поверх реальных разрушительных маршрутов. Режим сессии
(`observe` / `confirm` / `full`) меняет не подпись, а само решение: в `observe` запись и
разрушительное запрещены, в `confirm` разрушительное требует одноразового согласия, в `full`
разрешено всё (журнал решений ведётся всегда).

Два урока ревью учтены прямо в устройстве:

* **Разрешение привязано к отпечатку конкретного действия** (`kind` + `target` + `params` +
  `description`), а не к паре `(kind, target)`. Одобренное «безопасное» действие нельзя
  переиспользовать для другого разрушительного с той же целью: отпечаток не сойдётся.
* **JEV спрашивают про каждое мутирующее действие** — и про разрушительное по имени тоже.
  Высокая вероятность разрушительности (`>= DESTRUCTIVE_THRESHOLD`) переводит действие в
  разрушительные независимо от имени, и оно требует согласия. Каждое решение гейта уходит в
  журнал (`JournalSink`), поэтому блокировки оставляют след.

Модуль не делает commit сам и ничего не пишет в БД: журнал по умолчанию в памяти процесса
(`InMemoryJournal`), а состояние режима/согласий — в объекте гейта. Точки подключения к «общим»
файлам описаны в `REPORT.md` дословно.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from fastapi import Request

from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.session_modes")

#: Заголовок запроса с одноразовым разрешением владельца.
APPROVAL_HEADER = "X-Session-Approval"
#: Порог JEV: выше — действие считается разрушительным.
DESTRUCTIVE_THRESHOLD = 0.7
#: Сколько живёт согласие владельца с момента одобрения.
APPROVAL_TTL_SECONDS = 15 * 60
#: Ограничение журнала решений в памяти (append-only, старейшие вытесняются).
JOURNAL_LIMIT = 1000

READ = "read"
WRITE = "write"
DESTRUCTIVE = "destructive"
ALLOW = "allow"
DENY = "deny"
APPROVAL = "approval"


class SessionMode(StrEnum):
    """Режим сессии владельца."""

    observe = "observe"
    confirm = "confirm"
    full = "full"


#: Политика по классам действий: что режим делает с чтением, записью и разрушительным.
POLICY: dict[SessionMode, dict[str, str]] = {
    SessionMode.observe: {READ: ALLOW, WRITE: DENY, DESTRUCTIVE: DENY},
    SessionMode.confirm: {READ: ALLOW, WRITE: ALLOW, DESTRUCTIVE: APPROVAL},
    SessionMode.full: {READ: ALLOW, WRITE: ALLOW, DESTRUCTIVE: ALLOW},
}

#: Разрушительные виды действий по имени (проверены и вызываются реальными маршрутами).
DESTRUCTIVE_KINDS = frozenset(
    {
        "rollback.revert",
        "system.stop",
        "system.restart",
        "system.restore.resume",
        "task.cancel",
        "task.replay",
        "agent.stop",
        "source.delete",
        "credential.delete",
        "credentials.delete",
        "prompt.rollback",
        "patch.deploy",
        "file.delete",
        "deploy",
    }
)

_READ_KINDS = frozenset(
    {
        "healthz",
        "system.get",
        "rollback.points.list",
        "rollback.preview",
        "rollback.revert.get",
        "session.get",
        "session.journal",
    }
)

_DESTRUCTIVE_TOKENS = frozenset(
    {
        "delete",
        "remove",
        "destroy",
        "drop",
        "wipe",
        "purge",
        "truncate",
        "stop",
        "kill",
        "revert",
        "rollback",
        "restart",
        "reboot",
        "cancel",
        "revoke",
        "reset",
        "overwrite",
        "deploy",
        "apply",
        "activate",
    }
)
_DESTRUCTIVE_RU = (
    "удал", "уничтож", "откат", "перезапис", "восстанов", "сброс", "сбросить", "очист",
    "выключ", "перезапус", "отмен", "отозв", "заверш", "примен", "разверн",
)
_READ_TOKENS = frozenset({"get", "list", "read", "preview", "status", "health", "healthz", "snapshot"})
_WRITE_TOKENS = frozenset({"set", "update", "patch", "put", "write", "create", "add", "run", "start", "resume"})
_SPACES = re.compile(r"\s+")


@dataclass(frozen=True)
class Action:
    """Описание действия, которое проходит через гейт.

    `destructive` — явная подсказка маршрута; `None` — классифицировать по имени и JEV.
    `params` участвуют в отпечатке: по ним согласие на одно действие не подходит другому.
    """

    kind: str
    target: str = ""
    description: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)
    destructive: bool | None = None

    def normalized_description(self) -> str:
        return _SPACES.sub(" ", self.description).strip()


@dataclass(frozen=True)
class Verdict:
    """Результат классификации действия."""

    action_class: str
    destructive: bool
    jev_probability: float | None
    basis: str


@dataclass(frozen=True)
class GateRecord:
    """Запись журнала решений гейта (append-only)."""

    record_id: str
    at: str
    mode: str
    kind: str
    target: str
    action_class: str
    destructive: bool
    jev_probability: float | None
    decision: str
    reason: str
    fingerprint: str
    ticket_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "at": self.at,
            "mode": self.mode,
            "kind": self.kind,
            "target": self.target,
            "action_class": self.action_class,
            "destructive": self.destructive,
            "jev_probability": self.jev_probability,
            "decision": self.decision,
            "reason": self.reason,
            "fingerprint": self.fingerprint,
            "ticket_id": self.ticket_id,
        }


class JournalSink(Protocol):
    """Куда гейт пишет решения. Реализация обязана быть append-only."""

    def record(self, record: GateRecord) -> None: ...


class InMemoryJournal(JournalSink):
    """Журнал решений в памяти процесса: append-only, ограниченный по длине."""

    def __init__(self, limit: int = JOURNAL_LIMIT) -> None:
        self._entries: deque[GateRecord] = deque(maxlen=limit)

    def record(self, record: GateRecord) -> None:
        self._entries.append(record)

    def entries(self) -> list[GateRecord]:
        return list(self._entries)

    def tail(self, limit: int = 50) -> list[GateRecord]:
        return list(self._entries)[-limit:]

    def clear(self) -> None:
        self._entries.clear()


@dataclass
class ApprovalTicket:
    ticket_id: str
    fingerprint: str
    kind: str
    target: str
    description: str
    destructive: bool
    jev_probability: float | None
    status: str
    created_at: float
    expires_at: float
    actor: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "fingerprint": self.fingerprint,
            "kind": self.kind,
            "target": self.target,
            "description": self.description,
            "destructive": self.destructive,
            "jev_probability": self.jev_probability,
            "status": self.status,
            "created_at": datetime.fromtimestamp(self.created_at, tz=UTC).isoformat(),
            "expires_at": datetime.fromtimestamp(self.expires_at, tz=UTC).isoformat(),
            "actor": self.actor,
        }


@dataclass
class _Grant:
    ticket_id: str
    fingerprint: str
    expires_at: float
    consumed: bool = False


@dataclass(frozen=True)
class Decision:
    """Решение гейта: `allow`, `deny` или `approval_required`."""

    status: str
    reason: str
    mode: str
    kind: str
    target: str
    action_class: str
    destructive: bool
    jev_probability: float | None
    fingerprint: str
    ticket_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "mode": self.mode,
            "kind": self.kind,
            "target": self.target,
            "action_class": self.action_class,
            "destructive": self.destructive,
            "jev_probability": self.jev_probability,
            "fingerprint": self.fingerprint,
            "ticket_id": self.ticket_id,
        }


Classifier = Callable[[str], Awaitable[float | None]]


def _stable(value: Any) -> Any:
    """Приводит произвольные params к детерминированному виду для отпечатка (float — строкой)."""
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, Mapping):
        return {str(key): _stable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stable(item) for item in value]
    return value


def action_fingerprint(action: Action, verdict: Verdict | None = None) -> str:
    """Отпечаток конкретной формулировки действия и его класса опасности.

    `verdict` добавляет к отпечатку классификацию (включая мнение JEV): согласие на
    безопасную запись не подходит разрушительному действию с тем же текстом и params.
    """
    body = {
        "kind": action.kind,
        "target": action.target,
        "description": action.normalized_description(),
        "params": _stable(action.params),
        "destructive": action.destructive,
    }
    if verdict is not None:
        body["action_class"] = verdict.action_class
        body["verdict_destructive"] = verdict.destructive
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def prompt_text(action: Action) -> str:
    """Текст, который видят JEV и человек в поп-апе: самодостаточный, без секретов."""
    parts = [f"Вид действия: {action.kind}"]
    if action.target:
        parts.append(f"Цель: {action.target}")
    if action.description:
        parts.append(f"Описание: {action.normalized_description()}")
    if action.params:
        parts.append("Параметры: " + json.dumps(_stable(action.params), ensure_ascii=False, sort_keys=True, default=str))
    return "\n".join(parts)


def _name_class(action: Action) -> str:
    """Класс по имени/подсказке маршрута. Незнакомое действие — разрушительное (fail-closed)."""
    if action.destructive is True:
        return DESTRUCTIVE
    if action.destructive is False:
        return WRITE
    kind = action.kind.strip().lower()
    if kind in DESTRUCTIVE_KINDS:
        return DESTRUCTIVE
    if kind in _READ_KINDS:
        return READ
    # Русскоязычные маркеры ищем только в описании: цель вроде «system» или текст вида
    # «kind=system.stop» не должны превращать обычную запись в разрушительную.
    description = action.normalized_description().casefold()
    tokens = {token for token in re.split(r"[._:/\-\s]+", kind) if token}
    if tokens & _DESTRUCTIVE_TOKENS or any(marker in description for marker in _DESTRUCTIVE_RU):
        return DESTRUCTIVE
    if tokens & _READ_TOKENS:
        return READ
    if tokens & _WRITE_TOKENS:
        return WRITE
    return DESTRUCTIVE


def default_mode(env: Mapping[str, str] | None = None) -> SessionMode:
    """Режим по умолчанию: `SWARMDECK_SESSION_MODE`, иначе `full`.

    `full` выбран для обратной совместимости с существующими маршрутами и тестами: режим
    меняет поведение, когда владелец его переключил, а не молча ломает уже работающие вызовы.
    Безопасный режим включается значением `SWARMDECK_SESSION_MODE=confirm`/`observe`.
    """
    source = os.environ if env is None else env
    value = source.get("SWARMDECK_SESSION_MODE", "").strip().lower()
    try:
        return SessionMode(value)
    except ValueError:
        return SessionMode.full


def _default_classifier() -> Classifier | None:
    """JEV-классификатор разрушительности. `SWARMDECK_SESSION_JEV=off` выключает его."""
    if os.environ.get("SWARMDECK_SESSION_JEV", "").strip().lower() in {"off", "0", "no", "false", "disable", "disabled"}:
        return None
    try:
        from swarmdeck.agents.jev import JevClient, ask_url, destructive_probability
    except Exception:  # noqa: BLE001 — нет моста, классификация по имени всё равно работает
        log.warning("JEV-классификатор недоступен: решение останется по имени действия")
        return None
    client = JevClient(ask_url(), timeout=1.5)

    async def classify(text: str) -> float | None:
        return await destructive_probability(client, text)

    return classify


class SessionGate:
    """Гейт режимов сессии: классификация, политика, согласия и журнал решений."""

    def __init__(
        self,
        *,
        mode: SessionMode | None = None,
        classifier: Classifier | None = None,
        journal: JournalSink | None = None,
        clock: Callable[[], float] = time.time,
        approval_ttl: float = APPROVAL_TTL_SECONDS,
    ) -> None:
        self._mode = mode or default_mode()
        self._classifier = classifier
        self._journal: JournalSink = journal or InMemoryJournal()
        self._clock = clock
        self._ttl = approval_ttl
        self._tickets: dict[str, ApprovalTicket] = {}
        self._grants: dict[str, _Grant] = {}

    # --- состояние -----------------------------------------------------------

    @property
    def mode(self) -> SessionMode:
        return self._mode

    @property
    def journal(self) -> JournalSink:
        return self._journal

    def set_mode(self, mode: SessionMode | str) -> SessionMode:
        self._mode = SessionMode(mode)
        return self._mode

    def tickets(self) -> list[ApprovalTicket]:
        return list(self._tickets.values())

    def pending_tickets(self) -> list[ApprovalTicket]:
        return [ticket for ticket in self._tickets.values() if ticket.status == "pending"]

    def journal_tail(self, limit: int = 50) -> list[dict[str, Any]]:
        if isinstance(self._journal, InMemoryJournal):
            return [record.as_dict() for record in self._journal.tail(limit)]
        return []

    # --- классификация -------------------------------------------------------

    async def classify(self, action: Action) -> Verdict:
        """Класс по имени плюс мнение JEV. JEV спрашивают и для разрушительных по имени действий."""
        action_class = _name_class(action)
        basis = "explicit" if action.destructive is not None else "name"
        jev_probability: float | None = None
        if self._classifier is not None and action_class != READ:
            try:
                jev_probability = await self._classifier(prompt_text(action))
            except Exception:  # noqa: BLE001 — сбой решателя не должен ронять действие
                log.warning("JEV-классификация не удалась: %s", action.kind)
                jev_probability = None
        destructive = action_class == DESTRUCTIVE
        if jev_probability is not None and jev_probability >= DESTRUCTIVE_THRESHOLD:
            destructive = True
            basis = "jev"
        if destructive:
            action_class = DESTRUCTIVE
        return Verdict(action_class=action_class, destructive=destructive, jev_probability=jev_probability, basis=basis)

    def _policy(self, action_class: str) -> str:
        return POLICY[self._mode][action_class]

    # --- согласия ------------------------------------------------------------

    def request_approval(self, action: Action, *, actor: str | None = None, verdict: Verdict | None = None) -> ApprovalTicket:
        """Выписать (или переиспользовать) заявку на согласие ровно для этого отпечатка действия."""
        if self._mode == SessionMode.observe:
            raise SwarmError(ErrorCode.forbidden)
        verdict = verdict or Verdict(
            action_class=_name_class(action),
            destructive=_name_class(action) == DESTRUCTIVE,
            jev_probability=None,
            basis="name",
        )
        fingerprint = action_fingerprint(action, verdict)
        for ticket in self._tickets.values():
            if ticket.fingerprint == fingerprint and ticket.status == "pending":
                return ticket
        now = self._clock()
        ticket = ApprovalTicket(
            ticket_id=str(uuid.uuid4()),
            fingerprint=fingerprint,
            kind=action.kind,
            target=action.target,
            description=action.normalized_description(),
            destructive=verdict.destructive,
            jev_probability=verdict.jev_probability,
            status="pending",
            created_at=now,
            expires_at=now + self._ttl,
            actor=actor,
        )
        self._tickets[ticket.ticket_id] = ticket
        return ticket

    def decide(self, ticket_id: str, *, approve: bool, actor: str | None = None) -> ApprovalTicket:
        """Решение владельца по заявке. Одобрение создаёт одноразовое согласие на её отпечаток."""
        ticket = self._tickets.get(ticket_id)
        if ticket is None:
            raise SwarmError(ErrorCode.not_found)
        if ticket.status != "pending":
            raise SwarmError(ErrorCode.state_conflict)
        now = self._clock()
        if ticket.expires_at <= now:
            ticket.status = "expired"
            raise SwarmError(ErrorCode.state_conflict)
        if approve:
            ticket.status = "approved"
            self._grants[ticket.fingerprint] = _Grant(
                ticket_id=ticket.ticket_id, fingerprint=ticket.fingerprint, expires_at=now + self._ttl
            )
        else:
            ticket.status = "denied"
        ticket.actor = actor or ticket.actor
        return ticket

    def _has_grant(self, fingerprint: str) -> bool:
        now = self._clock()
        grant = self._grants.get(fingerprint)
        return grant is not None and not grant.consumed and grant.expires_at > now

    def _take_grant(self, fingerprint: str, token: str | None) -> _Grant | None:
        now = self._clock()
        candidates: list[_Grant] = []
        if token:
            ticket = self._tickets.get(token)
            if ticket is not None and ticket.status == "approved" and ticket.fingerprint == fingerprint:
                candidates.append(self._grants.get(fingerprint) or _Grant(token, fingerprint, ticket.expires_at))
        grant = self._grants.get(fingerprint)
        if grant is not None:
            candidates.append(grant)
        for candidate in candidates:
            if not candidate.consumed and candidate.expires_at > now:
                candidate.consumed = True
                return candidate
        return None

    # --- решения -------------------------------------------------------------

    async def authorize(self, action: Action, *, approval_token: str | None = None, actor: str | None = None) -> Decision:
        """Принять решение и записать его в журнал. Согласие расходуется один раз на отпечаток."""
        verdict = await self.classify(action)
        policy = self._policy(verdict.action_class)
        fingerprint = action_fingerprint(action, verdict)
        ticket_id: str | None = None
        if policy == ALLOW:
            status, reason = ALLOW, "mode_allow"
        elif policy == DENY:
            status, reason = DENY, f"mode_{self._mode.value}"
        else:
            grant = self._take_grant(fingerprint, approval_token)
            if grant is not None:
                status, reason, ticket_id = ALLOW, "approval_consumed", grant.ticket_id
            else:
                ticket = self.request_approval(action, actor=actor, verdict=verdict)
                status, reason, ticket_id = "approval_required", "approval_missing", ticket.ticket_id
        decision = Decision(
            status=status,
            reason=reason,
            mode=self._mode.value,
            kind=action.kind,
            target=action.target,
            action_class=verdict.action_class,
            destructive=verdict.destructive,
            jev_probability=verdict.jev_probability,
            fingerprint=fingerprint,
            ticket_id=ticket_id,
        )
        self._journal.record(
            GateRecord(
                record_id=str(uuid.uuid4()),
                at=datetime.fromtimestamp(self._clock(), tz=UTC).isoformat(),
                mode=self._mode.value,
                kind=action.kind,
                target=action.target,
                action_class=verdict.action_class,
                destructive=verdict.destructive,
                jev_probability=verdict.jev_probability,
                decision=status,
                reason=reason,
                fingerprint=fingerprint,
                ticket_id=ticket_id,
            )
        )
        return decision

    async def preview(self, action: Action) -> Decision:
        """Сухой прогон для поп-апа: ничего не расходует и в журнал не пишет."""
        verdict = await self.classify(action)
        policy = self._policy(verdict.action_class)
        fingerprint = action_fingerprint(action, verdict)
        if policy == ALLOW:
            status, reason = ALLOW, "mode_allow"
        elif policy == DENY:
            status, reason = DENY, f"mode_{self._mode.value}"
        else:
            status = ALLOW if self._has_grant(fingerprint) else "approval_required"
            reason = "approval_ready" if status == ALLOW else "approval_missing"
        return Decision(
            status=status,
            reason=reason,
            mode=self._mode.value,
            kind=action.kind,
            target=action.target,
            action_class=verdict.action_class,
            destructive=verdict.destructive,
            jev_probability=verdict.jev_probability,
            fingerprint=fingerprint,
        )


_default_gate: SessionGate | None = None


def build_gate() -> SessionGate:
    """Новый гейт с JEV-классификатором по умолчанию (для `app.state.session_gate`)."""
    return SessionGate(classifier=_default_classifier())


def default_gate() -> SessionGate:
    """Процессный гейт по умолчанию: используется, если приложение не выставило свой."""
    global _default_gate
    if _default_gate is None:
        _default_gate = build_gate()
    return _default_gate


def reset_default_gate() -> None:
    """Сбросить процессный гейт (нужно тестам и повторной инициализации службы)."""
    global _default_gate
    _default_gate = None


def gate_for(request: Request) -> SessionGate:
    """Гейт приложения: выставленный `app.state.session_gate` или отдельный на это приложение.

    Отдельный на приложение гейт (а не процессный синглтон) сохраняет изоляцию тестов и
    нескольких приложений в одном процессе.
    """
    app = request.app
    gate = getattr(app.state, "session_gate", None)
    if gate is None:
        gate = build_gate()
        app.state.session_gate = gate
    return gate


async def guard(request: Request, action: Action, *, approval_token: str | None = None) -> Decision:
    """Провести действие через гейт и поднять Wire-ошибку, если оно не разрешено.

    Запрет — `forbidden`, нужда в согласии — `approval_required` (оба до выполнения эффекта).
    """
    token = approval_token if approval_token is not None else request.headers.get(APPROVAL_HEADER)
    decision = await gate_for(request).authorize(action, approval_token=token)
    if decision.status == DENY:
        raise SwarmError(ErrorCode.forbidden)
    if decision.status == "approval_required":
        raise SwarmError(ErrorCode.approval_required)
    return decision
