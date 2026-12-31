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

Эпоха политики детерминированна: ``epoch`` — sha256 от канонического JSON
``[approvals]`` + ``[permissions]`` + эффективного ``[approvals].saved`` + байтов
``policy.toml`` (отсутствие файла и читаемый пустой файл различаются) + версии
схемы. При наблюдаемой смене эпохи/``enabled`` сохранённые ``always`` не
применяются (и не удаляются): schema 2 хранит монотонный локальный witness
``generation``, который увеличивается при каждом наблюдённом переходе; локальный
floor не позволяет уменьшать или повторно использовать generation после
наблюдённых пропажи store, legacy-файла или stale-заголовка.

Это только локальное наблюдение переходов, а не криптографическая или глобальная
гарантия: переходы, не наблюдавшиеся этим store, не доказываются. Старые записи
schema 1 сохраняются как legacy Generation 0 / unknown только для аудита и
никогда не дают разрешения; после миграции нужно новое жестовое ``always`` на
конкретный ресурс (профиль не стирается). Смешанные старые schema-1 и новые
schema-2 писатели не поддерживаются: старый писатель может откатить/перезаписать
store, и никакой небезопасный вывод из этого не делается. После ``os.replace``
установленные байты и inode проверяются заново; при сбое ``fsync`` каталога
грант остаётся доступным только с явным ``durability_unknown=True`` в событиях
и результате записи (никогда не выдаётся за подтверждённо durable).

``always``/``allow_session`` снимают только «режимный» вопрос: ``deny``,
``human_only``, явный ``ask`` политики и жёсткий пол SAFETY сильнее. Попытка
сохранить ``always`` на такой причине даёт ``approval_save_refused`` и
действует один раз.

Модуль не импортирует цикл и конфиг: он получает уже разобранный ``cfg`` (для
эпохи и настроек) и рабочую папку. Секретов не логирует: события проходят через
``safety.redact``, параметры действий в журнал не попадают.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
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

SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSION = 1
SCOPE = "project"
STORE_RELATIVE_PATH = Path(".harness") / "approvals.json"
POLICY_RELATIVE_PATH = Path(".harness") / "policy.toml"
LOCK_RELATIVE_PATH = Path(".harness")
MAX_ENTRIES = 64
MAX_PATTERN_CHARS = 512
MAX_EVENTS = 128
MAX_STORE_BYTES = 1024 * 1024

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_TEMP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

CHOICE_ONCE = "once"
CHOICE_ALWAYS = "always"
CHOICE_SESSION = "allow_session"
CHOICE_REJECT = "reject"
CHOICES = frozenset({CHOICE_ONCE, CHOICE_ALWAYS, CHOICE_SESSION, CHOICE_REJECT})

EVENT_SAVED = "approval_saved"
EVENT_SAVE_REFUSED = "approval_save_refused"
EVENT_EPOCH_CHANGED = "approval_epoch_changed"
EVENT_REJECTED_ALL = "approval_rejected_all"
EVENT_STORE_ERROR = "approval_store_error"
EVENT_DURABILITY_UNKNOWN = "approval_durability_unknown"

CONFIRM_PROMPT = (
    "Только это действие и ресурс, если политика разрешает запомнить выбор.\n"
    "Разрешить: o=один раз, s=на сеанс, a=сохранить в проекте, r=отклонить все в сеансе, n=нет [n]: "
)

_ONCE_WORDS = frozenset({"o", "once", "y", "yes", "д", "да", "1", "один"})
_ALWAYS_WORDS = frozenset({"a", "always", "всегда", "2", "все"})
_REJECT_WORDS = frozenset({"r", "reject", "отклонить", "отклонить все", "3"})
_SESSION_WORDS = frozenset({CHOICE_SESSION, "s", "session", "сессия", "4"})

EventSink = Callable[[dict[str, Any]], None]

_PATH_ACTIONS = frozenset(
    {"read", "write", "edit", "grep", "search_text", "search_files", "code_search", "code_map"}
)
_URL_ACTIONS = frozenset({"web_fetch", "browser_open"})


class ApprovalStoreError(ValueError):
    """Некорректный/небезопасный store или policy.toml: типизированный отказ."""

    def __init__(self, message: str, *, code: str = "store_invalid") -> None:
        self.code = code
        self.error_code = code
        super().__init__(message)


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


def _canonical_workspace(workspace: str | Path) -> Path:
    """Канонический путь workspace: легитимный symlink корня разрешается."""
    try:
        return Path(workspace).resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ApprovalStoreError("workspace: недопустимый путь", code="workspace_invalid") from exc


