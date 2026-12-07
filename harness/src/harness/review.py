"""Review-поток харнесса (harness-ux-handoff-review.md §6).

Стратегия: один разработчик пишет код, два **независимых** клиента (`client-1`, `client-2`)
каждый пишет, что нравится и что нет; после получения обоих отзывов они детерминированно
интегрируются в улучшенную ревизию кода. Ни один клиент не видит отзыв другого до тех пор,
пока не закрыт round (``aggregated_feedback`` доступен только после ``integrate``).

Идемпотентность: каждое изменение — событие с детерминированным ``event_id``; повторный
 ``start``/``feedback``/``integrate`` с теми же данными ничего не меняет и возвращает то же
состояние. Повтор с другими данными — явная ошибка (fail closed), а не тихая перезапись.
Журнал ``review.jsonl`` append-only, состояние ``review.json`` пишется atomically
(tmp → fsync → os.replace). Без ``state_dir`` всё живёт в памяти (тесты).

Секреты в артефакты review не принимаются: это код и отзывы, а не ключи.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import wraps
from pathlib import Path
from typing import Any

REVIEW_VERSION = 1
REVIEW_LOG = "review.jsonl"
REVIEW_STATE = "review.json"
DEVELOPER = "developer"
CLIENT_IDS: tuple[str, str] = ("client-1", "client-2")
_CLIENT_ALIASES = {
    "1": "client-1", "a": "client-1", "client-a": "client-1", "client_1": "client-1",
    "2": "client-2", "b": "client-2", "client-b": "client-2", "client_2": "client-2",
}


class ReviewError(RuntimeError):
    """Повреждённое состояние, чужой формат или конфликт ввода: fail closed."""


class FeedbackVerdict(StrEnum):
    like = "like"
    dislike = "dislike"


class ReviewStatus(StrEnum):
    awaiting_feedback = "awaiting_feedback"
    ready = "ready"
    integrated = "integrated"


def normalize_client(client_id: str) -> str:
    """Два клиента review — фиксированные слоты; псевдонимы ``a``/``b`` допустимы."""
    raw = str(client_id).strip().lower()
    if raw in ("client-1", "client1"):
        resolved = CLIENT_IDS[0]
    elif raw in ("client-2", "client2"):
        resolved = CLIENT_IDS[1]
    else:
        resolved = _CLIENT_ALIASES.get(raw, raw)
    if resolved not in CLIENT_IDS:
        raise ReviewError(f"неизвестный клиент review: {client_id!r}; ожидается {', '.join(CLIENT_IDS)}")
    return resolved


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class FeedbackItem:
    """Один пункт отзыва: ``target`` — точный фрагмент reviewed-кода.

    ``dislike`` с пустой ``replacement`` означает удаление фрагмента; ``like`` фиксирует
    фрагмент как нетрогаемый. Замена, сохраняющая target, считается конфликтом, а не улучшением.
    """

    target: str
    verdict: FeedbackVerdict
    replacement: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.target, str) or not self.target.strip():
            raise ReviewError("пустая цель отзыва")
        try:
            verdict = FeedbackVerdict(str(self.verdict))
        except ValueError as exc:
            raise ReviewError(f"неизвестный вердикт: {self.verdict!r}") from exc
        object.__setattr__(self, "verdict", verdict)
        if verdict is FeedbackVerdict.like and self.replacement:
            raise ReviewError("лайк не может содержать замену")
        if not isinstance(self.replacement, str):
            raise ReviewError("замена должна быть строкой")

    def to_dict(self) -> dict[str, Any]:
        return {"target": self.target, "verdict": str(self.verdict), "replacement": self.replacement}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FeedbackItem:
        try:
            return cls(str(data["target"]), FeedbackVerdict(str(data["verdict"])), str(data.get("replacement", "")))
        except (KeyError, TypeError, ReviewError, ValueError) as exc:
            raise ReviewError("повреждён пункт отзыва") from exc


@dataclass(frozen=True)
class ClientFeedback:
    """Отзыв одного клиента: ``key`` — вызывающий idempotency key (по умолчанию — хеш contents)."""

    client_id: str
    items: tuple[FeedbackItem, ...]
    key: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "client_id", normalize_client(self.client_id))
        items = tuple(FeedbackItem.from_dict(i) if isinstance(i, Mapping) else i for i in self.items)
        if not all(isinstance(i, FeedbackItem) for i in items):
            raise ReviewError("отзыв содержит неверный пункт")
        seen: set[tuple[str, str]] = set()
        for item in items:
            marker = (item.target, str(item.verdict))
            if marker in seen:
                raise ReviewError(f"дубль пункта отзыва: {item.target!r}")
            seen.add(marker)
        object.__setattr__(self, "items", items)
        object.__setattr__(self, "key", str(self.key))

    def digest(self) -> str:
        return digest(canonical_json({"client": self.client_id, "key": self.key,
                                      "items": [i.to_dict() for i in self.items]}))

    def to_dict(self) -> dict[str, Any]:
        return {"client_id": self.client_id, "items": [i.to_dict() for i in self.items], "key": self.key}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientFeedback:
        try:
            return cls(str(data["client_id"]), tuple(data["items"]), str(data.get("key", "")))
        except (KeyError, TypeError) as exc:
            raise ReviewError("повреждён отзыв клиента") from exc


@dataclass(frozen=True)
class AppliedChange:
    """Что именно изменилось при интеграции и кто просил об этом."""

    target: str
    replacement: str
    clients: tuple[str, ...]
    agreed: bool

    def to_dict(self) -> dict[str, Any]:
        return {"target": self.target, "replacement": self.replacement,
                "clients": list(self.clients), "agreed": self.agreed}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AppliedChange:
        return cls(str(data["target"]), str(data["replacement"]), tuple(data["clients"]), bool(data["agreed"]))


@dataclass(frozen=True)
class Conflict:
    """Отклонённое изменение: код не тронут, причина зафиксирована в evidence."""

    target: str
    reason: str
    clients: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"target": self.target, "reason": self.reason, "clients": list(self.clients)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Conflict:
        return cls(str(data["target"]), str(data["reason"]), tuple(data["clients"]))


@dataclass(frozen=True)
class Integration:
    """Детерминированный результат интеграции отзывов двух клиентов."""

    code: str
    digest: str
    applied: tuple[AppliedChange, ...]
    conflicts: tuple[Conflict, ...]
    skipped: tuple[Conflict, ...]
    likes_kept: tuple[str, ...]

    @property
    def improved(self) -> bool:
        return bool(self.applied)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "digest": self.digest,
                "applied": [a.to_dict() for a in self.applied],
                "conflicts": [c.to_dict() for c in self.conflicts],
                "skipped": [s.to_dict() for s in self.skipped],
                "likes_kept": list(self.likes_kept)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Integration:
        try:
            return cls(
                str(data["code"]), str(data["digest"]),
                tuple(AppliedChange.from_dict(a) for a in data["applied"]),
                tuple(Conflict.from_dict(c) for c in data["conflicts"]),
                tuple(Conflict.from_dict(s) for s in data["skipped"]),
                tuple(str(x) for x in data["likes_kept"]),
            )
        except (KeyError, TypeError) as exc:
            raise ReviewError("повреждён результат интеграции") from exc


@dataclass
class ReviewState:
    """Полное состояние одного review: код разработчика, два отзыва, результат, история."""

    review_id: str
    developer: str
    code: str
    code_digest: str
    status: ReviewStatus
    feedbacks: dict[str, ClientFeedback]
    integration: Integration | None
    revision: int
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": REVIEW_VERSION, "review_id": self.review_id, "developer": self.developer,
            "code": self.code, "code_digest": self.code_digest, "status": str(self.status),
            "feedbacks": {c: self.feedbacks[c].to_dict() for c in sorted(self.feedbacks)},
            "integration": None if self.integration is None else self.integration.to_dict(),
            "revision": self.revision, "created_at": self.created_at, "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReviewState:
        if not isinstance(data, Mapping) or data.get("schema_version") != REVIEW_VERSION:
            raise ReviewError("неизвестная версия review")
        try:
            integration = data["integration"]
            return cls(
                review_id=str(data["review_id"]), developer=str(data["developer"]), code=str(data["code"]),
                code_digest=str(data["code_digest"]), status=ReviewStatus(str(data["status"])),
                feedbacks={c: ClientFeedback.from_dict(v) for c, v in data["feedbacks"].items()},
                integration=None if integration is None else Integration.from_dict(integration),
                revision=int(data["revision"]), created_at=str(data["created_at"]), updated_at=str(data["updated_at"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ReviewError("повреждённое состояние review") from exc


def _validate_feedback(fb: ClientFeedback, code: str) -> None:
    for item in fb.items:
        if item.target not in code:
            raise ReviewError(f"{fb.client_id}: цель отзыва отсутствует в коде: {item.target[:60]!r}")


def integrate_feedback(code: str, feedbacks: Mapping[str, ClientFeedback]) -> Integration:
    """Чистая детерминированная интеграция: лайки сохраняются, непри конфликтные дизлайки применяются.

    Порядок применений — по убыванию длины цели, затем лексикографически: вложенные цели
    не перезаписывают друг друга непредсказуемо. Инвариант проверяется в момент применения:
    цель исчезла сразу после замены, каждый сохранённый лайк остался в конце. Цель вправе
    появиться снова как часть поздней замены другого клиента — это не конфликт.
    """
    if set(feedbacks) != set(CLIENT_IDS):
        raise ReviewError("интеграция требует ровно два независимых отзыва")
    likes: dict[str, list[str]] = {}
    dislikes: dict[str, dict[str, str]] = {}
    for client in CLIENT_IDS:
        for item in feedbacks[client].items:
            if item.verdict is FeedbackVerdict.like:
                likes.setdefault(item.target, []).append(client)
            else:
                dislikes.setdefault(item.target, {})[client] = item.replacement

    conflicts: list[Conflict] = []
    schedule: list[tuple[str, str, tuple[str, ...]]] = []
    liked_targets = tuple(sorted(likes))
    for target, replacements in sorted(dislikes.items()):
        clients = tuple(c for c in CLIENT_IDS if c in replacements)
        overlay = [liked for liked in liked_targets if target in liked or liked in target]
        if overlay:
            conflicts.append(Conflict(target, "цель затронут лайком клиента: " + ", ".join(overlay), clients))
            continue
        if len(set(replacements.values())) > 1:
            conflicts.append(Conflict(target, "клиенты предложили разные замены", clients))
            continue
        replacement = next(iter(replacements.values()))
        if target in replacement:
            conflicts.append(Conflict(target, "замена сохраняет нежелательный фрагмент", clients))
            continue
        schedule.append((target, replacement, clients))

    schedule.sort(key=lambda row: (-len(row[0]), row[0], row[2]))
    working = code
    applied: list[AppliedChange] = []
    skipped: list[Conflict] = []
    for target, replacement, clients in schedule:
        if target not in working:
            skipped.append(Conflict(target, "цель перекрыта более ранней заменой", clients))
            continue
        if working.count(target) > 1:
            skipped.append(Conflict(target, "неоднозначная цель: найдено несколько вхождений", clients))
            continue
        after = working.replace(target, replacement, 1)
        if target in after:
            raise ReviewError(f"интеграция не убрала нежелательный фрагмент: {target[:60]!r}")
        working = after
        applied.append(AppliedChange(target, replacement, clients, len(clients) == 2))

    likes_kept: list[str] = []
    for target in liked_targets:
        if target in working:
            likes_kept.append(target)
        else:
            raise ReviewError(f"интеграция удалила одобренный клиентом фрагмент: {target[:60]!r}")
    if len(applied) + len(skipped) != len(schedule):
        raise ReviewError("интеграция потеряла запланированное изменение")
    return Integration(working, digest(working), tuple(applied), tuple(conflicts), tuple(skipped), tuple(likes_kept))


class ReviewStore:
    """Append-only журнал событий + атомарный снимок всех review в каталоге."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self.dir = Path(state_dir) if state_dir is not None else None
        self._state: dict[str, Any] | None = None
        self._events: list[dict[str, Any]] | None = None
        self._seen: set[str] | None = None
        self._lock = threading.RLock()
        self._locked_dir = False

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[None]:
        """Serialize disk operations on the directory inode, not the replaced snapshot."""
        with self._lock:
            if self.dir is None or self._locked_dir:
                yield
                return
            if write:
                self.dir.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(self.dir, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                if write:
                    raise
                self._locked_dir = True
                self._state = {"schema_version": REVIEW_VERSION, "reviews": {}}
                self._events = []
                try:
                    yield
                finally:
                    self._locked_dir = False
                    self._state = self._events = None
                return
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                self._locked_dir = True
                yield
            finally:
                self._locked_dir = False
                self._state = self._events = self._seen = None
                os.close(fd)

    @property
    def log_path(self) -> Path:
        if self.dir is None:
            raise ReviewError("журнал review недоступен без каталога состояния")
        return self.dir / REVIEW_LOG

    @property
    def state_path(self) -> Path:
        if self.dir is None:
            raise ReviewError("снимок review недоступен без каталога состояния")
        return self.dir / REVIEW_STATE

    def events(self, review_id: str | None = None) -> tuple[dict[str, Any], ...]:
        with self._transaction():
            if self._events is None:
                if self.dir is None:
                    self._events = []
                else:
                    try:
                        lines = self.log_path.read_text(encoding="utf-8").splitlines()
                    except FileNotFoundError:
                        lines = []
                    except OSError as exc:
                        raise ReviewError("журнал review не читается") from exc
                    events: list[dict[str, Any]] = []
                    for line in lines:
                        try:
                            event = json.loads(line)
                        except ValueError as exc:
                            raise ReviewError("журнал review повреждён") from exc
                        if not isinstance(event, dict) or not isinstance(event.get("event_id"), str):
                            raise ReviewError("журнал review повреждён")
                        events.append(event)
                    self._events = events
            if review_id is None:
                return tuple(self._events)
            return tuple(e for e in self._events if e.get("review_id") == review_id)
    def _state_data(self) -> dict[str, Any]:
        if self._state is None:
            if self.dir is None:
                self._state = {"schema_version": REVIEW_VERSION, "reviews": {}}
            else:
                try:
                    data = json.loads(self.state_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    data = {"schema_version": REVIEW_VERSION, "reviews": {}}
                except (OSError, ValueError) as exc:
                    raise ReviewError("состояние review не читается") from exc
                if (not isinstance(data, dict) or data.get("schema_version") != REVIEW_VERSION
                        or not isinstance(data.get("reviews"), dict)):
                    raise ReviewError("неизвестная версия состояния review")
                # The journal commits first. Its last record wins even if a valid
                # but older snapshot survived an interrupted write.
                for event in self.events():
                    snapshot = event.get("snapshot")
                    if isinstance(snapshot, dict) and isinstance(snapshot.get("review_id"), str):
                        data["reviews"][snapshot["review_id"]] = snapshot
                self._state = data
        return self._state

    def snapshot(self, review_id: str) -> ReviewState | None:
        with self._transaction():
            raw = self._state_data()["reviews"].get(review_id)
            return None if raw is None else ReviewState.from_dict(raw)

    def append(self, event: dict[str, Any]) -> bool:
        """True — событие записано; False — тот же ``event_id`` уже был (идемпотентность)."""
        with self._transaction(write=True):
            if self._seen is None:
                self._seen = {str(e["event_id"]) for e in self.events()}
            if event["event_id"] in self._seen:
                return False
            if self.dir is not None:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(canonical_json(event) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            self._events = [*self.events(), event]
            self._seen.add(event["event_id"])
            return True

    def put(self, state: ReviewState) -> None:
        with self._transaction(write=True):
            self._state_data()["reviews"][state.review_id] = state.to_dict()
            if self.dir is not None:
                tmp = self.state_path.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(canonical_json(self._state_data()) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.state_path)


def _serialized(method):
    """Мутации потока сериализованы: два клиента могут отправить отзывы одновременно."""

    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self.store._transaction(write=True):
            return method(self, *args, **kwargs)

    return wrapped


class ReviewFlow:
    """Оркестратор потока: разработчик → два независимых клиента → интегрированная ревизия."""

    def __init__(self, state_dir: Path | str | None = None, *,
                 now: Callable[[], datetime] | None = None) -> None:
        self.store = ReviewStore(state_dir)
        self._now = now or (lambda: datetime.now(UTC))

    def _stamp(self) -> str:
        return self._now().isoformat()

    @_serialized
    def start(self, review_id: str, code: str, *, developer: str = DEVELOPER, key: str = "") -> ReviewState:
        if not isinstance(review_id, str) or not review_id.strip() or "|" in review_id:
            raise ReviewError("неверный review_id (пустой или содержит '|')")
        if not isinstance(code, str):
            raise ReviewError("код должен быть строкой")
        code_digest = digest(code)
        existing = self.store.snapshot(review_id)
        if existing is not None:
            if existing.code_digest == code_digest and existing.developer == developer:
                return existing
            raise ReviewError(f"review {review_id!r} уже создан с другим кодом")
        stamp = self._stamp()
        state = ReviewState(review_id, str(developer), code, code_digest, ReviewStatus.awaiting_feedback,
                            {}, None, 0, stamp, stamp)
        self._record(f"{review_id}|start|{code_digest}|{developer}|{key}", "start", state)
        return state

    @_serialized
    def feedback(self, review_id: str, client_id: str, items: Sequence[FeedbackItem | Mapping[str, Any]],
                 *, key: str = "") -> ReviewState:
        state = self._require(review_id)
        client = normalize_client(client_id)
        fb = ClientFeedback(client, tuple(items), key=key)
        fb_digest = fb.digest()
        previous = state.feedbacks.get(client)
        if previous is not None:
            if previous.digest() == fb_digest:
                return state
            raise ReviewError(f"{client}: отзыв уже подан с другим содержимым")
        if state.status is ReviewStatus.integrated:
            raise ReviewError("review уже интегрирован: начните новый review")
        _validate_feedback(fb, state.code)
        feedbacks = dict(state.feedbacks)
        feedbacks[client] = fb
        status = ReviewStatus.ready if len(feedbacks) == len(CLIENT_IDS) else ReviewStatus.awaiting_feedback
        updated = replace(state, feedbacks=feedbacks, status=status, updated_at=self._stamp())
        self._record(f"{review_id}|feedback|{client}|{fb_digest}", "feedback", updated,
                     payload={"client": client, "digest": fb_digest})
        return updated

    def submit_feedback(self, review_id: str, client_id: str, items: Sequence[FeedbackItem | Mapping[str, Any]],
                        *, key: str = "") -> ReviewState:
        """Псевдоним ``feedback`` в submit-стиле."""
        return self.feedback(review_id, client_id, items, key=key)

    def feedback_for(self, review_id: str, client_id: str) -> ClientFeedback | None:
        """Независимость: клиент видит только свой отзыв до интеграции."""
        state = self._require(review_id)
        return state.feedbacks.get(normalize_client(client_id))

    def aggregated_feedback(self, review_id: str) -> tuple[ClientFeedback, ...]:
        """Оба отзыва вместе доступны только после интеграции (до этого — ReviewError)."""
        state = self._require(review_id)
        if state.status is not ReviewStatus.integrated:
            raise ReviewError("второй клиент ещё не отправил отзыв: отзывы независимы")
        return tuple(state.feedbacks[c] for c in CLIENT_IDS)

    def can_integrate(self, review_id: str) -> bool:
        state = self._require(review_id)
        return all(c in state.feedbacks for c in CLIENT_IDS)

    @_serialized
    def integrate(self, review_id: str) -> ReviewState:
        state = self._require(review_id)
        if state.integration is not None:
            return state
        missing = [c for c in CLIENT_IDS if c not in state.feedbacks]
        if missing:
            raise ReviewError("интеграция требует отзывы обоих клиентов; нет: " + ", ".join(missing))
        result = integrate_feedback(state.code, state.feedbacks)
        parts = [state.code_digest, *(state.feedbacks[c].digest() for c in CLIENT_IDS)]
        updated = replace(state, integration=result, status=ReviewStatus.integrated,
                          revision=state.revision + 1, updated_at=self._stamp())
        self._record(f"{review_id}|integrate|{'|'.join(parts)}", "integrate", updated,
                     payload={"digest": result.digest, "improved": result.improved})
        return updated

    def result(self, review_id: str) -> Integration | None:
        return self._require(review_id).integration

    def final_code(self, review_id: str) -> str:
        state = self._require(review_id)
        return state.integration.code if state.integration is not None else state.code

    def state(self, review_id: str) -> ReviewState:
        return self._require(review_id)

    def public_view(self, review_id: str) -> dict[str, Any]:
        """Снимок для контроллера: только реально поданные отзывы, без пустых слотов."""
        state = self._require(review_id)
        data = state.to_dict()
        for client in CLIENT_IDS:
            if client not in state.feedbacks:
                data["feedbacks"].pop(client, None)
        return data

    def client_view(self, review_id: str, client_id: str) -> dict[str, Any]:
        """Вид для клиента: только его собственный отзыв, до интеграции чужой не виден."""
        client = normalize_client(client_id)
        state = self._require(review_id)
        data = state.to_dict()
        other = CLIENT_IDS[1] if client == CLIENT_IDS[0] else CLIENT_IDS[0]
        if other in data["feedbacks"] and state.status is not ReviewStatus.integrated:
            data["feedbacks"].pop(other)
            data["status"] = str(ReviewStatus.awaiting_feedback)
        return data

    def history(self, review_id: str | None = None) -> tuple[dict[str, Any], ...]:
        return self.store.events(review_id)

    def _require(self, review_id: str) -> ReviewState:
        state = self.store.snapshot(review_id)
        if state is None:
            raise ReviewError(f"review {review_id!r} не найден")
        return state

    def _record(self, event_id: str, kind: str, state: ReviewState, *, payload: dict[str, Any] | None = None) -> None:
        event = {"event_id": event_id, "ts": self._stamp(), "kind": kind, "review_id": state.review_id,
                 "snapshot": state.to_dict(), "payload": payload or {}}
        if self.store.append(event):
            self.store.put(state)


def load_review(state_dir: Path | str, review_id: str) -> ReviewState | None:
    """Точка чтения для контроллера/преемника: состояние review с диска (None — нет такого)."""
    return ReviewFlow(state_dir).store.snapshot(review_id)
