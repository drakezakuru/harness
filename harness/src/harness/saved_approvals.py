"""Сохранённые решения владельца `once`/`always`/`reject` (S133-03, A1-Z2).

Три состояния подтверждения:

* ``once`` — разрешён только текущий вызов; на диск не пишется;
* ``always`` — project-scope, хранится в ``<workspace>/.harness/approvals.json``
  (атомарная запись, режим ``0600``); хранит **конкретный** ресурс действия
  (относительный путь, URL, ID скилла/роли, tool/server), а не «разрешить всё»;
* ``reject`` — состояние сессии: все ожидающие подтверждения отклоняются, новые
  запросы до явного сброса тоже; сбрасывается только новой сессией или
  ``clear_reject()``.

Плюс ``allow_session`` — разрешение в памяти на текущую сессию и текущую эпоху.

Политика неизменяема в пределах эпохи: ``epoch`` — sha256 от канонического JSON
``[approvals]`` + ``[permissions]`` + байтов ``policy.toml`` + версии схемы. При
смене эпохи сохранённые ``always`` не применяются (и не удаляются), в журнал идёт
``approval_epoch_changed``.

``always``/``allow_session`` снимают только «режимный» вопрос: ``deny``,
``human_only``, явный ``ask`` политики и жёсткий пол SAFETY сильнее. Попытка
сохранить ``always`` на такой причине даёт ``approval_save_refused`` и
действует один раз.

Модуль не импортирует цикл и конфиг: он получает уже разобранный ``cfg`` (для
эпохи и настроек) и рабочую папку. Секретов не логирует: события проходят через
``safety.redact``, параметры действий в журнал не попадают.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.permissions import (
    DEFAULT_PROTECTED_CONTROLLER,
    PROMPT_USER_EFFECT,
    workspace_relative_path,
)
from harness.safety import (
    SHELL_ACTION_TYPES,
    never_blanket_reason,
    normalize_grant_command,
    redact,
)

SCHEMA_VERSION = 1
SCOPE = "project"
STORE_RELATIVE_PATH = Path(".harness") / "approvals.json"
POLICY_RELATIVE_PATH = Path(".harness") / "policy.toml"
MAX_ENTRIES = 64
MAX_PATTERN_CHARS = 512
MAX_EVENTS = 128

CHOICE_ONCE = "once"
CHOICE_ALWAYS = "always"
CHOICE_SESSION = "allow_session"
CHOICE_REJECT = "reject"
CHOICES = frozenset({CHOICE_ONCE, CHOICE_ALWAYS, CHOICE_SESSION, CHOICE_REJECT})

EVENT_SAVED = "approval_saved"
EVENT_SAVE_REFUSED = "approval_save_refused"
EVENT_EPOCH_CHANGED = "approval_epoch_changed"
EVENT_REJECTED_ALL = "approval_rejected_all"

CONFIRM_PROMPT = "Разрешить: o=один раз, a=всегда, r=отклонить все, n=нет [n]: "

_ONCE_WORDS = frozenset({"o", "once", "y", "yes", "д", "да", "1", "один"})
_ALWAYS_WORDS = frozenset({"a", "always", "всегда", "2", "все"})
_REJECT_WORDS = frozenset({"r", "reject", "отклонить", "отклонить все", "3"})
_SESSION_WORDS = frozenset({"s", "session", "сессия", "4"})

EventSink = Callable[[dict[str, Any]], None]

_PATH_ACTIONS = frozenset(
    {"read", "write", "edit", "grep", "search_text", "search_files", "code_search", "code_map"}
)
_URL_ACTIONS = frozenset({"web_fetch", "browser_open"})


class ApprovalStoreError(ValueError):
    """Некорректный store: вне workspace, не файл, битая схема при попытке записи."""


def normalize_choice(value: object) -> str | None:
    """Привести ответ адаптера к выбору.

    ``True`` — старый bool-confirm: «разрешить один раз». ``False``/``None``/
    пустая строка — отказ только для текущего действия (сессию не отклоняет).
    Строки: ``o|once|y|yes|д|да`` → once, ``a|always`` → always,
    ``s|session`` → allow_session, ``r|reject`` → reject.
    """
    if value is True:
        return CHOICE_ONCE
    if value is False or value is None:
        return None
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    if not text:
        return None
    if text in _ONCE_WORDS:
        return CHOICE_ONCE
    if text in _ALWAYS_WORDS:
        return CHOICE_ALWAYS
    if text in _REJECT_WORDS:
        return CHOICE_REJECT
    if text in _SESSION_WORDS:
        return CHOICE_SESSION
    return None


def parse_confirm_choice(text: str) -> str | None:
    """Ответ интерактивного меню CLI/TUI: ``o``/``a``/``r`` (+ ``s``, устаревшие y/n)."""
    return normalize_choice(text)


_LEGACY_YES = frozenset({"y", "yes", "д", "да"})


def owner_answer(text: object) -> bool | str:
    """Ответ владельца из интерактивного меню с bool-совместимостью.

    Старые утвердительные ответы (``y``/``yes``/``д``/``да``) возвращают ``True``,
    как прежний bool-confirm; новые буквы меню — ``once``/``always``/``reject``.
    Отказ/пусто — ``False`` (только текущее действие, не reject сессии).
    """
    choice = normalize_choice(text)
    if choice is None:
        return False
    if choice == CHOICE_ONCE and isinstance(text, str) and text.strip().casefold() in _LEGACY_YES:
        return True
    return choice


def _clean_pattern(value: str) -> str | None:
    if not value or len(value) > MAX_PATTERN_CHARS:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return None
    return value


def approval_pattern(action: Any) -> tuple[str, str] | None:
    """Конкретный ресурс действия для сохранения: ``(kind, value)`` или ``None``.

    Возвращаются только относительные пути внутри workspace и непустые ID/URL:
    «разрешить всё действие» сохранением не выражается. У действий без ресурса
    (``finish``, ``browser_screenshot``, ``todo_*``) паттерна нет — только ``once``.
    """
    kind = getattr(action, "type", "")
    params = getattr(action, "params", {}) or {}
    if not isinstance(params, Mapping):
        return None
    if kind in _PATH_ACTIONS:
        rel = workspace_relative_path(params.get("path"))
        return ("path", rel) if rel is not None and _clean_pattern(rel) else None
    if kind in _URL_ACTIONS:
        url = params.get("url")
        return ("url", url) if isinstance(url, str) and _clean_pattern(url) else None
    if kind == "web_search":
        query = params.get("query")
        return ("query", query) if isinstance(query, str) and _clean_pattern(query) else None
    if kind == "skill_view":
        name = params.get("name")
        return ("skill", name) if isinstance(name, str) and _clean_pattern(name) else None
    if kind == "spawn":
        role = params.get("role")
        return ("role", role) if isinstance(role, str) and _clean_pattern(role) else None
    if kind == "mcp_call":
        server, tool = params.get("server"), params.get("tool")
        if not (isinstance(server, str) and server and isinstance(tool, str) and tool):
            return None
        composite = json.dumps({"server": server, "tool": tool}, sort_keys=True, separators=(",", ":"))
        return ("mcp", composite) if _clean_pattern(composite) else None
    if kind == "browser_click":
        # Подпись без страницы неоднозначна: предпочитаем точный selector.
        for param, label in (("selector", "selector"), ("label", "label")):
            value = params.get(param)
            if isinstance(value, str) and _clean_pattern(value):
                return (label, value)
        return None
    if kind == "browser_type":
        # Текст ввода не сохраняется (там могут быть секреты); только selector.
        selector = params.get("selector")
        return ("selector", selector) if isinstance(selector, str) and _clean_pattern(selector) else None
    if kind == "switch_llm":
        profile = params.get("profile")
        return ("profile", profile) if isinstance(profile, str) and _clean_pattern(profile) else None
    if kind in SHELL_ACTION_TYPES or "command" in params or "cmd" in params:
        # H08-S10-01: bind permanent grants strictly to exact normalized command + arguments.
        raw_cmd = params.get("command") if isinstance(params.get("command"), str) else params.get("cmd")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            return None
        raw_args = params.get("args")
        args_seq: list[str] | None = None
        if isinstance(raw_args, (list, tuple)) and all(isinstance(a, str) for a in raw_args):
            args_seq = list(raw_args)
        normalized = normalize_grant_command(raw_cmd, args_seq)
        return ("command", normalized) if normalized and _clean_pattern(normalized) else None
    return None


def _policy_bytes(workspace: Path) -> bytes:
    path = workspace / POLICY_RELATIVE_PATH
    try:
        info = path.lstat()
    except OSError:
        return b""
    if not stat.S_ISREG(info.st_mode):
        return b""
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _approvals_payload(cfg: Any) -> dict[str, Any]:
    section = getattr(cfg, "approvals", None)
    return {
        "human_only": list(getattr(section, "human_only", ()) or ()),
        "auto_approve": sorted(getattr(section, "auto_approve", ()) or ()),
    }


def _permissions_payload(cfg: Any) -> list[Any]:
    section = getattr(cfg, "permissions", None)
    rules = getattr(section, "rules", ()) or ()
    return [dict(rule) if isinstance(rule, Mapping) else rule for rule in rules]


def policy_epoch(cfg: Any, workspace: str | Path) -> str:
    """sha256 от ``[approvals]`` + ``[permissions]`` + bytes policy.toml + схемы."""
    payload = {
        "schema": SCHEMA_VERSION,
        "approvals": _approvals_payload(cfg),
        "permissions": _permissions_payload(cfg),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    digest.update(b"\x00policy.toml\x00")
    digest.update(_policy_bytes(Path(workspace)))
    return digest.hexdigest()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass(frozen=True)
class ApprovalEntry:
    """Сохранённый ``always``: конкретное действие + ресурс + эпоха сохранения."""

    action: str
    kind: str
    pattern: str
    epoch: str = ""
    saved_at: str = ""

    def __post_init__(self) -> None:
        if not self.action or self.action == "*" or not self.kind or not self.pattern:
            raise ApprovalStoreError("approval-запись: нужны конкретные action/kind/pattern")
        if any(char in self.action for char in "*?"):
            raise ApprovalStoreError("approval-запись: шаблоны в action запрещены")
        if _clean_pattern(self.pattern) is None:
            raise ApprovalStoreError("approval-запись: недопустимый pattern")

    def to_dict(self) -> dict[str, str]:
        return {
            "action": self.action,
            "kind": self.kind,
            "pattern": self.pattern,
            "epoch": self.epoch,
            "saved_at": self.saved_at,
        }

    @classmethod
    def from_dict(cls, raw: object) -> ApprovalEntry | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            entry = cls(
                action=str(raw.get("action") or ""),
                kind=str(raw.get("kind") or ""),
                pattern=str(raw.get("pattern") or ""),
                epoch=str(raw.get("epoch") or ""),
                saved_at=str(raw.get("saved_at") or ""),
            )
        except ApprovalStoreError:
            return None
        return entry

    def matches(self, action: Any) -> bool:
        if self.action != getattr(action, "type", ""):
            return False
        return approval_pattern(action) == (self.kind, self.pattern)


@dataclass(frozen=True)
class StoreSnapshot:
    epoch: str = ""
    entries: tuple[ApprovalEntry, ...] = ()
    updated_at: str = ""


def _ensure_inside(workspace: Path, target: Path) -> Path:
    root = workspace.resolve()
    path = target if target.is_absolute() else root / target
    resolved = path.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise ApprovalStoreError("store подтверждений должен лежать внутри workspace")
    return resolved


class ProjectApprovalStore:
    """``<workspace>/.harness/approvals.json``: чтение, атомарная запись 0600."""

    def __init__(self, workspace: str | Path, path: str | Path | None = None) -> None:
        self.workspace = Path(workspace)
        self.path = _ensure_inside(self.workspace, Path(path) if path is not None else STORE_RELATIVE_PATH)

    def load(self) -> StoreSnapshot:
        try:
            info = self.path.lstat()
        except OSError:
            return StoreSnapshot()
        if not stat.S_ISREG(info.st_mode):
            return StoreSnapshot()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return StoreSnapshot()
        if not isinstance(raw, Mapping) or raw.get("schema") != SCHEMA_VERSION or raw.get("scope") != SCOPE:
            return StoreSnapshot()
        epoch = raw.get("epoch") if isinstance(raw.get("epoch"), str) else ""
        entries: list[ApprovalEntry] = []
        raw_entries = raw.get("entries")
        if isinstance(raw_entries, list):
            for item in raw_entries:
                entry = ApprovalEntry.from_dict(item)
                if entry is not None:
                    entries.append(entry)
        return StoreSnapshot(
            epoch=epoch,
            entries=tuple(entries[-MAX_ENTRIES:]),
            updated_at=str(raw.get("updated_at") or ""),
        )

    def write(self, entries: Iterable[ApprovalEntry], epoch: str) -> None:
        """Атомарно заменить файл: temp 0600 + fsync + os.replace + fsync каталога."""
        payload = {
            "schema": SCHEMA_VERSION,
            "scope": SCOPE,
            "epoch": epoch,
            "entries": [entry.to_dict() for entry in list(entries)[-MAX_ENTRIES:]],
            "updated_at": _now(),
        }
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        parent = self.path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = parent / f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            view = memoryview(data)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("store подтверждений: короткая запись")
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        try:
            os.replace(temp, self.path)
        except OSError:
            try:
                temp.unlink()
            except OSError:
                pass
            raise
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


class SavedApprovals:
    """Состояние и store подтверждений одной сессии (общее для корня и детей)."""

    def __init__(self, store: ProjectApprovalStore, epoch: str, *, event_sink: EventSink | None = None,
                 enabled: bool = True) -> None:
        self.store = store
        self.epoch = epoch
        self.enabled = bool(enabled)
        self.events: list[dict[str, Any]] = []
        self.rejected = False
        self._sink = event_sink
        self._session: list[ApprovalEntry] = []
        self._saved: list[ApprovalEntry] = []
        self._loaded = False
        self._epoch_reported = False

    @classmethod
    def for_config(cls, cfg: Any, workspace: str | Path | None = None, *, epoch: str | None = None,
                   event_sink: EventSink | None = None, store_path: str | Path | None = None,
                   enabled: bool | None = None) -> SavedApprovals:
        """Собрать из конфига; ``[approvals].saved/store`` читаются, если объявлены."""
        section = getattr(cfg, "approvals", None)
        root = Path(workspace if workspace is not None else getattr(getattr(cfg, "workspace", None), "root", "."))
        declared_store = store_path if store_path is not None else getattr(section, "store", None)
        if enabled is None:
            enabled = bool(getattr(section, "saved", True))
        store = ProjectApprovalStore(root, declared_store)
        return cls(store, epoch if epoch is not None else policy_epoch(cfg, root),
                   event_sink=event_sink, enabled=enabled)

    # --- чтение ---
    @property
    def saved_entries(self) -> tuple[ApprovalEntry, ...]:
        self._ensure_loaded()
        return tuple(self._saved)

    @property
    def session_entries(self) -> tuple[ApprovalEntry, ...]:
        return tuple(self._session)

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        snapshot = self.store.load()
        self._saved = list(snapshot.entries)
        if snapshot.entries and snapshot.epoch and snapshot.epoch != self.epoch:
            self._report_epoch_changed(snapshot)

    def _report_epoch_changed(self, snapshot: StoreSnapshot) -> None:
        if self._epoch_reported:
            return
        self._epoch_reported = True
        self._emit({
            "event": EVENT_EPOCH_CHANGED,
            "scope": SCOPE,
            "stored_epoch": snapshot.epoch,
            "epoch": self.epoch,
            "entries": len(snapshot.entries),
            "reason": "политика изменилась: сохранённые always не применяются до новой записи",
        })

    def match(self, action: Any, *, reason: object = None) -> str | None:
        """Действующее сохранённое разрешение: ``always`` / ``allow_session`` / ``None``."""
        if not self.enabled or self.rejected:
            return None
        # H08-S03-09: ProtectedController files can never be bypassed by saved always/session.
        if DEFAULT_PROTECTED_CONTROLLER.check(action, self.store.workspace) is not None:
            return None
        # H08-S10-01: neverBlanket irreversible commands can never be bypassed by saved always/session.
        if never_blanket_reason(action) is not None:
            return None
        # H08-S01-06: prompt-user, deny, human_only, protected_controller, safety_floor never bypass.
        if reason is not None:
            if getattr(reason, "effect", None) in {"deny", PROMPT_USER_EFFECT}:
                return None
            if getattr(reason, "source", None) in {
                "prompt_user",
                "protected_controller",
                "human_only",
                "safety_floor",
            }:
                return None
        self._ensure_loaded()
        if any(entry.epoch == self.epoch and entry.matches(action) for entry in self._session):
            return CHOICE_SESSION
        if any(entry.epoch == self.epoch and entry.matches(action) for entry in self._saved):
            return CHOICE_ALWAYS
        return None

    # --- запись решения ---
    def choose(self, choice: object, action: Any, reason: object = None) -> str | None:
        """Применить ответ владельца; возвращает фактическое решение.

        ``once``/``None`` ничего не пишут. ``always`` при запрете (deny,
        human_only, явный ask политики, SAFETY-пол, нет ресурса) даёт
        ``approval_save_refused`` и действует один раз.
        """
        effective = normalize_choice(choice)
        if effective is None:
            return None
        if effective == CHOICE_REJECT:
            self.reject()
            return CHOICE_REJECT
        if effective == CHOICE_ONCE:
            return CHOICE_ONCE
        refusal = self._save_refusal(action, reason)
        if refusal is not None:
            self._emit({
                "event": EVENT_SAVE_REFUSED,
                "scope": "session" if effective == CHOICE_SESSION else SCOPE,
                "action_type": getattr(action, "type", "?"),
                "choice": effective,
                "reason": redact(refusal)[:300],
            })
            return CHOICE_ONCE
        kind, pattern = approval_pattern(action)  # проверено в _save_refusal
        entry = ApprovalEntry(action=str(getattr(action, "type", "")), kind=kind, pattern=pattern,
                              epoch=self.epoch, saved_at=_now())
        if effective == CHOICE_SESSION:
            self._session.append(entry)
            return CHOICE_SESSION
        self._ensure_loaded()
        # Перед записью перечитываем store: другая сессия могла сохранить свои always.
        snapshot = self.store.load()
        merged: list[ApprovalEntry] = []
        seen: set[tuple[str, str, str]] = set()
        for item in (*snapshot.entries, *self._saved):
            key = (item.action, item.kind, item.pattern)
            if key not in seen:
                seen.add(key)
                merged.append(item)
        entries = [item for item in merged
                   if not (item.action == entry.action and item.kind == entry.kind and item.pattern == entry.pattern)]
        entries.append(entry)
        try:
            self.store.write(entries, self.epoch)
        except (OSError, ApprovalStoreError) as exc:
            self._emit({
                "event": EVENT_SAVE_REFUSED,
                "scope": SCOPE,
                "action_type": entry.action,
                "choice": CHOICE_ALWAYS,
                "reason": redact(f"store не записан: {type(exc).__name__}")[:300],
            })
            return CHOICE_ONCE
        self._saved = entries
        self._emit({
            "event": EVENT_SAVED,
            "scope": SCOPE,
            "action_type": entry.action,
            "resource": entry.kind,
            "pattern": redact(entry.pattern)[:MAX_PATTERN_CHARS],
            "epoch": entry.epoch,
        })
        return CHOICE_ALWAYS

    def _save_refusal(self, action: Any, reason: object) -> str | None:
        if not self.enabled:
            return "сохранённые разрешения отключены ([approvals].saved = false)"
        if getattr(reason, "effect", None) == "deny":
            return "действие запрещено политикой (deny): always не сохраняется"
        if getattr(reason, "effect", None) == PROMPT_USER_EFFECT:
            return "правило prompt-user сильнее always: сохранение отклонено"
        source = getattr(reason, "source", "mode")
        if source == "prompt_user":
            return "правило prompt-user сильнее always: сохранение отклонено"
        if source == "protected_controller" or DEFAULT_PROTECTED_CONTROLLER.check(action, self.store.workspace) is not None:
            return "защищённый контроллер (ProtectedController) сильнее always: сохранение отклонено"
        if source == "human_only":
            return "правило human_only сильнее always: сохранение отклонено"
        if source == "safety_floor":
            return "жёсткий пол SAFETY сильнее always: сохранение отклонено"
        nb_reason = never_blanket_reason(action)
        if nb_reason is not None:
            return f"необратимая команда (neverBlanket): постоянное разрешение запрещено ({nb_reason})"
        if source != "mode":
            return f"вопрос задан политикой ({source}), а не режимом: always не сохраняется"
        if approval_pattern(action) is None:
            return "у действия нет конкретного ресурса (path/url/skill/role): сохранять нечего"
        return None

    # --- reject ---
    def reject(self) -> bool:
        """Отклонить все ожидающие подтверждения; True — состояние включено впервые."""
        first = not self.rejected
        self.rejected = True
        if first:
            self._emit({
                "event": EVENT_REJECTED_ALL,
                "scope": "session",
                "reason": "владелец отклонил все ожидающие подтверждения; сброс — новой сессией",
            })
        return first

    def clear_reject(self) -> None:
        """Явный сброс reject владельцем; новая сессия сбрасывает его сама."""
        self.rejected = False

    # --- чекпоинт ---
    def state(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "rejected": self.rejected,
            "session": [entry.to_dict() for entry in self._session],
        }

    def restore(self, raw: object) -> None:
        if not isinstance(raw, Mapping):
            return
        # Отказ и разрешения сессии живут только в своей эпохе; always читается из store.
        self.rejected = bool(raw.get("rejected", False))
        if raw.get("epoch") != self.epoch:
            self._session = []
            return
        entries: list[ApprovalEntry] = []
        saved = raw.get("session")
        if isinstance(saved, list):
            for item in saved[-MAX_ENTRIES:]:
                entry = ApprovalEntry.from_dict(item)
                if entry is not None and entry.epoch == self.epoch:
                    entries.append(entry)
        self._session = entries

    # --- журнал ---
    def _emit(self, event: dict[str, Any]) -> None:
        record = dict(event)
        name = record.get("event") or record.get("kind")
        # Журнал сессии различает события по `kind`; поле ресурса (path/url/…)
        # называется `resource`, чтобы не подменять имя события.
        record["event"] = name
        record["kind"] = name
        self.events.append(record)
        if len(self.events) > MAX_EVENTS:
            del self.events[:len(self.events) - MAX_EVENTS]
        sink = self._sink
        if sink is None:
            return
        try:
            sink(dict(record))
        except Exception:  # noqa: BLE001 — сбой журнала не меняет решение
            pass
