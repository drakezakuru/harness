"""Волна 4 МАСТЕР-РОЯ: политика подтверждения, JEV-классификатор вопросов, экспорт чата.

План и история живут в `conductor` (та же таблица `chat_messages`/`swarm_plans`), а этот модуль
добавляет то, что нужно именно чату роя:

- режим подтверждения (по умолчанию «всегда» — решение владельца 29/14);
- классификация уточняющих вопросов Главного: критичное уходит владельцу в Telegram (`swarm_alerts`);
- экспорт сессии в JSON и Markdown (решение 63: оба формата);
- общий текст плана для экспорта (старая схема `agents` и новая `steps`).

Сеть не обязательна: без JEV работают правила, классификатор не блокирует чат.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.royal import SwarmAlert
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

CONFIRM_MODES = ("always", "never", "smart")
DEFAULT_CONFIRM_MODE = "always"  # решение владельца 29: подтверждение по умолчанию «всегда»
SMART_BUDGET_USD = 5.0  # «умный» режим спрашивает, если план дороже этого порога
POLICY_ENV = "SWARMDECK_ROY_CHAT_CONFIRM"
POLICY_FILE_ENV = "SWARMDECK_ROY_CHAT_POLICY_FILE"
DEFAULT_POLICY_FILE = "/srv/swarmdeck/state/roy_chat_policy.json"
MAX_QUESTION_CHARS = 1000

CLASSIFY_CRITERIA = {
    "critical": (
        "Вопрос требует решения владельца: секреты или ключи, деньги и оплата, прод или AWS, "
        "удаление данных, доступы и SSH, публикация наружу, границы dontdo."
    ),
    "routine": (
        "Вопрос можно решить внутри роя: выбор источника, порядок шагов, формат отчёта, "
        "уточнение деталей задачи без денег, секретов и необратимых действий."
    ),
}
CLASSIFY_QUESTION = "Этот уточняющий вопрос Главного критичный для владельца?"
CRITICAL_WORDS = (
    "ключ", "токен", "пароль", "секрет", "ssh", "доступ", "оплат", "деньг", "карт", "бюджет",
    "прод", "production", "aws", "удал", "снест", "необратим", "публик", "опенсорс", "agpl",
    "dontdo", "запрет", "юрид", "согласи", "домен", "deploy", "деплой",
)


def normalize_mode(mode: Any) -> str:
    """Неизвестный/пустой режим — безопасный default «всегда», а не «никогда»."""
    return mode if mode in CONFIRM_MODES else DEFAULT_CONFIRM_MODE


def needs_confirmation(mode: str, plan: dict[str, Any] | None) -> bool:
    """always — всегда; never — никогда; smart — критичное или дорогое (или шаг с правкой сайта)."""
    mode = normalize_mode(mode)
    if mode == "always":
        return True
    if mode == "never":
        return False
    if not plan:
        return False
    steps = plan.get("steps")
    if isinstance(steps, list):
        budget = sum(float(s.get("budget") or 0.0) for s in steps if isinstance(s, dict))
        zones = {s.get("zone") for s in steps if isinstance(s, dict)}
        prompts = " ".join(str(s.get("prompt") or "") for s in steps if isinstance(s, dict))
        return (
            budget > SMART_BUDGET_USD
            or "site" in zones
            or "game" in zones
            or rule_classify(prompts)["critical"]
        )
    return False


def is_question(text: str) -> bool:
    text = (text or "").strip()
    return bool(text) and text.endswith("?")


def rule_classify(text: str) -> dict[str, Any]:
    """Быстрое правило без сети: критичность по словам-маркерам, с явной причиной."""
    low = (text or "").lower()
    hits = sorted({word for word in CRITICAL_WORDS if word in low})
    return {
        "critical": bool(hits),
        "source": "rules",
        "confidence": 0.9 if hits else 0.5,
        "reasons": hits,
    }


async def classify_question(
    text: str,
    *,
    classify: Callable[[str], Awaitable[str | None]] | None = None,
) -> dict[str, Any]:
    """JEV + правила. Совет JEV усиливает решение, но не может сделать критичное не-критичным.

    `classify` возвращает `critical`/`routine`/None. Сбой классификатора не мешает чату.
    """
    base = rule_classify(text)
    if classify is None or not (text or "").strip():
        return base
    try:
        choice = await classify((text or "")[:MAX_QUESTION_CHARS])
    except Exception:  # noqa: BLE001 — JEV не должен ломать планирование
        return base
    if choice not in CLASSIFY_CRITERIA:
        return base
    critical = bool(base["critical"]) or choice == "critical"
    return {
        "critical": critical,
        "source": "jev+rules" if base["reasons"] else "jev",
        "confidence": 0.8,
        "reasons": base["reasons"],
    }


def policy_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    return Path(os.environ.get(POLICY_FILE_ENV, DEFAULT_POLICY_FILE))


def read_mode(path: str | Path | None = None) -> str:
    """Режим: env → файл 600 → default «always». Битый файл/значение не ломают чат."""
    env_mode = normalize_mode(os.environ.get(POLICY_ENV))
    if os.environ.get(POLICY_ENV):
        return env_mode
    try:
        return read_policy(path)["mode"]
    except SwarmError:
        return DEFAULT_CONFIRM_MODE


# File authority follows desktop_resource_profile: flock + CAS + fsync/replace.
# A DB command receipt cannot roll back a file replace. Keep receipts and state in
# ONE document instead. Never evict receipts silently: full authority rejects writes.
POLICY_MAX_BYTES = 1024 * 1024
POLICY_MAX_REVISION = 9_223_372_036_854_775_807


def _policy_revision(value: Any) -> str:
    if (type(value) is not str or not value.isascii() or not value.isdecimal()
            or value.startswith("0") or len(value) > 19 or int(value) > POLICY_MAX_REVISION):
        raise ValueError("invalid revision")
    return value


def _policy_uuid(value: Any) -> str:
    if type(value) is not str or str(uuid.UUID(value)) != value:
        raise ValueError("invalid identifier")
    return value


def _policy_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


@contextmanager
def _policy_directory(target: Path):
    """Require a provisioned private directory; pin every ancestry component.

    Provisioning (including durability of parent entries) belongs to the installer,
    not GET/PUT. Never create missing parents or follow a symlink in the ancestry.
    All authority operations use the returned fd, never reopen an absolute path.
    """
    if not target.is_absolute() or ".." in target.parts:
        raise SwarmError(ErrorCode.dependency_unavailable, retryable=False)
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for component in target.parent.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=directory)
            os.close(directory)
            directory = child
            info = os.fstat(directory)
            if info.st_uid not in (0, os.geteuid()) or stat.S_IMODE(info.st_mode) & 0o022:
                raise OSError("unsafe policy ancestry")
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError("unsafe policy directory")
        yield directory
    except OSError:
        raise SwarmError(ErrorCode.dependency_unavailable, retryable=False) from None
    finally:
        os.close(directory)


@contextmanager
def _policy_lock(directory: int, name: str):
    """Stable sibling lock in the pinned authority directory."""
    try:
        fd = os.open(name + ".lock",
                     os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise OSError("unsafe lock")
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise OSError("policy busy") from None
                    time.sleep(0.01)
            current = os.stat(name + ".lock", dir_fd=directory, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise OSError("lock replaced")
            yield
        finally:
            os.close(fd)
    except OSError:
        raise SwarmError(ErrorCode.dependency_unavailable, retryable=False) from None


def _policy_document(directory: int, name: str) -> dict[str, Any]:
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                         dir_fd=directory)
        except FileNotFoundError:
            return {"mode": None, "revision": "1", "receipts": {}}
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError("unsafe authority")
            raw = stream.read(POLICY_MAX_BYTES + 1)
        if len(raw) > POLICY_MAX_BYTES:
            raise ValueError("authority too large")
        data = json.loads(raw, object_pairs_hook=_policy_pairs)
        if not isinstance(data, dict) or data.get("mode") not in CONFIRM_MODES:
            raise ValueError("invalid mode")
        # Existing {mode, updated_at} files are revision 1, without invented receipts.
        if "revision" not in data and "receipts" not in data:
            return {**data, "revision": "1", "receipts": {}}
        _policy_revision(data["revision"])
        if type(data["receipts"]) is not dict:
            raise ValueError("invalid receipts")
        for command_id, receipt in data["receipts"].items():
            _policy_uuid(command_id)
            if type(receipt) is not dict or set(receipt) != {
                "command_id", "actor", "expected_revision", "revision", "configured_mode", "status",
            }:
                raise ValueError("invalid receipt")
            _policy_uuid(receipt["actor"])
            previous = _policy_revision(receipt["expected_revision"])
            revision = _policy_revision(receipt["revision"])
            if (receipt["command_id"] != command_id or receipt["status"] != "completed"
                    or receipt["configured_mode"] not in CONFIRM_MODES
                    or int(previous) + 1 != int(revision) or int(revision) > int(data["revision"])):
                raise ValueError("inconsistent receipt")
        return data
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise SwarmError(ErrorCode.dependency_unavailable, retryable=False) from None


def _policy_sync(directory: int, command_id: str | None = None) -> None:
    try:
        os.fsync(directory)
    except OSError:
        raise SwarmError(ErrorCode.operation_unknown, retryable=False, operation_id=command_id) from None


def _policy_view(document: dict[str, Any]) -> dict[str, Any]:
    overridden = bool(os.environ.get(POLICY_ENV))
    configured = document["mode"]
    effective = normalize_mode(os.environ.get(POLICY_ENV) if overridden else configured)
    return {
        "mode": effective, "effective_mode": effective, "configured_mode": configured,
        "source": "env" if overridden else "file" if configured is not None else "default",
        "editable": not overridden, "revision": document["revision"],
        "modes": list(CONFIRM_MODES), "default": DEFAULT_CONFIRM_MODE,
    }


def _policy_receipt(document: dict[str, Any], command_id: str, actor: str) -> dict[str, Any] | None:
    receipt = document["receipts"].get(command_id)
    if receipt is None or receipt["actor"] != actor:
        return None  # Unknown and other owners' commands are indistinguishable.
    return {key: value for key, value in receipt.items() if key != "actor"}


def read_policy(path: str | Path | None = None, *, command_id: str | None = None,
                actor: str | None = None) -> dict[str, Any]:
    """Current effective snapshot plus ONLY the explicitly requested owner's receipt.

    A null receipt is not proof of rejection: a delayed request may still commit.
    Receipt completion means file configuration committed, not that it is effective now.
    """
    target = policy_path(path)
    with _policy_directory(target) as directory, _policy_lock(directory, target.name):
        document = _policy_document(directory, target.name)
        _policy_sync(directory, command_id)
        return {**_policy_view(document), "receipt": _policy_receipt(document, command_id, actor)
                if command_id is not None else None}


def _write_policy_document(directory: int, name: str, document: dict[str, Any], command_id: str | None) -> None:
    raw = (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(raw) > POLICY_MAX_BYTES:
        raise SwarmError(ErrorCode.dependency_unavailable, retryable=False)
    tmp = None
    replacing = False
    try:
        space = os.fstatvfs(directory)
        if space.f_bavail * space.f_frsize < len(raw) + 1024 * 1024 or space.f_favail < 8:
            raise OSError("insufficient storage")
        candidate = ".roy-chat-" + uuid.uuid4().hex + ".tmp"
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        tmp = candidate
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        replacing = True
        os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
        _policy_sync(directory, command_id)
    except OSError:
        raise SwarmError(ErrorCode.operation_unknown if replacing else ErrorCode.dependency_unavailable,
                         retryable=False, operation_id=command_id) from None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp, dir_fd=directory)
            except OSError:
                pass


def write_policy(mode: str, path: str | Path | None = None, *, actor: str,
                 command_id: str | None = None, expected_revision: str | None = None) -> dict[str, Any]:
    """Optional paired CAS/command identity extends the legacy {mode} API.

    Retry the exact command after an unknown response, never a new command ID.
    Legacy writes are serialized and advance revision but cannot be reconciled by ID.
    """
    mode = validate_mode(mode)
    try:
        _policy_uuid(actor)
        if (command_id is None) != (expected_revision is None):
            raise ValueError("paired command fields required")
        if command_id is not None:
            _policy_uuid(command_id)
            _policy_revision(expected_revision)
    except (ValueError, TypeError, AttributeError):
        raise SwarmError(ErrorCode.validation_error) from None
    target = policy_path(path)
    with _policy_directory(target) as directory, _policy_lock(directory, target.name):
        document = _policy_document(directory, target.name)
        if command_id is not None and command_id in document["receipts"]:
            receipt = _policy_receipt(document, command_id, actor)
            if (receipt is None or receipt["configured_mode"] != mode
                    or receipt["expected_revision"] != expected_revision):
                raise SwarmError(ErrorCode.idempotency_conflict)
            _policy_sync(directory, command_id)
            return {**_policy_view(document), "receipt": receipt, "replayed": True}
        if os.environ.get(POLICY_ENV):
            raise SwarmError(ErrorCode.state_conflict, current_revision=document["revision"])
        if expected_revision is not None and expected_revision != document["revision"]:
            raise SwarmError(ErrorCode.stale_revision, current_revision=document["revision"])
        if int(document["revision"]) >= POLICY_MAX_REVISION:
            raise SwarmError(ErrorCode.dependency_unavailable, retryable=False)
        previous = document["revision"]
        document.update(mode=mode, revision=str(int(previous) + 1), updated_at=datetime.now(UTC).isoformat())
        if command_id is not None:
            document["receipts"][command_id] = {
                "command_id": command_id, "actor": actor, "expected_revision": previous,
                "revision": document["revision"], "configured_mode": mode, "status": "completed",
            }
        _write_policy_document(directory, target.name, document, command_id)
        return {**_policy_view(document), "receipt": _policy_receipt(document, command_id, actor)
                if command_id is not None else None, "replayed": False}


def write_mode(mode: str, path: str | Path | None = None) -> str:
    """Legacy local helper shares the same serialization as API commands."""
    return write_policy(normalize_mode(mode), path, actor=str(uuid.UUID(int=0)))["mode"]


async def notify_critical_question(session: AsyncSession, session_id: uuid.UUID, question: str) -> bool:
    """Критичный вопрос — тревога `swarm_alerts` (её рассылает существующий бот @Swarmdrakebot).

    Один вопрос — одна тревога: ключ стабилен по (сессия, текст). Возвращает True, если запись новая.
    """
    text = (question or "").strip()[:MAX_QUESTION_CHARS]
    if not text:
        return False
    digest = hashlib.sha256(f"{session_id}:{text}".encode()).hexdigest()[:24]
    key = f"roy-chat:{digest}"
    body = f"Критичный вопрос чата роя: {text}\n\nОтветьте в панели → Главный."
    result = await session.execute(
        insert(SwarmAlert)
        .values(id=uuid.uuid4(), kind="roy_chat_question", key=key, text=body)
        .on_conflict_do_nothing(index_elements=["kind", "key"])
    )
    return bool(result.rowcount)


def plan_markdown(plan_view: dict[str, Any]) -> list[str]:
    """Строки Markdown для плана в экспорте: понимает и `steps`, и старые `agents`."""
    plan = plan_view.get("plan") if isinstance(plan_view, dict) else None
    if not isinstance(plan, dict):
        return []
    title = plan.get("title", "")
    status = plan_view.get("status", "")
    agents = plan_view.get("agents", 0)
    cost = float(plan_view.get("cost_usd") or 0)
    lines = [f"> План «{title}» — статус {status}, агентов {agents}, ≈ ${cost:.2f}"]
    steps = plan.get("steps")
    if isinstance(steps, list):
        for step in steps:
            model = step.get("model") or "по умолчанию"
            depends_on = step.get("depends_on") or []
            after = f", после шагов {', '.join(map(str, depends_on))}" if depends_on else ""
            lines.append(
                f"> - [{step.get('zone')}] {step.get('role')} (модель {model}, "
                f"лимит ${float(step.get('budget') or 0):.2f}{after}): {step.get('prompt')}"
            )
    else:
        for agent in plan.get("agents", []):
            lines.append(f"> - {agent['role']} ×{agent['count']}: {agent['goal']}")
    lines.append("")
    return lines


async def export_session_json(session: AsyncSession, session_id: uuid.UUID) -> dict[str, Any]:
    """Экспорт истории чата в JSON: сообщения, планы и их шаги — без секретов и служебных полей."""
    from swarmdeck.services import conductor

    messages = await conductor.list_messages(session, session_id)
    return {
        "schema_version": "0.1",
        "session_id": str(session_id),
        "exported_at": datetime.now(UTC).isoformat(),
        "messages": messages,
    }


def validate_mode(mode: Any) -> str:
    if mode not in CONFIRM_MODES:
        raise SwarmError(
            ErrorCode.validation_error,
            field_errors=[FieldError(field="mode", code="invalid")],
        )
    return mode
