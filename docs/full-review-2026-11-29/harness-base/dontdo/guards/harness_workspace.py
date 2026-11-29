"""B1/B2/B10/B22/B28/B38: границы регистрации рабочего снимка harness на сервере.

Guard получает обычные данные (dict/str/int), не импортирует ни swarmdeck, ни harness, и
ничего не пишет. Он отвечает на вопрос «можно ли принять этот manifest и выдать этот
descriptor», но не доказывает наличие байтов на сервере.

Список имён, которые нельзя заносить в снимок, живёт только здесь; клиентский фильтр
(`harness.sync_preview.EXCLUDES`) обязан быть не шире — это проверяет тест паритета.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import re
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import safe_relative_name

MAX_FILES = 20_000
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
MODE_MASK = 0o777

# Совпадение проверяется по каждому компоненту пути, в нижнем регистре.
DENIED_COMPONENT_PATTERNS = (
    ".*", "*secret*", "*credential*", "*cookie*", "*token*", "*password*",
    "*key*", "id_*", "*.pem", "*.p12", "*.pfx", "*.session*", "*.env", "*.env.*",
    "sessions", "artifacts", "runtime", "node_modules", "venv", "__pycache__",
    "reference", "postman", "logs", "*.log", "checkpoint*", "transcript*", "session.jsonl",
)

_SHA256 = re.compile(r"[0-9a-f]{64}")
_STAGING_ID = re.compile(r"stg-[0-9a-f]{32}")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_HOSTNAME = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*")
_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")


def _fail(rule: str, message: str, *, code: str = "validation_error") -> GuardViolation:
    return GuardViolation(rule, message, code=code)


def denied_component(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in DENIED_COMPONENT_PATTERNS)


def check_manifest_entries(entries: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    """Политика над уже структурно проверенным manifest. Возвращает (files, bytes).

    Усечения нет: превышение лимита отклоняет manifest целиком (B22).
    """
    if len(entries) > MAX_FILES:
        raise _fail("B28", "в снимке слишком много файлов")
    total = 0
    for entry in entries:
        path = entry.get("path")
        size = entry.get("size")
        mode = entry.get("mode")
        try:
            safe_relative_name(path)
        except GuardViolation as exc:
            raise _fail("B10", "путь файла небезопасен") from exc
        if any(denied_component(part) for part in path.split("/")):
            raise _fail("B2", "имя файла похоже на секрет или служебные данные")
        if type(size) is not int or size < 0 or size > MAX_FILE_BYTES:
            raise _fail("B28", "размер файла вне лимита")
        if type(mode) is not int or mode < 0 or mode > MODE_MASK:
            raise _fail("B10", "режим файла вне допустимой маски")
        if mode & 0o6000:
            raise _fail("B10", "setuid/setgid запрещены")
        total += size
    if total > MAX_TOTAL_BYTES:
        raise _fail("B28", "суммарный размер снимка вне лимита")
    return len(entries), total


def check_manifest_totals(
    entries: Sequence[Mapping[str, Any]], *, files_count: int, total_bytes: int, manifest_sha256: str,
    computed_sha256: str,
) -> None:
    """Заявленные клиентом счётчики и digest обязаны совпасть с вычисленными сервером."""
    if not isinstance(manifest_sha256, str) or _SHA256.fullmatch(manifest_sha256) is None:
        raise _fail("B40", "digest manifest некорректен")
    if manifest_sha256 != computed_sha256:
        raise _fail("B40", "заявленный digest не совпадает с содержимым manifest")
    count, total = check_manifest_entries(entries)
    if files_count != count or total_bytes != total:
        raise _fail("B40", "заявленные счётчики не совпадают с manifest")


def check_staging_id(staging_id: str) -> str:
    if not isinstance(staging_id, str) or _STAGING_ID.fullmatch(staging_id) is None:
        raise _fail("B10", "идентификатор staging некорректен")
    return staging_id


def check_staging_locator(locator: str, *, staging_id: str) -> str:
    """Локатор — относительный путь `<owner>/<node>/<staging_id>` без выхода из выданного корня."""
    check_staging_id(staging_id)
    try:
        safe_relative_name(locator)
    except GuardViolation as exc:
        raise _fail("B10", "локатор staging небезопасен") from exc
    parts = locator.split("/")
    if len(parts) != 3 or parts[2] != staging_id:
        raise _fail("B10", "локатор staging не соответствует идентификатору")
    for part in parts[:2]:
        try:
            uuid.UUID(part)
        except ValueError as exc:
            raise _fail("B10", "локатор staging не соответствует владельцу и узлу") from exc
    return locator


def check_transport_descriptor(descriptor: Mapping[str, Any]) -> None:
    """Descriptor v1 не содержит секретов и ссылается на ключ только непрозрачным именем resolver."""
    allowed = {"version", "node_id", "host", "user", "port", "fingerprint", "staging_locator", "staging_id",
               "credential_resolver"}
    if set(descriptor) - allowed:
        raise _fail("B1", "в descriptor есть неизвестные поля")
    if descriptor.get("version") != 1:
        raise _fail("B17", "версия descriptor не поддерживается")
    try:
        uuid.UUID(str(descriptor.get("node_id")))
    except ValueError as exc:
        raise _fail("B10", "node_id descriptor некорректен") from exc
    host = descriptor.get("host")
    if not isinstance(host, str) or not host:
        raise _fail("B38", "host descriptor пуст")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if _HOSTNAME.fullmatch(host.lower()) is None:
            raise _fail("B38", "host descriptor некорректен") from None
    user = descriptor.get("user")
    if not isinstance(user, str) or _USER.fullmatch(user) is None:
        raise _fail("B10", "user descriptor некорректен")
    port = descriptor.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise _fail("B10", "port descriptor некорректен")
    fingerprint = descriptor.get("fingerprint")
    if not isinstance(fingerprint, str) or _FINGERPRINT.fullmatch(fingerprint) is None:
        raise _fail("B11", "fingerprint descriptor не закреплён", code="state_conflict")
    check_staging_locator(str(descriptor.get("staging_locator")), staging_id=str(descriptor.get("staging_id")))
    resolver = descriptor.get("credential_resolver")
    if not isinstance(resolver, str) or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", resolver) is None:
        raise _fail("B1", "ссылка на ключ должна быть непрозрачным именем")


# --- stage03: ссылки на ревизии и условия активации -----------------------------------------

_REGISTRY_REF = re.compile(r"rev-([0-9a-f]{32})-g([1-9][0-9]{0,17})")


def registry_ref(upload_id: uuid.UUID, generation: int) -> str:
    """Ссылка выводится из (upload, проверенное поколение): повтор публикации после сбоя достраивает ту же ссылку,
    а публикация другого поколения не может столкнуться с marker прежнего."""
    return f"rev-{upload_id.hex}-g{int(generation)}"


def parse_registry_ref(ref: object) -> tuple[uuid.UUID, int] | None:
    """(upload_id, generation) из ссылки реестра; любая другая строка (локальный receipt) — не ссылка реестра."""
    if not isinstance(ref, str):
        return None
    match = _REGISTRY_REF.fullmatch(ref)
    return None if match is None else (uuid.UUID(hex=match.group(1)), int(match.group(2)))


def check_activation_evidence(
    *, manifest_sha256: str, verified_sha256: str | None, generation: int, frozen_generation: int | None,
    verified_generation: int | None, published_digest: str | None = None,
) -> None:
    """Активировать можно только то, что сервер проверил на текущем поколении и чей digest сошёлся (B40)."""
    if verified_sha256 is None or verified_sha256 != manifest_sha256:
        raise _fail("B40", "digest проверки не совпадает с manifest", code="state_conflict")
    if frozen_generation is None or verified_generation != frozen_generation or frozen_generation != generation:
        raise _fail("B40", "проверка относится не к текущему поколению", code="state_conflict")
    if published_digest is not None and published_digest != manifest_sha256:
        raise _fail("B40", "опубликованные байты не совпадают с manifest", code="state_conflict")


# --- C1 transport: допустимая команда передачи --------------------------------------------------

_FORBIDDEN_RSYNC_PREFIXES = (
    "--ignore-existing", "--existing", "--remove-source", "--copy-links", "--copy-unsafe-links", "--delete-excluded",
    "--update", "--size-only", "--ignore-times", "--append", "--partial-dir", "--rsync-path", "-e", "-L", "-K",
)
_FORBIDDEN_SHORT_LETTERS = frozenset("uLKe")
# Любой параметр, который удаляет или вычищает файлы получателя (`--del`, `--delete-after`, `--max-delete=…`, …).
_DELETING_RSYNC_PREFIXES = ("--del", "--remove", "--prune", "--max-delete", "--force")


# `[user@]host:/path`; host is a name or a bracketed IPv6 literal (ServerProfile.rsync_address form).
_REMOTE_DESTINATION = re.compile(
    r"(?:[^@/\[\]:\s]+@)?(?:\[[0-9A-Fa-f:.]+\]|[^@/\[\]:\s]+):(?P<path>/.*)", re.DOTALL
)


def _check_own_staging_destination(items: Sequence[str], destination: str, expected_staging_locator: str) -> None:
    """Цель команды всегда ровно собственный staging: `[user@host:]/<абсолютный корень>/staging/<owner>/<node>/<stg>/`.

    Проверка не зависит от набора параметров: широкая цель недопустима и без `--delete*`, и в dry-run.
    """
    if items[-1] != destination:
        raise _fail("B10", "цель команды не совпадает с заявленным staging")
    if destination.startswith("/"):
        path = destination
    else:
        remote = _REMOTE_DESTINATION.fullmatch(destination)
        path = remote.group("path") if remote else ""
    if not path.startswith("/") or not path.endswith("/"):
        raise _fail("B10", "цель staging должна быть абсолютным каталогом")
    parts = path[1:-1].split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _fail("B10", "путь staging содержит пустые или относительные сегменты")
    if len(parts) < 5 or parts[-4] != "staging" or "/".join(parts[-3:]) != expected_staging_locator.rstrip("/"):
        raise _fail("B10", "цель не является собственным staging этой загрузки")
    check_staging_locator(expected_staging_locator, staging_id=parts[-1])


def check_rsync_upload_argv(argv: Sequence[str], *, destination: str, expected_staging_locator: str) -> None:
    """Команда передачи в staging: только сверка по содержимому, закреплённый ключ хоста, цель — свой staging.

    Принимает уже собранный массив. `--ignore-existing` запрещён: он выдавал остатки прежней попытки за доставленные
    файлы (B40). Цель всегда обязана быть точным путём собственного staging (`.../staging/<owner>/<node>/<staging>/`), независимо от набора параметров.
    """
    items = [str(item) for item in argv]
    if not items or items[0] != "rsync":
        raise _fail("B10", "передача выполняется только rsync")
    if "--" not in items:
        raise _fail("B10", "в команде нет разделителя аргументов")
    options = items[: items.index("--")]
    for option in options:
        if option.startswith(_FORBIDDEN_RSYNC_PREFIXES):
            raise _fail("B40", "параметр rsync скрывает остатки или расширяет доступ")
        # Сгруппированные короткие флаги (`-u`, `-ru`, `-aL`) не должны обходить запреты длинных/коротких форм.
        if re.fullmatch(r"-[^-].*", option) and set(option[1:]) & _FORBIDDEN_SHORT_LETTERS:
            raise _fail("B40", "короткий параметр rsync скрывает остатки или расширяет доступ")
    if "--checksum" not in options:
        raise _fail("B40", "передача без сверки содержимого")
    rsh = [o for o in options if o.startswith("--rsh=")]
    if len(rsh) != 1 or "StrictHostKeyChecking=yes" not in rsh[0] or "GlobalKnownHostsFile=/dev/null" not in rsh[0]:
        raise _fail("B11", "ключ хоста не закреплён")
    _check_own_staging_destination(items, destination, expected_staging_locator)

