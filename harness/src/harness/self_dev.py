"""Цикл само-развития харнесса «3 гениев» (пакет H-SELF-DEV).

Запускается только когда очередь задач пуста (все задачи и все их ``depends_on`` в
состоянии ``done``). Один цикл: idea-architect даёт не менее пяти идей по результатам
роя и выбирает лучшую; разработчик реализует её; два независимых критика (client-ux и
client-reliability) оценивают артефакт и дают конкретные правки и оценку 1..10;
разработчик детерминированно интегрирует оба отзыва. Цикл ограничен семью раундами,
после чего self-review обновляет навыки и базовый промпт по тому, что сработало.

Журнал ``self-dev.jsonl`` append-only, снимок ``self-dev.json`` атомарный. Повтор цикла
с тем же ``cycle_id`` и теми же входами возвращает сохранённый результат и не пишет
новых событий; повтор с другими входами — явная ошибка (fail closed). Секреты,
разрушительные действия и owner-gate без одобрения владельца отклоняются с причиной
в журнале. Никаких сетевых вызовов: модели и агенты внедряются через ``SelfDevHooks``.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from harness.review import CLIENT_IDS, FeedbackItem, ReviewFlow, canonical_json, digest
from harness.safety import DANGEROUS_TEXT, contains_secret, looks_like_secret_path
from harness.self_review import ReviewResult, SelfReview
from harness.skills import Skill

SELF_DEV_VERSION = 1
SELF_DEV_JOURNAL = "self-dev.jsonl"
SELF_DEV_STATE = "self-dev.json"
MAX_ROUNDS = 7
MIN_IDEAS = 5
DEFAULT_RATING_TARGET = 8
MAX_ROLE_BYTES = 64 * 1024
DONE_STATE = "done"

IDEA_ROLE = "idea-architect"
CLIENT_ROLES: tuple[str, str] = ("client-ux", "client-reliability")
ROLE_NAMES: tuple[str, ...] = (IDEA_ROLE, *CLIENT_ROLES, "self-dev-loop")
ROLE_TO_SLOT = {"client-ux": CLIENT_IDS[0], "client-reliability": CLIENT_IDS[1]}
SLOT_TO_ROLE = {slot: role for role, slot in ROLE_TO_SLOT.items()}
DEFAULT_ROLES_DIR = Path(__file__).resolve().parents[3] / "roles" / "rooms" / "self-dev"
OWNER_GATE_MARKERS = (
    "owner-gate", "owner_gate", "owner gate",
    "требует владельца", "решение владельца", "согласование владельца",
    "полный паритет", "полная приёмка", "оплата", "опубликовать", "deploy",
)
_IDEA_ID = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")


class SelfDevError(RuntimeError):
    """Недопустимый вход, конфликт, сработавший guard или повреждённое состояние."""


@dataclass(frozen=True)
class BacklogTask:
    """Одна задача очереди: состояние и зависимости должны быть известны."""

    task_id: str
    state: str = "todo"
    depends_on: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise SelfDevError("пустой task_id")
        if not isinstance(self.state, str) or not self.state.strip():
            raise SelfDevError("пустое состояние задачи")
        deps = tuple(str(dep) for dep in self.depends_on)
        if len(set(deps)) != len(deps) or self.task_id in deps:
            raise SelfDevError("некорректные зависимости задачи")
        object.__setattr__(self, "state", self.state.strip().lower())
        object.__setattr__(self, "depends_on", deps)

    def to_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "state": self.state, "depends_on": list(self.depends_on)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BacklogTask:
        try:
            return cls(
                str(data.get("task_id", data.get("id", ""))),
                str(data.get("state", data.get("status", "todo"))),
                tuple(data.get("depends_on", ())),
            )
        except (TypeError, ValueError) as exc:
            raise SelfDevError("повреждённая задача очереди") from exc


def _coerce_task(value: BacklogTask | Mapping[str, Any]) -> BacklogTask:
    if isinstance(value, BacklogTask):
        return value
    if isinstance(value, Mapping):
        return BacklogTask.from_dict(value)
    raise SelfDevError("задача очереди должна быть BacklogTask или словарём")


def queue_is_empty(tasks: Iterable[BacklogTask | Mapping[str, Any]]) -> bool:
    """Очередь пуста, только если все задачи и все их зависимости завершены."""
    items = tuple(_coerce_task(task) for task in tasks)
    states = {task.task_id: task.state for task in items}
    for task in items:
        if task.state != DONE_STATE:
            return False
        if any(states.get(dep) != DONE_STATE for dep in task.depends_on):
            return False
    return True


def pending_tasks(tasks: Iterable[BacklogTask | Mapping[str, Any]]) -> tuple[str, ...]:
    """Идентификаторы задач, блокирующих запуск само-развития (для журнала)."""
    items = tuple(_coerce_task(task) for task in tasks)
    states = {task.task_id: task.state for task in items}
    pending: list[str] = []
    for task in items:
        if task.state != DONE_STATE:
            pending.append(task.task_id)
        for dep in task.depends_on:
            if states.get(dep) != DONE_STATE:
                pending.append(dep)
    return tuple(dict.fromkeys(pending))


def normalize_client(client_id: str) -> str:
    """Два фиксированных слота критиков; псевдонимы ``ux``/``reliability`` допустимы."""
    raw = str(client_id).strip().lower()
    aliases = {
        "ux": CLIENT_ROLES[0], "client_ux": CLIENT_ROLES[0], "client-1": CLIENT_ROLES[0],
        "client1": CLIENT_ROLES[0], "reliability": CLIENT_ROLES[1],
        "client_reliability": CLIENT_ROLES[1], "client-2": CLIENT_ROLES[1],
        "client2": CLIENT_ROLES[1],
    }
    role = aliases.get(raw, raw)
    if role not in CLIENT_ROLES:
        raise SelfDevError(f"неизвестный критик: {client_id!r}; ожидается {', '.join(CLIENT_ROLES)}")
    return role


def load_role(roles_dir: str | Path, role: str) -> str:
    """Прочитать промпт роли с диска и проверить его границы."""
    if role not in ROLE_NAMES:
        raise SelfDevError(f"неизвестная роль: {role!r}")
    path = Path(roles_dir) / f"{role}.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SelfDevError(f"промпт роли {role!r} не читается: {path}") from exc
    if not text.strip():
        raise SelfDevError(f"промпт роли {role!r} пуст: {path}")
    if len(text.encode("utf-8")) > MAX_ROLE_BYTES:
        raise SelfDevError(f"промпт роли {role!r} слишком большой: {path}")
    if contains_secret(text) or looks_like_secret_path(str(path)):
        raise SelfDevError(f"промпт роли {role!r} содержит секрет или путь к секрету: {path}")
    return text


def _bounded_score(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10:
        raise SelfDevError(f"{name} должен быть целым 1..10")
    return value


def _has_secret_or_path(text: str) -> bool:
    tokens = (word.strip("`'\".,;():") for word in text.split())
    return contains_secret(text) or any(looks_like_secret_path(tok) for tok in tokens if tok)


def _guarded_text(text: str, what: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise SelfDevError(f"{what} не может быть пустым")
    if _has_secret_or_path(text):
        raise SelfDevError(f"{what} содержит секрет или путь к секрету")
    return text


@dataclass(frozen=True)
class Idea:
    """Одно улучшение, привязанное к наблюдению роя."""

    idea_id: str
    title: str
    rationale: str
    proposed_change: str
    impact: int = 5
    cost: int = 5
    risk: int = 5
    gate: str = ""
    owner_gate: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.idea_id, str) or not _IDEA_ID.fullmatch(self.idea_id):
            raise SelfDevError(f"некорректный idea_id: {self.idea_id!r}")
        for value, name in (
            (self.title, "title"), (self.rationale, "rationale"), (self.proposed_change, "proposed_change")
        ):
            _guarded_text(value, f"идея {self.idea_id}: {name}")
        for name in ("impact", "cost", "risk"):
            _bounded_score(getattr(self, name), name)
        if not isinstance(self.gate, str):
            raise SelfDevError("gate должен быть строкой")
        object.__setattr__(self, "owner_gate", bool(self.owner_gate))

    @property
    def score(self) -> int:
        return self.impact - self.cost - self.risk

    def to_dict(self) -> dict[str, Any]:
        return {
            "idea_id": self.idea_id, "title": self.title, "rationale": self.rationale,
            "proposed_change": self.proposed_change, "impact": self.impact, "cost": self.cost,
            "risk": self.risk, "gate": self.gate, "owner_gate": self.owner_gate,
            "score": self.score,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Idea:
        try:
            return cls(
                str(data["idea_id"]), str(data["title"]), str(data["rationale"]),
                str(data["proposed_change"]), int(data.get("impact", 5)), int(data.get("cost", 5)),
                int(data.get("risk", 5)), str(data.get("gate", "")), bool(data.get("owner_gate", False)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SelfDevError("повреждённая идея") from exc


@dataclass(frozen=True)
class ClientReview:
    """Независимый отзыв критика: лайки, правки и оценка по шкале 1..10."""

    client: str
    rating: int
    likes: tuple[str, ...] = ()
    dislikes: tuple[tuple[str, str], ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "client", normalize_client(self.client))
        _bounded_score(self.rating, "rating")
        likes = tuple(_guarded_text(str(item), "лайк") for item in self.likes)
        if len(set(likes)) != len(likes):
            raise SelfDevError("дубли лайков в отзыве")
        pairs: list[tuple[str, str]] = []
        for item in self.dislikes.items() if isinstance(self.dislikes, Mapping) else self.dislikes:
            target, replacement = item if isinstance(item, (tuple, list)) and len(item) == 2 else (None, None)
            if target is None:
                raise SelfDevError("неверный формат правки критика")
            pairs.append((_guarded_text(str(target), "цель правки"), str(replacement)))
        pairs.sort()
        targets = [target for target, _ in pairs]
        if len(set(targets)) != len(targets):
            raise SelfDevError("дубли правок в отзыве")
        if set(targets) & set(likes):
            raise SelfDevError("фрагмент одновременно одобрен и отвергнут")
        object.__setattr__(self, "likes", likes)
        object.__setattr__(self, "dislikes", tuple(pairs))
        object.__setattr__(self, "notes", str(self.notes))

    def to_dict(self) -> dict[str, Any]:
        return {
            "client": self.client, "rating": self.rating, "likes": list(self.likes),
            "dislikes": {target: replacement for target, replacement in self.dislikes},
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientReview:
        try:
            return cls(
                str(data["client"]), int(data["rating"]), tuple(data.get("likes", ())),
                data.get("dislikes", {}), str(data.get("notes", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SelfDevError("повреждённый отзыв критика") from exc

    def feedback_items(self) -> tuple[FeedbackItem, ...]:
        items = [FeedbackItem(target, "like") for target in self.likes]
        items += [FeedbackItem(target, "dislike", replacement) for target, replacement in self.dislikes]
        return tuple(items)


@dataclass(frozen=True)
class RoundRecord:
    """Один раунд: два отзыва, интеграция и признак сходимости."""

    round: int
    review_id: str
    code_digest_before: str
    code_digest_after: str
    ratings: tuple[tuple[str, int], ...]
    applied: tuple[str, ...]
    conflicts: tuple[str, ...]
    independence_ok: bool
    converged: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "round": self.round, "review_id": self.review_id,
            "code_digest_before": self.code_digest_before, "code_digest_after": self.code_digest_after,
            "ratings": dict(self.ratings), "applied": list(self.applied),
            "conflicts": list(self.conflicts), "independence_ok": self.independence_ok,
            "converged": self.converged,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoundRecord:
        try:
            return cls(
                int(data["round"]), str(data["review_id"]), str(data["code_digest_before"]),
                str(data["code_digest_after"]),
                tuple((str(k), int(v)) for k, v in data["ratings"].items()),
                tuple(str(x) for x in data["applied"]), tuple(str(x) for x in data["conflicts"]),
                bool(data["independence_ok"]), bool(data["converged"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SelfDevError("повреждённая запись раунда") from exc


@dataclass(frozen=True)
class SelfDevResult:
    """Итог цикла; сохраняется в снимке и используется для идемпотентности."""

    cycle_id: str
    status: str
    triggered: bool
    input_digest: str
    ideas: tuple[Idea, ...] = ()
    selected: str = ""
    rounds: tuple[RoundRecord, ...] = ()
    rounds_used: int = 0
    converged: bool = False
    final_code: str = ""
    final_digest: str = ""
    self_review: dict[str, Any] = field(default_factory=dict)
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SELF_DEV_VERSION, "cycle_id": self.cycle_id, "status": self.status,
            "triggered": self.triggered, "input_digest": self.input_digest,
            "ideas": [idea.to_dict() for idea in self.ideas], "selected": self.selected,
            "rounds": [item.to_dict() for item in self.rounds], "rounds_used": self.rounds_used,
            "converged": self.converged, "final_code": self.final_code,
            "final_digest": self.final_digest, "self_review": dict(self.self_review),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelfDevResult:
        if data.get("schema_version") != SELF_DEV_VERSION:
            raise SelfDevError("неизвестная версия self-dev результата")
        try:
            return cls(
                str(data["cycle_id"]), str(data["status"]), bool(data["triggered"]),
                str(data["input_digest"]), tuple(Idea.from_dict(i) for i in data["ideas"]),
                str(data["selected"]), tuple(RoundRecord.from_dict(r) for r in data["rounds"]),
                int(data["rounds_used"]), bool(data["converged"]), str(data["final_code"]),
                str(data["final_digest"]), dict(data["self_review"]), str(data.get("reason", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SelfDevError("повреждённый self-dev результат") from exc


class SelfDevStore:
    """Append-only журнал и атомарный снимок циклов; блокировка на inode каталога."""

    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.dir = Path(state_dir) if state_dir is not None else None
        self._lock = threading.RLock()
        self._locked = False

    @property
    def log_path(self) -> Path:
        if self.dir is None:
            raise SelfDevError("журнал self-dev недоступен без каталога состояния")
        return self.dir / SELF_DEV_JOURNAL

    @property
    def state_path(self) -> Path:
        if self.dir is None:
            raise SelfDevError("снимок self-dev недоступен без каталога состояния")
        return self.dir / SELF_DEV_STATE

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[None]:
        with self._lock:
            if self.dir is None or self._locked:
                yield
                return
            if write:
                self.dir.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                if write:
                    raise
                self._locked = True
                try:
                    yield
                finally:
                    self._locked = False
                return
            self._locked = True
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                yield
            finally:
                self._locked = False
                os.close(fd)

    def _load_events(self) -> list[dict[str, Any]]:
        if self.dir is None:
            return []
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise SelfDevError("журнал self-dev не читается") from exc
        events: list[dict[str, Any]] = []
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError as exc:
                raise SelfDevError("журнал self-dev повреждён") from exc
            if not isinstance(event, dict) or not isinstance(event.get("event_id"), str):
                raise SelfDevError("журнал self-dev повреждён")
            events.append(event)
        return events

    def events(self, cycle_id: str | None = None) -> tuple[dict[str, Any], ...]:
        with self.transaction():
            events = self._load_events()
            if cycle_id is None:
                return tuple(events)
            return tuple(event for event in events if event.get("cycle_id") == cycle_id)

    def append(self, event: dict[str, Any]) -> bool:
        with self.transaction(write=True):
            if any(existing["event_id"] == event["event_id"] for existing in self._load_events()):
                return False
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(canonical_json(event) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            return True

    def get(self, cycle_id: str) -> SelfDevResult | None:
        with self.transaction():
            raw: dict[str, Any] = {}
            if self.dir is not None:
                try:
                    data = json.loads(self.state_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    data = {}
                except (OSError, ValueError) as exc:
                    raise SelfDevError("снимок self-dev не читается") from exc
                if data:
                    if (not isinstance(data, dict) or data.get("schema_version") != SELF_DEV_VERSION
                            or not isinstance(data.get("results"), dict)):
                        raise SelfDevError("неизвестная версия снимка self-dev")
                    raw = data["results"]
            for event in self._load_events():
                snapshot = event.get("snapshot")
                if (event.get("kind") == "result" and isinstance(snapshot, dict)
                        and snapshot.get("cycle_id") == cycle_id):
                    raw[cycle_id] = snapshot
            value = raw.get(cycle_id)
            return None if value is None else SelfDevResult.from_dict(value)

    def put(self, result: SelfDevResult) -> None:
        with self.transaction(write=True):
            raw: dict[str, Any] = {}
            if self.dir is not None:
                try:
                    data = json.loads(self.state_path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("results"), dict):
                        raw = data["results"]
                except FileNotFoundError:
                    pass
                except (OSError, ValueError) as exc:
                    raise SelfDevError("снимок self-dev не читается") from exc
            raw[result.cycle_id] = result.to_dict()
            if self.dir is None:
                return
            tmp = self.state_path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(canonical_json({"schema_version": SELF_DEV_VERSION, "results": raw}) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)


_IDEA_TEMPLATES = (
    ("Тест на регрессию", "Добавить проверку, связанную с наблюдением: {obs}"),
    ("Уменьшение повторов", "Сократить повторяющиеся ошибки: {obs}"),
    ("Уточнение проверки", "Заменить общий вывод проверкой факта: {obs}"),
    ("Граница ресурса", "Добавить явную границу шагов/времени: {obs}"),
    ("Журнал решения", "Зафиксировать решение и основание: {obs}"),
)


def heuristic_ideator(observations: tuple[str, ...], prompt: str) -> tuple[Idea, ...]:
    """Офлайн-идеатор: каждая идея выведена из реального наблюдения, а не из пустого места.

    Промпт роли ``idea-architect`` принимается явно и пересылается модели контроллером;
    здесь он подтверждается как непустой, чтобы вызов нельзя было подменить тихой заглушкой.
    """
    if not prompt.strip():
        raise SelfDevError("промпт idea-architect пуст")
    if not observations:
        return ()
    ideas: list[Idea] = []
    seen: set[str] = set()
    for index, observation in enumerate(observations):
        seed = hashlib.sha256(observation.encode("utf-8")).digest()
        idea_id = f"obs-{index:02d}-{seed[:4].hex()}"
        if idea_id in seen:
            continue
        seen.add(idea_id)
        ideas.append(Idea(
            idea_id,
            f"Улучшение по наблюдению {index + 1}",
            observation[:240],
            f"Включить в следующий проход проверку и правку: {observation}".strip(),
            4 + seed[0] % 5, 2 + seed[1] % 5, 2 + seed[2] % 5,
        ))
    position = 0
    while len(ideas) < MIN_IDEAS:
        title, change = _IDEA_TEMPLATES[position % len(_IDEA_TEMPLATES)]
        observation = observations[position % len(observations)]
        idea_id = f"tpl-{position:02d}"
        if idea_id not in seen:
            seen.add(idea_id)
            ideas.append(Idea(
                idea_id, title, f"Шаблон улучшения на основе наблюдения: {observation}".strip(),
                change.format(obs=observation)[:400], 5, 3, 2,
            ))
        position += 1
    return tuple(ideas)


def idea_implementer(idea: Idea, prompt: str) -> str:
    """Реализация идеи офлайн: артефактом служит конкретное proposed_change."""
    if not prompt.strip():
        raise SelfDevError("промпт idea-architect пуст")
    return _guarded_text(idea.proposed_change, "реализация идеи")


def deterministic_critic(client: str, code: str, prompt: str) -> ClientReview:
    """Офлайн-критик: лайки и правки берутся из самого артефакта."""
    role = normalize_client(client)
    if not prompt.strip():
        raise SelfDevError(f"промпт {role} пуст")
    lines = [line for line in code.splitlines() if line.strip()]
    if not lines:
        raise SelfDevError("артефакт критика пуст")
    dislikes: dict[str, str] = {}
    if role == CLIENT_ROLES[0] and "TODO" in code:
        dislikes["TODO"] = "РЕАЛИЗОВАНО"
    if role == CLIENT_ROLES[1] and "pass" in code:
        dislikes["pass"] = "проверка результата"
    candidates = [line for line in lines if not any(target in line for target in dislikes)]
    likes: tuple[str, ...] = ()
    if candidates:
        likes = (candidates[0] if role == CLIENT_ROLES[0] else candidates[-1],)
    return ClientReview(role, 9 if not dislikes else 6, likes, dislikes, "офлайн-оценка по артефакту")


@dataclass(frozen=True)
class SelfDevHooks:
    """Точки подключения агентов: идеатор, разработчик и два критика."""

    ideator: Callable[[tuple[str, ...], str], Sequence[Idea | Mapping[str, Any]]]
    implementer: Callable[[Idea, str], str]
    critic: Callable[[str, str, str], ClientReview | Mapping[str, Any]]

    @classmethod
    def offline(cls) -> SelfDevHooks:
        return cls(heuristic_ideator, idea_implementer, deterministic_critic)


class SelfDevCycle:
    """Оркестратор цикла: триггер → идеи → два критика → self-review."""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        roles_dir: str | Path = DEFAULT_ROLES_DIR,
        hooks: SelfDevHooks | None = None,
        self_review: SelfReview | None = None,
        max_rounds: int = MAX_ROUNDS,
        min_ideas: int = MIN_IDEAS,
        rating_target: int = DEFAULT_RATING_TARGET,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if (isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 1
                or isinstance(min_ideas, bool) or not isinstance(min_ideas, int) or min_ideas < 1):
            raise SelfDevError("некорректные границы цикла")
        _bounded_score(rating_target, "rating_target")
        self.store = SelfDevStore(state_dir)
        self.roles_dir = Path(roles_dir)
        self.hooks = hooks or SelfDevHooks.offline()
        self.self_review = self_review
        self.max_rounds, self.min_ideas, self.rating_target = max_rounds, min_ideas, rating_target
        self._now = now or (lambda: datetime.now(UTC))
        self._journal_ids: list[str] = []

    def should_run(self, tasks: Iterable[BacklogTask | Mapping[str, Any]]) -> bool:
        return queue_is_empty(tasks)

    def journal(self, cycle_id: str | None = None) -> tuple[dict[str, Any], ...]:
        return self.store.events(cycle_id)

    def _record(self, cycle_id: str, kind: str, suffix: str, payload: dict[str, Any]) -> str:
        event_id = f"{cycle_id}|{kind}|{suffix}"
        event = {
            "event_id": event_id, "ts": self._now().isoformat(), "kind": kind,
            "cycle_id": cycle_id, "payload": payload,
        }
        if self.store.append(event):
            self._journal_ids.append(event_id)
        return event_id

    def _roles(self) -> dict[str, str]:
        return {role: load_role(self.roles_dir, role) for role in ROLE_NAMES}

    def _input_digest(self, cycle_id: str, observations: tuple[str, ...], roles: Mapping[str, str]) -> str:
        return digest(canonical_json({
            "cycle_id": cycle_id, "observations": list(observations),
            "roles": {role: digest(roles[role]) for role in ROLE_NAMES},
            "config": {
                "max_rounds": self.max_rounds, "min_ideas": self.min_ideas,
                "rating_target": self.rating_target,
            },
            "schema_version": SELF_DEV_VERSION,
        }))

    def _guard(self, cycle_id: str, text: str, what: str) -> None:
        reason = None
        if _has_secret_or_path(text):
            reason = "секрет или путь к секрету"
        elif DANGEROUS_TEXT.search(text):
            reason = "разрушительное действие"
        if reason is not None:
            self._record(cycle_id, "guard", digest(text)[:16], {"what": what, "reason": reason})
            raise SelfDevError(f"guard: {what}: {reason}")

    def run(
        self,
        cycle_id: str,
        observations: Sequence[str],
        *,
        tasks: Iterable[BacklogTask | Mapping[str, Any]] = (),
        owner_approved: bool = False,
    ) -> SelfDevResult:
        if not isinstance(cycle_id, str) or not cycle_id.strip() or "|" in cycle_id:
            raise SelfDevError("неверный cycle_id (пустой или содержит '|')")
        obs = tuple(str(item) for item in observations)
        roles = self._roles()
        input_digest = self._input_digest(cycle_id, obs, roles)
        self._journal_ids = []
        with self.store.transaction(write=True):
            previous = self.store.get(cycle_id)
            if previous is not None:
                if previous.input_digest == input_digest:
                    return previous
                raise SelfDevError(f"цикл {cycle_id!r} уже запущен с другими входами")
            for item in obs:
                self._guard(cycle_id, item, "observation")
            pending = pending_tasks(tasks)
            if pending:
                result = SelfDevResult(
                    cycle_id, "skipped", False, input_digest,
                    reason="queue_not_empty: " + ", ".join(pending),
                )
                self._record(cycle_id, "trigger", "skipped", {
                    "fired": False, "pending": list(pending),
                })
                self._record(cycle_id, "result", "skipped", result.to_dict())
                self.store.put(result)
                return result
            self._record(cycle_id, "trigger", "fired", {"fired": True, "pending": []})

            raw_ideas = self.hooks.ideator(obs, roles[IDEA_ROLE])
            ideas = tuple(
                idea if isinstance(idea, Idea) else Idea.from_dict(idea) for idea in raw_ideas
            )
            if len(ideas) < self.min_ideas:
                raise SelfDevError(f"нужно не менее {self.min_ideas} идей, получено {len(ideas)}")
            if len({idea.idea_id for idea in ideas}) != len(ideas):
                raise SelfDevError("идеатор вернул дубли idea_id")
            self._record(cycle_id, "ideas", "generated", {
                "ideas": [idea.to_dict() for idea in ideas], "count": len(ideas),
            })
            selected = min(ideas, key=lambda idea: (-idea.score, idea.idea_id))
            ranking = [
                {"idea_id": idea.idea_id, "score": idea.score}
                for idea in sorted(ideas, key=lambda idea: (-idea.score, idea.idea_id))
            ]
            self._record(cycle_id, "selected", selected.idea_id, {
                "idea": selected.to_dict(), "ranking": ranking,
                "rule": "impact - cost - risk, затем idea_id",
            })

            gate_reason = ""
            if selected.owner_gate:
                gate_reason = "идея помечена owner_gate"
            elif any(marker in (selected.gate + " " + selected.title).lower() for marker in OWNER_GATE_MARKERS):
                gate_reason = "маркер owner-gate в идее"
            elif selected.impact >= 9 and selected.risk >= 7:
                gate_reason = "высокий риск при высоком влиянии"
            if gate_reason:
                if not owner_approved:
                    self._record(cycle_id, "owner_gate", selected.idea_id, {
                        "approved": False, "reason": gate_reason,
                    })
                    raise SelfDevError(f"требуется одобрение владельца: {gate_reason}")
                self._record(cycle_id, "owner_gate", selected.idea_id, {
                    "approved": True, "reason": gate_reason,
                })

            code = self.hooks.implementer(selected, roles[IDEA_ROLE])
            if not isinstance(code, str) or not code.strip():
                raise SelfDevError("разработчик вернул пустую реализацию")
            self._guard(cycle_id, code, "implementation")
            review_dir = None if self.store.dir is None else self.store.dir / "reviews"
            flow = ReviewFlow(review_dir)
            rounds: list[RoundRecord] = []
            converged = False
            for number in range(1, self.max_rounds + 1):
                review_id = f"{cycle_id}-r{number}"
                before = digest(code)
                flow.start(review_id, code)
                reviews: dict[str, ClientReview] = {}
                for role in CLIENT_ROLES:
                    raw = self.hooks.critic(role, code, roles[role])
                    review = raw if isinstance(raw, ClientReview) else ClientReview.from_dict(raw)
                    if review.client != role:
                        raise SelfDevError(f"критик {role} вернул отзыв от {review.client}")
                    for target in (*review.likes, *(target for target, _ in review.dislikes)):
                        if target not in code:
                            raise SelfDevError(f"{role}: цель правки отсутствует в артефакте: {target[:60]!r}")
                    reviews[role] = review
                    flow.feedback(review_id, ROLE_TO_SLOT[role], review.feedback_items())
                independence_ok = True
                for role in CLIENT_ROLES:
                    slot = ROLE_TO_SLOT[role]
                    other = CLIENT_IDS[1] if slot == CLIENT_IDS[0] else CLIENT_IDS[0]
                    if other in flow.client_view(review_id, slot)["feedbacks"]:
                        independence_ok = False
                if not independence_ok:
                    raise SelfDevError("критики нарушили независимость отзывов")
                flow.integrate(review_id)
                integration = flow.result(review_id)
                if integration is None:
                    raise SelfDevError("интеграция отзывов не дала результата")
                after = integration.code
                ratings = tuple((role, reviews[role].rating) for role in CLIENT_ROLES)
                converged = (
                    all(rating >= self.rating_target for _, rating in ratings)
                    and not integration.improved
                )
                record = RoundRecord(
                    number, review_id, before, digest(after), ratings,
                    tuple(change.target for change in integration.applied),
                    tuple(conflict.target for conflict in integration.conflicts),
                    independence_ok, converged,
                )
                rounds.append(record)
                self._record(cycle_id, "round", str(number), {
                    **record.to_dict(),
                    "reviews": {role: reviews[role].to_dict() for role in CLIENT_ROLES},
                })
                code = after
                if converged:
                    break
            self._record(cycle_id, "bounds", "reached", {
                "rounds": len(rounds), "cap": self.max_rounds, "converged": converged,
            })
            self_review = self._review_lessons(cycle_id, selected, rounds, converged)
            self._record(cycle_id, "self_review", "updated", self_review)
            result = SelfDevResult(
                cycle_id, "done", True, input_digest, ideas, selected.idea_id, tuple(rounds),
                len(rounds), converged, code, digest(code), self_review,
            )
            self._record(cycle_id, "result", "done", result.to_dict())
            self.store.put(result)
            return result

    def _review_lessons(
        self, cycle_id: str, idea: Idea, rounds: tuple[RoundRecord, ...], converged: bool
    ) -> dict[str, Any]:
        """Self-review: записать, что сработало и что провалилось, обновить навык и промпт."""
        if self.self_review is None:
            return {"performed": False, "reason": "self_review_not_configured"}
        reviewer: SelfReview = self.self_review
        ratings = dict(rounds[-1].ratings) if rounds else {}
        worked = (
            f"self-dev: сработало — идея {idea.idea_id} (impact={idea.impact}, cost={idea.cost}, "
            f"risk={idea.risk}), раундов={len(rounds)}, оценки={ratings}, converged={converged}"
        )
        failed = (
            f"self-dev: провалилось — конфликты={sum(len(item.conflicts) for item in rounds)}, "
            f"предел раундов достигнут={not converged}"
        )
        for text in (worked, failed):
            reviewer.db.add_fact(reviewer.user_id, text, source="self-dev", confidence=0.8)
        slug = f"self-dev-{idea.idea_id}"[:80].rstrip("-_")
        skill = Skill(
            slug,
            f"Урок само-развития: {idea.title[:60]}",
            f"{worked}\n{failed}\nПравило: начинать цикл только при пустой очереди, "
            "интегрировать оба независимых отзыва и останавливаться на 7 раундах.",
            ("self-dev", "уроки", "цикл"),
            origin="learned",
        )
        stored = reviewer.skills.add(skill)
        reviewer.note_task(digest(cycle_id + worked + failed))
        outcome: ReviewResult = reviewer.run(force=True)
        return {
            "performed": outcome.performed, "facts_kept": outcome.facts_kept,
            "skills_promoted": list(outcome.skills_promoted),
            "prompt_changed": outcome.prompt_changed,
            "skill_slug": stored.slug, "skill_version": stored.version,
            "base_prompt_path": str(reviewer.base_prompt_path),
        }


def load_self_dev(state_dir: str | Path, cycle_id: str) -> SelfDevResult | None:
    """Точка чтения для контроллера: результат цикла с диска (None — нет такого)."""
    return SelfDevStore(state_dir).get(cycle_id)