def _open_root_fd(root: Path, *, create: bool, code_prefix: str,
                  require_private: bool = False) -> int | None:
    if create:
        try:
            os.makedirs(os.fspath(root), mode=0o700, exist_ok=True)
        except OSError as exc:
            raise ApprovalStoreError(
                f"каталог {code_prefix} недоступен", code=f"{code_prefix}_unreadable"
            ) from exc
    try:
        fd = os.open(os.fspath(root), _DIR_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ApprovalStoreError(
                f"корень {code_prefix} — symlink", code=f"{code_prefix}_symlink"
            ) from exc
        if exc.errno == errno.ENOTDIR:
            raise ApprovalStoreError(
                f"корень {code_prefix} не каталог", code=f"{code_prefix}_not_directory"
            ) from exc
        raise ApprovalStoreError(
            f"корень {code_prefix} не читается", code=f"{code_prefix}_unreadable"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ApprovalStoreError(
                f"корень {code_prefix} не каталог", code=f"{code_prefix}_not_directory"
            )
        if info.st_uid != os.getuid():
            raise ApprovalStoreError(
                f"корень {code_prefix} принадлежит другому UID",
                code=f"{code_prefix}_owner_mismatch",
            )
        mode = stat.S_IMODE(info.st_mode)
        forbidden = 0o022 if require_private else 0o002
        if mode & forbidden:
            raise ApprovalStoreError(
                f"корень {code_prefix} доступен на запись группе/миру",
                code=f"{code_prefix}_nonprivate",
            )
        return fd
    except Exception:
        os.close(fd)
        raise


def _open_child_dir_fd(parent_fd: int, name: str, *, create: bool, mode: int = 0o700,
                       require_private: bool = True, code_prefix: str = "store") -> int:
    try:
        info = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            os.mkdir(name, mode, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise ApprovalStoreError(
                f"каталог {code_prefix} не создан", code=f"{code_prefix}_unwritable"
            ) from exc
        try:
            info = os.lstat(name, dir_fd=parent_fd)
        except OSError as exc:
            raise ApprovalStoreError(
                f"каталог {code_prefix} не читается", code=f"{code_prefix}_unreadable"
            ) from exc
    except OSError as exc:
        raise ApprovalStoreError(
            f"каталог {code_prefix} не читается", code=f"{code_prefix}_unreadable"
        ) from exc
    if stat.S_ISLNK(info.st_mode):
        raise ApprovalStoreError(
            f"каталог {code_prefix} — symlink", code=f"{code_prefix}_symlink"
        )
    if not stat.S_ISDIR(info.st_mode):
        raise ApprovalStoreError(
            f"каталог {code_prefix} не каталог", code=f"{code_prefix}_not_directory"
        )
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ApprovalStoreError(
                f"каталог {code_prefix} — symlink", code=f"{code_prefix}_symlink"
            ) from exc
        raise ApprovalStoreError(
            f"каталог {code_prefix} не открывается", code=f"{code_prefix}_unreadable"
        ) from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISDIR(opened.st_mode):
            raise ApprovalStoreError(
                f"каталог {code_prefix} не каталог", code=f"{code_prefix}_not_directory"
            )
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise ApprovalStoreError(
                f"каталог {code_prefix} изменился", code=f"{code_prefix}_changed"
            )
        if opened.st_uid != os.getuid():
            raise ApprovalStoreError(
                f"каталог {code_prefix} чужой", code=f"{code_prefix}_owner_mismatch"
            )
        if require_private and stat.S_IMODE(opened.st_mode) & 0o022:
            raise ApprovalStoreError(
                f"каталог {code_prefix} доступен на запись группе/миру",
                code=f"{code_prefix}_nonprivate",
            )
        return fd
    except Exception:
        os.close(fd)
        raise


def _read_policy_state(workspace: str | Path) -> tuple[bool, bytes]:
    canonical = _canonical_workspace(workspace)
    root_fd = _open_root_fd(canonical, create=False, code_prefix="policy")
    if root_fd is None:
        return False, b""
    try:
        try:
            harness_fd = _open_child_dir_fd(
                root_fd, LOCK_RELATIVE_PATH.name, create=False, require_private=True,
                code_prefix="policy",
            )
        except FileNotFoundError:
            return False, b""
        try:
            name = POLICY_RELATIVE_PATH.name
            try:
                info = os.lstat(name, dir_fd=harness_fd)
            except FileNotFoundError:
                return False, b""
            except OSError as exc:
                raise ApprovalStoreError(
                    "policy.toml недоступен", code="policy_unreadable"
                ) from exc
            if stat.S_ISLNK(info.st_mode):
                raise ApprovalStoreError("policy.toml — symlink", code="policy_symlink")
            if not stat.S_ISREG(info.st_mode):
                raise ApprovalStoreError(
                    "policy.toml не обычный файл", code="policy_not_regular"
                )
            if info.st_uid != os.getuid():
                raise ApprovalStoreError(
                    "policy.toml чужой", code="policy_owner_mismatch"
                )
            if stat.S_IMODE(info.st_mode) & 0o002:
                raise ApprovalStoreError(
                    "policy.toml доступен на запись миру", code="policy_nonprivate"
                )
            try:
                fd = os.open(name, _READ_FLAGS, dir_fd=harness_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ApprovalStoreError(
                        "policy.toml — symlink", code="policy_symlink"
                    ) from exc
                raise ApprovalStoreError(
                    "policy.toml не читается", code="policy_unreadable"
                ) from exc
            try:
                opened = os.fstat(fd)
                if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
                    info.st_dev, info.st_ino
                ):
                    raise ApprovalStoreError(
                        "policy.toml изменился при открытии", code="policy_changed"
                    )
                data = bytearray()
                try:
                    while True:
                        chunk = os.read(fd, 65536)
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > MAX_STORE_BYTES:
                            raise ApprovalStoreError(
                                "policy.toml слишком велик", code="policy_too_large"
                            )
                except OSError as exc:
                    raise ApprovalStoreError(
                        "policy.toml не читается", code="policy_unreadable"
                    ) from exc
                return True, bytes(data)
            finally:
                os.close(fd)
        finally:
            os.close(harness_fd)
    finally:
        os.close(root_fd)


def _policy_bytes(workspace: Path) -> bytes:
    """Байты policy.toml; отсутствие файла — b"", нечитаемый/симлинк — отказ."""
    present, data = _read_policy_state(workspace)
    return data if present else b""


def _effective_enabled(cfg: Any, enabled: bool | None = None) -> bool:
    if enabled is not None:
        return bool(enabled)
    section = getattr(cfg, "approvals", None)
    return bool(getattr(section, "saved", True))


def _approvals_payload(cfg: Any, *, enabled: bool | None = None) -> dict[str, Any]:
    section = getattr(cfg, "approvals", None)
    return {
        "human_only": list(getattr(section, "human_only", ()) or ()),
        "auto_approve": sorted(getattr(section, "auto_approve", ()) or ()),
        "saved": _effective_enabled(cfg, enabled),
    }


def _permissions_payload(cfg: Any) -> list[Any]:
    section = getattr(cfg, "permissions", None)
    rules = getattr(section, "rules", ()) or ()
    return [dict(rule) if isinstance(rule, Mapping) else rule for rule in rules]


def policy_epoch(cfg: Any, workspace: str | Path, *, enabled: bool | None = None) -> str:
    """sha256 от ``[approvals]`` + ``[permissions]`` + effective saved + policy.toml + схемы."""
    payload = {
        "schema": SCHEMA_VERSION,
        "approvals": _approvals_payload(cfg, enabled=enabled),
        "permissions": _permissions_payload(cfg),
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    digest.update(b"\x00policy.toml\x00")
    present, policy = _read_policy_state(Path(workspace))
    if present:
        digest.update(b"\x01")
        digest.update(len(policy).to_bytes(8, "big"))
        digest.update(policy)
    else:
        digest.update(b"\x00")
    return digest.hexdigest()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass(frozen=True)
class ApprovalEntry:
    """Сохранённый ``always``: конкретное действие + ресурс + эпоха/generation.

    ``generation == 0`` (и ``legacy`` из schema 1) — неизвестное/старое
    происхождение только для аудита; такие записи никогда не дают разрешения.
    """

    action: str
    kind: str
    pattern: str
    epoch: str = ""
    saved_at: str = ""
    generation: int = 0
    legacy: bool = False

    def __post_init__(self) -> None:
        if not self.action or self.action == "*" or not self.kind or not self.pattern:
            raise ApprovalStoreError(
                "approval-запись: нужны конкретные action/kind/pattern", code="entry_invalid"
            )
        if any(char in self.action for char in "*?"):
            raise ApprovalStoreError(
                "approval-запись: шаблоны в action запрещены", code="entry_invalid"
            )
        if _clean_pattern(self.pattern) is None:
            raise ApprovalStoreError("approval-запись: недопустимый pattern", code="entry_invalid")
        if type(self.generation) is not int or self.generation < 0:
            raise ApprovalStoreError(
                "approval-запись: generation должен быть неотрицательным int",
                code="entry_invalid_generation",
            )
        if type(self.legacy) is not bool:
            raise ApprovalStoreError(
                "approval-запись: legacy должен быть bool", code="entry_invalid_legacy"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "kind": self.kind,
            "pattern": self.pattern,
            "epoch": self.epoch,
            "saved_at": self.saved_at,
            "generation": self.generation,
            "legacy": self.legacy,
        }

    @classmethod
    def from_dict(cls, raw: object) -> ApprovalEntry | None:
        if not isinstance(raw, Mapping):
            return None
        try:
            generation = raw.get("generation", 0)
            legacy = raw.get("legacy", False)
            entry = cls(
                action=str(raw.get("action") or ""),
                kind=str(raw.get("kind") or ""),
                pattern=str(raw.get("pattern") or ""),
                epoch=str(raw.get("epoch") or ""),
                saved_at=str(raw.get("saved_at") or ""),
                generation=generation,
                legacy=legacy,
            )
        except ApprovalStoreError:
            return None
        return entry

    def matches(self, action: Any) -> bool:
        if self.action != getattr(action, "type", ""):
            return False
        return approval_pattern(action) == (self.kind, self.pattern)


@dataclass(frozen=True)
class StoreWriteResult:
    """Итог записи store.

    ``durability_unknown=True`` значит: файл заменён, побайтно и по inode
    проверен, но fsync каталога не подтверждён — данные доступны сейчас, но
    их сохранность после сбоя питания не гарантирована.
    """

    durability_unknown: bool = False
    generation: int = 0


@dataclass(frozen=True)
class StoreSnapshot:
    epoch: str = ""
    entries: tuple[ApprovalEntry, ...] = ()
    updated_at: str = ""
    schema: int = 0
    generation: int = 0
    enabled: bool | None = None
    exists: bool = False
    legacy: bool = False
    identity: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class _LockedView:
    root_fd: int
    lock_fd: int
    parent_fd: int
    name: str


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ApprovalStoreError("store подтверждений: повтор ключа JSON", code="store_malformed")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> Any:
    raise ApprovalStoreError("store подтверждений: недопустимая JSON-константа", code="store_malformed")


def _strict_entry(raw: object, *, schema: int) -> ApprovalEntry:
    if type(raw) is not dict:
        raise ApprovalStoreError("store подтверждений: запись не объект", code="store_malformed")
    allowed = {"action", "kind", "pattern", "epoch", "saved_at"}
    if schema == 2:
        allowed = allowed | {"generation", "legacy"}
    if set(raw) - allowed:
        raise ApprovalStoreError("store подтверждений: неизвестные поля записи", code="store_malformed")
    for key in ("action", "kind", "pattern"):
        if type(raw.get(key)) is not str:
            raise ApprovalStoreError("store подтверждений: тип поля записи", code="store_malformed")
    epoch = raw.get("epoch", "")
    if type(epoch) is not str:
        raise ApprovalStoreError("store подтверждений: тип epoch записи", code="store_malformed")
    saved_at = raw.get("saved_at", "")
    if type(saved_at) is not str:
        raise ApprovalStoreError("store подтверждений: тип saved_at записи", code="store_malformed")
    generation = 0
    legacy = schema == 1
    if schema == 2:
        if "generation" not in raw:
            raise ApprovalStoreError("store подтверждений: нет generation записи", code="store_malformed")
        generation = raw.get("generation")
        if type(generation) is not int or generation < 0:
            raise ApprovalStoreError("store подтверждений: тип generation записи", code="store_malformed")
        legacy = raw.get("legacy", False)
        if type(legacy) is not bool:
            raise ApprovalStoreError("store подтверждений: тип legacy записи", code="store_malformed")
    try:
        return ApprovalEntry(
            action=raw["action"], kind=raw["kind"], pattern=raw["pattern"],
            epoch=epoch, saved_at=saved_at, generation=generation, legacy=legacy,
        )
    except ApprovalStoreError as exc:
        raise ApprovalStoreError("store подтверждений: недопустимая запись", code="store_malformed") from exc


def _parse_store_bytes(data: bytes, *, identity: tuple[int, int, int, int]) -> StoreSnapshot:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ApprovalStoreError("store подтверждений: не UTF-8", code="store_malformed") from exc
    try:
        raw = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_json_constant,
        )
    except ApprovalStoreError:
        raise
    except RecursionError:
        raise ApprovalStoreError(
            "store подтверждений: слишком глубокая вложенность JSON", code="store_malformed"
        ) from None
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ApprovalStoreError("store подтверждений: битый JSON", code="store_malformed") from exc
    if type(raw) is not dict:
        raise ApprovalStoreError("store подтверждений: корень не объект", code="store_malformed")
    schema = raw.get("schema")
    if type(schema) is not int:
        raise ApprovalStoreError("store подтверждений: тип schema", code="store_malformed")
    if raw.get("scope") != SCOPE:
        raise ApprovalStoreError("store подтверждений: область не project", code="store_malformed")
    entries_raw = raw.get("entries")
    if type(entries_raw) is not list:
        raise ApprovalStoreError("store подтверждений: entries не список", code="store_malformed")
    if schema == LEGACY_SCHEMA_VERSION:
        allowed = {"schema", "scope", "epoch", "entries", "updated_at"}
        if set(raw) - allowed:
            raise ApprovalStoreError("store подтверждений: неизвестные поля schema 1", code="store_malformed")
        epoch = raw.get("epoch", "")
        if type(epoch) is not str:
            raise ApprovalStoreError("store подтверждений: тип epoch", code="store_malformed")
        updated_at = raw.get("updated_at", "")
        if type(updated_at) is not str:
            raise ApprovalStoreError("store подтверждений: тип updated_at", code="store_malformed")
        entries = tuple(_strict_entry(item, schema=1) for item in entries_raw)[-MAX_ENTRIES:]
        return StoreSnapshot(
            epoch=epoch, entries=entries, updated_at=updated_at, schema=1,
            generation=0, enabled=None, exists=True, legacy=True, identity=identity,
        )
    if schema != SCHEMA_VERSION:
        raise ApprovalStoreError("store подтверждений: неизвестная schema", code="store_schema_unsupported")
    allowed = {"schema", "scope", "epoch", "enabled", "generation", "entries", "updated_at"}
    if set(raw) - allowed:
        raise ApprovalStoreError("store подтверждений: неизвестные поля", code="store_malformed")
    epoch = raw.get("epoch")
    if type(epoch) is not str:
        raise ApprovalStoreError("store подтверждений: тип epoch", code="store_malformed")
    enabled = raw.get("enabled")
    if type(enabled) is not bool:
        raise ApprovalStoreError("store подтверждений: тип enabled", code="store_malformed")
    generation = raw.get("generation")
    if type(generation) is not int or generation < 1:
        raise ApprovalStoreError("store подтверждений: тип generation", code="store_malformed")
    updated_at = raw.get("updated_at", "")
    if type(updated_at) is not str:
        raise ApprovalStoreError("store подтверждений: тип updated_at", code="store_malformed")
    entries = tuple(_strict_entry(item, schema=2) for item in entries_raw)[-MAX_ENTRIES:]
    return StoreSnapshot(
        epoch=epoch, entries=entries, updated_at=updated_at, schema=2,
        generation=generation, enabled=enabled, exists=True, legacy=False, identity=identity,
    )


def _store_payload(snapshot: StoreSnapshot) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "scope": SCOPE,
        "epoch": snapshot.epoch,
        "enabled": snapshot.enabled,
        "generation": snapshot.generation,
        "entries": [entry.to_dict() for entry in snapshot.entries[-MAX_ENTRIES:]],
        "updated_at": snapshot.updated_at or _now(),
    }


def _ensure_inside(workspace: Path, target: Path) -> Path:
    root = workspace.resolve()
    if target.is_absolute():
        lexical = Path(os.path.normpath(os.fspath(target)))
    else:
        if any(part == ".." for part in target.parts):
            raise ApprovalStoreError(
                "store подтверждений должен лежать внутри workspace", code="store_outside_workspace"
            )
        lexical = Path(os.path.normpath(os.fspath(root / target)))
    if not lexical.is_relative_to(root) or lexical == root:
        raise ApprovalStoreError(
            "store подтверждений должен лежать внутри workspace", code="store_outside_workspace"
        )
    return lexical


def _validate_store_stat(info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode):
        raise ApprovalStoreError("store подтверждений — symlink", code="store_symlink")
    if not stat.S_ISREG(info.st_mode):
        raise ApprovalStoreError("store подтверждений не обычный файл", code="store_not_regular")
    if info.st_uid != os.getuid():
        raise ApprovalStoreError("store подтверждений принадлежит другому UID", code="store_owner_mismatch")
    if info.st_nlink != 1:
        raise ApprovalStoreError("store подтверждений имеет жёсткие ссылки", code="store_hardlink")
    mode = stat.S_IMODE(info.st_mode)
    if mode != 0o600:
        if not (mode & 0o400):
            raise ApprovalStoreError("store подтверждений не читается", code="store_unreadable")
        raise ApprovalStoreError("store подтверждений должен иметь режим 0600", code="store_nonprivate")


class ProjectApprovalStore:
    """``<workspace>/.harness/approvals.json``: строгое чтение, атомарная запись 0600.

    Блокировка берётся через ``flock`` на стабильном dirfd каталога-держателя
    (``.harness`` для стандартного store, сам workspace для корневого custom
    store ``store = "approvals.json"``), а не на inode файла, который заменяется
    при каждой записи. Наблюдение/выбор/слияние сериализуются.

    Совместимость путей: корень workspace канонизируется (легитимный symlink
    корня разрешается один раз), должен принадлежать текущему UID и не быть
    доступным на запись миру; группа может писать в корень (обычный umask 0002),
    но каталог-держатель store и каждый промежуточный каталог должны быть
    реальными (без symlink), принадлежать UID и не быть доступны на запись
    группе/миру (``mode & 0o022 == 0``). Иначе — типизированный
    ``ApprovalStoreError`` без выдачи разрешений и без записи/clobber.
    """

    def __init__(self, workspace: str | Path, path: str | Path | None = None) -> None:
        self.workspace = _canonical_workspace(workspace)
        target = Path(path) if path is not None else STORE_RELATIVE_PATH
        self.path = _ensure_inside(self.workspace, target)
        self._rel_parts = self.path.relative_to(self.workspace).parts
        self._store_name = self._rel_parts[-1]
        self._parent_parts = self._rel_parts[:-1]
        if self._parent_parts and self._parent_parts[0] == LOCK_RELATIVE_PATH.name:
            self._lock_parts = (LOCK_RELATIVE_PATH.name,)
        else:
            self._lock_parts = self._parent_parts
        self.last_write_durability_unknown = False

    def _open_dir_from(self, base_fd: int, parts: tuple[str, ...], *, create: bool) -> int:
        current = os.dup(base_fd)
        try:
            for part in parts:
                nxt = _open_child_dir_fd(current, part, create=create, code_prefix="store")
                os.close(current)
                current = nxt
            return current
        except Exception:
            os.close(current)
            raise

    def _open_store_parent(self, root_fd: int, lock_fd: int, *, create: bool) -> int:
        if self._parent_parts == self._lock_parts:
            return os.dup(lock_fd)
        if self._lock_parts and self._parent_parts[:len(self._lock_parts)] == self._lock_parts:
            return self._open_dir_from(lock_fd, self._parent_parts[len(self._lock_parts):], create=create)
        return self._open_dir_from(root_fd, self._parent_parts, create=create)

    @contextmanager
    def _locked_store(self, *, create: bool) -> Iterator[_LockedView | None]:
        root_fd = _open_root_fd(
            self.workspace, create=create, code_prefix="store",
            require_private=not self._lock_parts,
        )
        if root_fd is None:
            yield None
            return
        lock_fd = -1
        parent_fd = -1
        locked = False
        try:
            try:
                if self._lock_parts:
                    lock_fd = self._open_dir_from(root_fd, self._lock_parts, create=create)
                else:
                    lock_fd = os.dup(root_fd)
            except FileNotFoundError:
                yield None
                return
            try:
                while True:
                    try:
                        fcntl.flock(lock_fd, fcntl.LOCK_EX)
                        locked = True
                        break
                    except InterruptedError:
                        continue
            except OSError as exc:
                raise ApprovalStoreError("store lock failed", code="store_lock_failed") from exc
            try:
                parent_fd = self._open_store_parent(root_fd, lock_fd, create=create)
            except FileNotFoundError:
                yield None
                return
            yield _LockedView(root_fd=root_fd, lock_fd=lock_fd, parent_fd=parent_fd, name=self._store_name)
        finally:
            if parent_fd >= 0:
                os.close(parent_fd)
            if locked and lock_fd >= 0:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            if lock_fd >= 0:
                os.close(lock_fd)
            os.close(root_fd)

    def _read_existing_locked(self, parent_fd: int, name: str) -> tuple[bytes, tuple[int, int, int, int]]:
        try:
            st = os.lstat(name, dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise ApprovalStoreError("store подтверждений недоступен", code="store_unreadable") from exc
        _validate_store_stat(st)
        try:
            fd = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ApprovalStoreError("store подтверждений — symlink", code="store_symlink") from exc
            raise ApprovalStoreError("store подтверждений не читается", code="store_unreadable") from exc
        try:
            opened = os.fstat(fd)
            _validate_store_stat(opened)
            if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                raise ApprovalStoreError("store подтверждений изменился при открытии", code="store_changed")
            data = bytearray()
            try:
                while True:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > MAX_STORE_BYTES:
                        raise ApprovalStoreError("store подтверждений слишком велик", code="store_too_large")
            except OSError as exc:
                raise ApprovalStoreError("store подтверждений не читается", code="store_unreadable") from exc
            after = os.fstat(fd)
            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns
            ):
                raise ApprovalStoreError("store подтверждений изменён при чтении", code="store_changed")
        finally:
            os.close(fd)
        identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        return bytes(data), identity

    def _load_locked(self, parent_fd: int, name: str) -> StoreSnapshot:
        try:
            raw, identity = self._read_existing_locked(parent_fd, name)
        except FileNotFoundError:
            return StoreSnapshot()
        return _parse_store_bytes(raw, identity=identity)

    @staticmethod
    def _verify_expected(expected: StoreSnapshot, current: StoreSnapshot) -> None:
        if expected.exists != current.exists:
            raise ApprovalStoreError("store подтверждений изменился до записи", code="store_changed")
        if not expected.exists:
            return
        if (expected.schema, expected.legacy) != (current.schema, current.legacy):
            raise ApprovalStoreError("store подтверждений изменился до записи", code="store_changed")
        if (expected.epoch, expected.enabled, expected.generation) != (
            current.epoch, current.enabled, current.generation
        ):
            raise ApprovalStoreError("store подтверждений изменился до записи", code="store_changed")
        if expected.identity is not None and current.identity != expected.identity:
            raise ApprovalStoreError("store подтверждений изменился до записи", code="store_changed")

    @staticmethod
    def _quarantine_installed(parent_fd: int, name: str) -> None:
        """Сохранить непроверенный установленный файл под карантинным именем (без удаления)."""
        qname = f".{name[:60]}.unverified.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.quarantine"
        try:
            os.rename(name, qname, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except OSError:
            pass

    def _write_locked(self, parent_fd: int, name: str, payload: dict[str, Any], *,
                      expected: StoreSnapshot) -> StoreWriteResult:
        self._verify_expected(expected, self._load_locked(parent_fd, name))
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        tmp_name = f".{name[:80]}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
        tmp_fd = -1
        created = False
        temp_dev = -1
        temp_ino = -1
        try:
            try:
                tmp_fd = os.open(tmp_name, _TEMP_FLAGS, 0o600, dir_fd=parent_fd)
                created = True
                os.fchmod(tmp_fd, 0o600)
                view = memoryview(data)
                while view:
                    written = os.write(tmp_fd, view)
                    if written <= 0:
                        raise OSError("short write")
                    view = view[written:]
                tmp_stat = os.fstat(tmp_fd)
                temp_dev, temp_ino = tmp_stat.st_dev, tmp_stat.st_ino
                os.fsync(tmp_fd)
            except OSError as exc:
                raise ApprovalStoreError("store подтверждений не записан", code="store_write_failed") from exc
            finally:
                if tmp_fd >= 0:
                    os.close(tmp_fd)
                    tmp_fd = -1
            self._verify_expected(expected, self._load_locked(parent_fd, name))
            try:
                os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except OSError as exc:
                raise ApprovalStoreError("store подтверждений не записан", code="store_write_failed") from exc
            created = False
            # Проверяем реально установленные байты и inode до отчёта о записи.
            try:
                installed_raw, installed_identity = self._read_existing_locked(parent_fd, name)
                if (installed_identity[0], installed_identity[1]) != (temp_dev, temp_ino) \
                        or installed_raw != data:
                    raise ApprovalStoreError(
                        "store подтверждений: установленный файл не совпал с записью",
                        code="store_verify_failed",
                    )
            except ApprovalStoreError:
                self._quarantine_installed(parent_fd, name)
                raise
            except OSError as exc:
                self._quarantine_installed(parent_fd, name)
                raise ApprovalStoreError(
                    "store подтверждений: установленный файл не проверен",
                    code="store_verify_failed",
                ) from exc
            durability_unknown = False
            try:
                os.fsync(parent_fd)
            except OSError:
                durability_unknown = True
            return StoreWriteResult(
                durability_unknown=durability_unknown,
                generation=int(payload.get("generation", 0)),
            )
        finally:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            if created:
                try:
                    os.unlink(tmp_name, dir_fd=parent_fd)
                except OSError:
                    pass

    def load(self) -> StoreSnapshot:
        try:
            with self._locked_store(create=False) as view:
                if view is None:
                    return StoreSnapshot()
                return self._load_locked(view.parent_fd, view.name)
        except ApprovalStoreError:
            raise
        except OSError as exc:
            raise ApprovalStoreError("store подтверждений недоступен", code="store_unreadable") from exc

    def write(self, entries: Iterable[ApprovalEntry], epoch: str, *, generation: int | None = None,
              enabled: bool | None = None) -> StoreWriteResult:
        """Атомарно заменить файл: temp 0600 + fsync + os.replace + fsync каталога.

        Прямой низкоуровневый вызов сохраняет schema 2, но записи с generation=0
        (или legacy) остаются неизвестными и никогда не дают разрешения.
        Явный ``generation`` должен быть строгим int (не bool) >= 1 и не может
        уменьшать или повторять уже записанное поколение существующего schema 2
        store. Возвращаемый ``StoreWriteResult.durability_unknown=True`` означает:
        файл установлен и проверен, но fsync каталога не подтверждён.
        """
        if type(epoch) is not str:
            raise ApprovalStoreError("store: epoch должен быть строкой", code="store_invalid_argument")
        if not isinstance(entries, (list, tuple)) and not isinstance(entries, Iterable):
            raise ApprovalStoreError("store: entries не итерируемы", code="store_invalid_argument")
        items = list(entries)
        if any(not isinstance(item, ApprovalEntry) for item in items):
            raise ApprovalStoreError("store: entries должны быть ApprovalEntry", code="store_invalid_argument")
        if enabled is not None and type(enabled) is not bool:
            raise ApprovalStoreError("store: enabled должен быть bool", code="store_invalid_argument")
        if generation is not None and (type(generation) is not int or generation < 1):
            raise ApprovalStoreError("store: generation должен быть целым int >= 1", code="store_invalid_argument")
        try:
            with self._locked_store(create=True) as view:
                if view is None:
                    raise ApprovalStoreError("store: каталог недоступен", code="store_unwritable")
                snapshot = self._load_locked(view.parent_fd, view.name)
                if generation is not None and snapshot.exists and snapshot.schema == SCHEMA_VERSION \
                        and generation <= snapshot.generation:
                    raise ApprovalStoreError(
                        "store: generation не может уменьшаться или повторяться",
                        code="store_generation_regression",
                    )
                gen = generation
                if gen is None:
                    gen = snapshot.generation + 1 if snapshot.exists else 1
                eff_enabled = bool(enabled) if enabled is not None else (
                    snapshot.enabled if snapshot.schema == 2 and snapshot.enabled is not None else True
                )
                written_entries = [
                    replace(item, generation=gen) if not item.legacy and item.generation == 0 else item
                    for item in items[-MAX_ENTRIES:]
                ]
                payload = {
                    "schema": SCHEMA_VERSION,
                    "scope": SCOPE,
                    "epoch": epoch,
                    "enabled": eff_enabled,
                    "generation": gen,
                    "entries": [item.to_dict() for item in written_entries],
                    "updated_at": _now(),
                }
                outcome = self._write_locked(view.parent_fd, view.name, payload, expected=snapshot)
                self.last_write_durability_unknown = outcome.durability_unknown
                return outcome
        except ApprovalStoreError:
            raise
        except OSError as exc:
            raise ApprovalStoreError("store подтверждений не записан", code="store_write_failed") from exc


class SavedApprovals:
    """Состояние и store подтверждений одной сессии (общее для корня и детей).

    Эпоха и generation наблюдения перепроверяются заново на каждом
    ``match``/``choose``/``state``/``restore``: старый кэш эпохи/поколения не
    продолжает разрешения. ``generation`` — локальный монотонный witness
    наблюдённых переходов policy/enabled/reset: локальный floor не позволяет
    уменьшать или повторно использовать поколение после наблюдённой пропажи,
    legacy или stale-заголовка. Это не криптографическая защита от перезаписи
    всего файла вне наблюдаемых переходов; непроверяемый откат файла не
    доказывается этим witness.
    """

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
        self._cfg: Any = None
        self._workspace_root: Path = store.workspace
        self._recompute_epoch = False
        self._fixed_epoch = epoch
        self._enabled_explicit = True
        self._effective_enabled = bool(enabled)
        self._policy_error: ApprovalStoreError | None = None
        self._store_error: ApprovalStoreError | None = None
        self._lineage_valid = False
        self._generation = 0
        self._generation_floor = 0
        self._has_ever_observed_existing = False
        self._observed_snapshot: StoreSnapshot | None = None
        self._last_observed_epoch: str | None = None
        self._last_observed_enabled: bool | None = None
        self._last_observed_exists = False
        self._last_observed_generation = 0
        self._last_reported_transition_signature: tuple[str, int, bool | None] | None = None
        self._last_error_code: str | None = None
        self._epoch_reported = False
        self.durability_unknown = False

    @classmethod
    def for_config(cls, cfg: Any, workspace: str | Path | None = None, *, epoch: str | None = None,
                   event_sink: EventSink | None = None, store_path: str | Path | None = None,
                   enabled: bool | None = None) -> SavedApprovals:
        """Собрать из конфига и сразу наблюдать lineage текущего store/policy.

        Наблюдение выполняется здесь, без изменения цикла/вызывающего кода:
        переход эпохи/enabled сохраняет revocation-only metadata даже при
        ``[approvals].saved = false``. Ошибки store остаются типизированными в
        ``store_error`` и закрывают выдачу разрешений (fail closed).
        """
        section = getattr(cfg, "approvals", None)
        root = Path(workspace if workspace is not None else getattr(getattr(cfg, "workspace", None), "root", "."))
        declared_store = store_path if store_path is not None else getattr(section, "store", None)
        eff_enabled = _effective_enabled(cfg, enabled)
        store = ProjectApprovalStore(root, declared_store)
        resolved_root = store.workspace
        policy_error: ApprovalStoreError | None = None
        if epoch is not None:
            computed = epoch
        else:
            try:
                computed = policy_epoch(cfg, resolved_root, enabled=eff_enabled)
            except ApprovalStoreError as exc:
                computed = ""
                policy_error = exc
        book = cls(store, computed, event_sink=event_sink, enabled=eff_enabled)
        book._cfg = cfg
        book._workspace_root = resolved_root
        book._recompute_epoch = epoch is None
        book._fixed_epoch = computed
        book._enabled_explicit = enabled is not None
        book._effective_enabled = eff_enabled
        book._policy_error = policy_error
        # Наблюдение store/policy выполняется через _refresh: при общей проблеме
        # .harness код ошибки остаётся одинаковым для for_config и последующих match/choose.
        book._observe_safe()
        return book

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def store_error(self) -> ApprovalStoreError | None:
        return self._store_error

    @property
    def legacy(self) -> bool:
        snap = self._observed_snapshot
        return bool(snap is not None and snap.legacy)

    # --- чтение ---
    @property
    def saved_entries(self) -> tuple[ApprovalEntry, ...]:
        self._ensure_loaded()
        return tuple(self._saved)

    @property
    def session_entries(self) -> tuple[ApprovalEntry, ...]:
        return tuple(self._session)

    def _current_enabled(self) -> bool:
        if self._cfg is not None and not self._enabled_explicit:
            return _effective_enabled(self._cfg, None)
        return self._effective_enabled

    def _current_epoch(self, enabled: bool) -> str:
        if self._recompute_epoch and self._cfg is not None:
            return policy_epoch(self._cfg, self._workspace_root, enabled=enabled)
        return self._fixed_epoch

    def _ensure_loaded(self) -> None:
        self._refresh()

    def _observe_safe(self) -> bool:
        return self._refresh()

    def _next_generation(self, *minimum: int) -> int:
        base = max(self._generation_floor, self._generation, *minimum)
        return base + 1

    def _fail(self, exc: ApprovalStoreError) -> None:
        code = getattr(exc, "code", "store_error")
        self._store_error = exc
        self._lineage_valid = False
        self._saved = []
        self._session = []
        self._generation = max(self._generation_floor, self._generation)
        self._observed_snapshot = None
        if self._last_error_code != code:
            self._last_error_code = code
            self._emit({
                "event": EVENT_STORE_ERROR,
                "scope": SCOPE,
                "error_code": code,
                "reason": redact(str(exc))[:300],
            })

    def _set_state(self, snapshot: StoreSnapshot, epoch: str, enabled: bool, generation: int) -> None:
        effective = max(generation, self._generation_floor, self._generation)
        previous_epoch = self._last_observed_epoch
        previous_enabled = self._last_observed_enabled
        previous_generation = self._last_observed_generation
        if previous_epoch is not None and (
            previous_epoch != epoch or previous_enabled is not enabled
            or previous_generation != effective
        ):
            # Сессионные разрешения связаны с наблюдённой эпохой/generation.
            self._session = [
                entry for entry in self._session
                if not entry.legacy and entry.epoch == epoch and entry.generation == effective
            ]
        self.epoch = epoch
        self.enabled = enabled
        self._effective_enabled = enabled
        self._generation = effective
        self._generation_floor = max(self._generation_floor, effective)
        self._observed_snapshot = snapshot
        self._saved = list(snapshot.entries) if snapshot.exists else []
        self._lineage_valid = True
        self._store_error = None
        self._last_error_code = None
        self._last_observed_epoch = epoch
        self._last_observed_enabled = enabled
        self._last_observed_exists = snapshot.exists
        self._last_observed_generation = effective
        if snapshot.exists:
            self._has_ever_observed_existing = True

    def _observe_missing(self, epoch: str, enabled: bool) -> None:
        previous_epoch = self._last_observed_epoch
        previous_enabled = self._last_observed_enabled
        previous_exists = self._last_observed_exists
        previous_generation = self._last_observed_generation
        if previous_epoch is None:
            new_gen = max(self._generation, self._generation_floor, 1)
        elif previous_exists or previous_epoch != epoch or previous_enabled is not enabled:
            new_gen = self._next_generation(previous_generation)
        else:
            new_gen = self._generation if self._generation > 0 else max(1, self._generation_floor)
        self._set_state(StoreSnapshot(), epoch, enabled, new_gen)

    def _emit_durability_warning(self, outcome: StoreWriteResult, *, epoch: str, generation: int) -> None:
        if not outcome.durability_unknown:
            return
        self.durability_unknown = True
        self._emit({
            "event": EVENT_DURABILITY_UNKNOWN,
            "scope": SCOPE,
            "epoch": epoch,
            "generation": generation,
            "durability_unknown": True,
            "reason": "fsync каталога не подтверждён: store установлен и проверен, durability неизвестна",
        })

    def _report_transition(self, old: StoreSnapshot, new: StoreSnapshot) -> None:
        if (old.epoch, old.generation, old.enabled) == (new.epoch, new.generation, new.enabled) \
                and old.exists == new.exists:
            return
        signature = (new.epoch, new.generation, new.enabled)
        if signature == self._last_reported_transition_signature:
            return
        self._last_reported_transition_signature = signature
        self._epoch_reported = True
        if old.enabled is not new.enabled:
            reason = "эффективное [approvals].saved изменилось: старые always не применяются до нового жеста"
        else:
            reason = "политика изменилась: сохранённые always не применяются до новой записи"
        self._emit({
            "event": EVENT_EPOCH_CHANGED,
            "scope": SCOPE,
            "stored_epoch": old.epoch,
            "epoch": new.epoch,
            "stored_enabled": old.enabled,
            "enabled": new.enabled,
            "stored_generation": old.generation,
            "generation": new.generation,
            "entries": len(new.entries),
            "reason": reason,
        })

    def _transition_old(self, snapshot: StoreSnapshot) -> StoreSnapshot:
        if self._last_observed_exists and self._last_observed_epoch is not None:
            if (self._last_observed_epoch, self._last_observed_enabled, self._last_observed_generation) != (
                snapshot.epoch, snapshot.enabled, snapshot.generation
            ):
                return StoreSnapshot(
                    epoch=self._last_observed_epoch,
                    enabled=self._last_observed_enabled,
                    generation=self._last_observed_generation,
                    entries=snapshot.entries,
                    exists=True,
                )
        return snapshot

    def _maybe_report_observed_move(self, previous_exists: bool, previous_epoch: str | None,
                                    previous_enabled: bool | None, previous_generation: int,
                                    snapshot: StoreSnapshot) -> None:
        if previous_epoch is None:
            return
        if previous_exists:
            if (previous_epoch, previous_generation, previous_enabled) == (
                snapshot.epoch, snapshot.generation, snapshot.enabled
            ):
                return
            old = StoreSnapshot(
                epoch=previous_epoch,
                enabled=previous_enabled,
                generation=previous_generation,
                entries=snapshot.entries,
                exists=True,
            )
        else:
            policy_moved = previous_epoch != snapshot.epoch or previous_enabled is not snapshot.enabled
            generation_moved = previous_generation > 0 and previous_generation != snapshot.generation
            if not (policy_moved or generation_moved):
                return
            old = StoreSnapshot(
                epoch=previous_epoch,
                enabled=previous_enabled,
                generation=previous_generation,
                entries=(),
                exists=False,
            )
        self._report_transition(old, snapshot)

    def _observe_legacy(self, view: _LockedView, snapshot: StoreSnapshot, epoch: str,
                        enabled: bool) -> bool:
        previous_exists = self._last_observed_exists
        previous_epoch = self._last_observed_epoch
        previous_generation = self._last_observed_generation
        new_gen = self._next_generation()
        new_snapshot = replace(
            snapshot, schema=SCHEMA_VERSION, epoch=epoch, enabled=enabled,
            generation=new_gen, legacy=False, updated_at=_now(), identity=None,
        )
        outcome = self.store._write_locked(
            view.parent_fd, view.name, _store_payload(new_snapshot), expected=snapshot,
        )
        old_for_report = self._transition_old(snapshot)
        self._set_state(new_snapshot, epoch, enabled, new_gen)
        should_report = bool(snapshot.epoch and snapshot.epoch != epoch)
        if previous_exists and previous_epoch is not None and (
            previous_epoch != epoch or previous_generation != new_gen
        ):
            should_report = True
        if should_report:
            self._report_transition(old_for_report, new_snapshot)
        self._emit_durability_warning(outcome, epoch=epoch, generation=new_gen)
        return True

    def _refresh(self) -> bool:
        try:
            with self.store._locked_store(create=False) as view:
                enabled = self._current_enabled()
                current_epoch = self._current_epoch(enabled)
                previous_exists = self._last_observed_exists
                previous_epoch = self._last_observed_epoch
                previous_enabled = self._last_observed_enabled
                previous_generation = self._last_observed_generation
                if view is None:
                    self._observe_missing(current_epoch, enabled)
                    return True
                snapshot = self.store._load_locked(view.parent_fd, view.name)
                if not snapshot.exists:
                    self._observe_missing(current_epoch, enabled)
                    return True
                if snapshot.schema == LEGACY_SCHEMA_VERSION:
                    return self._observe_legacy(view, snapshot, current_epoch, enabled)
                policy_current = snapshot.epoch == current_epoch and snapshot.enabled is enabled
                stale_floor = snapshot.generation < self._generation_floor \
                    or snapshot.generation < self._generation
                if policy_current and not stale_floor:
                    self._set_state(snapshot, current_epoch, enabled, snapshot.generation)
                    self._maybe_report_observed_move(
                        previous_exists, previous_epoch, previous_enabled, previous_generation, snapshot,
                    )
                    return True
                new_gen = self._next_generation(snapshot.generation)
                new_snapshot = replace(
                    snapshot, epoch=current_epoch, enabled=enabled, generation=new_gen,
                    updated_at=_now(), identity=None,
                )
                outcome = self.store._write_locked(
                    view.parent_fd, view.name, _store_payload(new_snapshot), expected=snapshot,
                )
                old_for_report = self._transition_old(snapshot)
                self._set_state(new_snapshot, current_epoch, enabled, new_gen)
                self._report_transition(old_for_report, new_snapshot)
                self._emit_durability_warning(outcome, epoch=current_epoch, generation=new_gen)
                return True
        except ApprovalStoreError as exc:
            self._fail(exc)
            return False
        except OSError:
            self._fail(ApprovalStoreError("store подтверждений недоступен", code="store_unreadable"))
            return False

    def match(self, action: Any, *, reason: object = None) -> str | None:
        """Действующее сохранённое разрешение: ``always`` / ``allow_session`` / ``None``.

        Всегда перепроверяет текущие policy/store (включая disabled), чтобы не
        продолжать старый кэш и наблюдать переходы. Ошибка store — fail closed.
        """
        self._refresh()
        if (not self._lineage_valid or self._store_error is not None
                or not self.enabled or self.rejected):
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
        for entry in self._session:
            if (not entry.legacy and entry.epoch == self.epoch
                    and entry.generation == self._generation and entry.matches(action)):
                return CHOICE_SESSION
        snap = self._observed_snapshot
        if (snap is not None and snap.exists and snap.schema == SCHEMA_VERSION
                and not snap.legacy and snap.enabled is True and snap.epoch == self.epoch
                and snap.generation == self._generation and self._generation >= 1):
            for entry in self._saved:
                if (entry.legacy or entry.epoch != self.epoch
                        or entry.generation != self._generation):
                    continue
                if entry.matches(action):
                    return CHOICE_ALWAYS
        return None

    # --- запись решения ---
    def _emit_save_refused(self, action: Any, effective: str, reason: str,
                           *, error_code: str | None = None) -> None:
        record: dict[str, Any] = {
            "event": EVENT_SAVE_REFUSED,
            "scope": "session" if effective == CHOICE_SESSION else SCOPE,
            "action_type": getattr(action, "type", "?"),
            "choice": effective,
            "reason": redact(reason)[:300],
        }
        if error_code is not None:
            record["error_code"] = error_code
        self._emit(record)

    def choose(self, choice: object, action: Any, reason: object = None) -> str | None:
        """Применить ответ владельца; возвращает фактическое решение.

        ``once``/``None`` ничего не пишут. ``always`` при запрете (deny,
        human_only, явный ask политики, SAFETY-пол, нет ресурса) даёт
        ``approval_save_refused`` и действует один раз. ``always``/``session``
        перепроверяют lineage; ошибка store — типизированный отказ без записи.
        """
        effective = normalize_choice(choice)
        if effective is None:
            return None
        if effective == CHOICE_REJECT:
            self.reject()
            return CHOICE_REJECT
        if effective == CHOICE_ONCE:
            return CHOICE_ONCE
        if not self._refresh():
            code = self._store_error.code if self._store_error is not None else "store_error"
            self._emit_save_refused(action, effective, f"store не прочитан: {code}", error_code=code)
            return CHOICE_ONCE
        refusal = self._save_refusal(action, reason)
        if refusal is not None:
            self._emit_save_refused(action, effective, refusal)
            return CHOICE_ONCE
        kind, pattern = approval_pattern(action)  # проверено в _save_refusal
        if kind is None or pattern is None:
            self._emit_save_refused(action, effective, "у действия нет конкретного ресурса")
            return CHOICE_ONCE
        if effective == CHOICE_SESSION:
            entry = ApprovalEntry(
                action=str(getattr(action, "type", "")), kind=kind, pattern=pattern,
                epoch=self.epoch, saved_at=_now(), generation=self._generation, legacy=False,
            )
            self._session.append(entry)
            return CHOICE_SESSION
        return self._choose_always(action, kind, pattern)

    def _choose_always(self, action: Any, kind: str, pattern: str) -> str:
        action_type = str(getattr(action, "type", ""))
        try:
            with self.store._locked_store(create=True) as view:
                if view is None:
                    raise ApprovalStoreError("store: каталог недоступен", code="store_unwritable")
                enabled = self._current_enabled()
                if not enabled:
                    self._emit_save_refused(
                        action, CHOICE_ALWAYS,
                        "сохранённые разрешения отключены ([approvals].saved = false)",
                    )
                    return CHOICE_ONCE
                current_epoch = self._current_epoch(enabled)
                snapshot = self.store._load_locked(view.parent_fd, view.name)
                expected = snapshot
                transition_old: StoreSnapshot | None = None
                base_entries: tuple[ApprovalEntry, ...] = ()
                if not snapshot.exists:
                    if (not self._has_ever_observed_existing and self._generation <= 1
                            and self._generation_floor <= 1):
                        gen = 1
                    else:
                        gen = self._next_generation()
                elif snapshot.schema == LEGACY_SCHEMA_VERSION:
                    gen = self._next_generation()
                    base_entries = snapshot.entries
                    if snapshot.epoch and snapshot.epoch != current_epoch:
                        transition_old = snapshot
                elif snapshot.schema == SCHEMA_VERSION:
                    stale_floor = snapshot.generation < self._generation_floor \
                        or snapshot.generation < self._generation
                    if (snapshot.epoch == current_epoch and snapshot.enabled is enabled
                            and not stale_floor):
                        gen = snapshot.generation
                        base_entries = snapshot.entries
                    else:
                        gen = self._next_generation(snapshot.generation)
                        base_entries = snapshot.entries
                        transition_old = snapshot
                else:
                    raise ApprovalStoreError("store подтверждений: неизвестная schema",
                                             code="store_schema_unsupported")
                entry = ApprovalEntry(
                    action=action_type, kind=kind, pattern=pattern,
                    epoch=current_epoch, saved_at=_now(), generation=gen, legacy=False,
                )
                merged: list[ApprovalEntry] = []
                for item in base_entries:
                    if (not item.legacy and item.action == entry.action and item.kind == entry.kind
                            and item.pattern == entry.pattern and item.epoch == entry.epoch
                            and item.generation == entry.generation):
                        continue
                    merged.append(item)
                merged.append(entry)
                entries = tuple(merged[-MAX_ENTRIES:])
                new_snapshot = StoreSnapshot(
                    epoch=current_epoch, entries=entries, updated_at=_now(), schema=SCHEMA_VERSION,
                    generation=gen, enabled=enabled, exists=True, legacy=False, identity=None,
                )
                old_for_report = self._transition_old(snapshot) if transition_old is not None else None
                outcome = self.store._write_locked(
                    view.parent_fd, view.name, _store_payload(new_snapshot), expected=expected,
                )
                self._set_state(new_snapshot, current_epoch, enabled, gen)
                if old_for_report is not None:
                    self._report_transition(old_for_report, new_snapshot)
                self._emit_durability_warning(outcome, epoch=current_epoch, generation=gen)
                self._emit({
                    "event": EVENT_SAVED,
                    "scope": SCOPE,
                    "action_type": entry.action,
                    "resource": entry.kind,
                    "pattern": redact(entry.pattern)[:MAX_PATTERN_CHARS],
                    "epoch": entry.epoch,
                    "generation": entry.generation,
                    "durability_unknown": bool(outcome.durability_unknown),
                })
                return CHOICE_ALWAYS
        except ApprovalStoreError as exc:
            self._fail(exc)
            self._emit_save_refused(
                action, CHOICE_ALWAYS, f"store не записан: {exc.code}", error_code=exc.code,
            )
            return CHOICE_ONCE
        except OSError:
            wrapped = ApprovalStoreError("store не записан", code="store_write_failed")
            self._fail(wrapped)
            self._emit_save_refused(
                action, CHOICE_ALWAYS, "store не записан: store_write_failed",
                error_code=wrapped.code,
            )
            return CHOICE_ONCE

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
        self._refresh()
        return {
            "epoch": self.epoch,
            "generation": self._generation,
            "enabled": bool(self.enabled),
            "rejected": self.rejected,
            "session": [entry.to_dict() for entry in self._session],
        }

    def restore(self, raw: object) -> None:
        if not isinstance(raw, Mapping):
            self._session = []
            return
        # Отказ и разрешения сессии живут только в своей эпохе/generation.
        self.rejected = bool(raw.get("rejected", False))
        self._refresh()
        if not self._lineage_valid or self._store_error is not None:
            self._session = []
            return
        raw_epoch = raw.get("epoch")
        raw_generation = raw.get("generation")
        raw_enabled = raw.get("enabled", self.enabled)
        if (raw_epoch != self.epoch or type(raw_generation) is not int
                or raw_generation != self._generation or type(raw_enabled) is not bool
                or raw_enabled != self.enabled):
            self._session = []
            return
        entries: list[ApprovalEntry] = []
        saved = raw.get("session")
        if isinstance(saved, list):
            for item in saved[-MAX_ENTRIES:]:
                entry = ApprovalEntry.from_dict(item)
                if (entry is not None and not entry.legacy and entry.epoch == self.epoch
                        and entry.generation == self._generation):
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
