"""B1/B3/B10/B17/B40: границы серверных операций harness — проверочные пресеты, cleanup, управление службой.

Guard получает обычные данные (str/list/dict), не импортирует ни swarmdeck, ни harness и ничего не пишет.
Он отвечает на вопросы «можно ли запустить этот argv как именованный пресет», «можно ли удалять этот путь в cleanup»
и «можно ли признать операцию выполненной», но не доказывает сам эффект: его доказывает наблюдение исполнителя.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from typing import Any

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import safe_relative_name

PRESETS = frozenset({"pytest", "typecheck", "test", "build", "git-status", "git-diff"})
# Исполняемые файлы пресетов: только имя из белого списка (python — интерпретатор сервера, не из проекта).
ALLOWED_EXECUTABLES = frozenset({"python", "npm", "git"})
MAX_ARGV = 16
MAX_ARG_BYTES = 256
MAX_DEADLINE_S = 600
CLEANUP_ROOTS = frozenset({"staging", "frozen", "published"})
# Корни, которые cleanup не трогает ни при каких условиях: маркеры публикации, результаты прогонов, доказательства операций.
PROTECTED_ROOTS = frozenset({"markers", "results", "operations"})
CLEANUP_KINDS = frozenset({"staging", "frozen", "revision", "retired_revision"})
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REF = re.compile(r"[A-Za-z0-9._-]{1,128}")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _fail(rule: str, message: str, *, code: str = "validation_error") -> GuardViolation:
    return GuardViolation(rule, message, code=code)


def check_preset_name(preset: object) -> str:
    if not isinstance(preset, str) or preset not in PRESETS:
        raise _fail("B40", "неизвестный проверочный пресет")
    return preset


def check_preset_argv(preset: str, argv: Sequence[object]) -> list[str]:
    """Argv именованного пресета: список строк, без shell и без инлайн-кода; первый элемент — белый список."""
    check_preset_name(preset)
    if not isinstance(argv, (list, tuple)) or not 1 <= len(argv) <= MAX_ARGV:
        raise _fail("B17", "argv пресета имеет недопустимую длину")
    items: list[str] = []
    for item in argv:
        if not isinstance(item, str) or not item or len(item.encode("utf-8")) > MAX_ARG_BYTES or _CTRL.search(item):
            raise _fail("B17", "argv пресета содержит недопустимый элемент")
        items.append(item)
    executable = os.path.basename(items[0]).lower()
    if re.fullmatch(r"python[0-9.]*", executable):
        executable = "python"
    if executable not in ALLOWED_EXECUTABLES:
        raise _fail("B17", "исполняемый файл пресета не разрешён")
    if any(arg in ("-c", "-e", "--eval", "--exec") for arg in items[1:]):
        raise _fail("B17", "инлайн-код в пресете запрещён")
    if executable == "python" and items[1:3] == ["-m", "pip"]:
        raise _fail("B17", "установка пакетов не входит в пресет")
    return items


def check_deadline(deadline_s: object) -> int:
    if isinstance(deadline_s, bool) or not isinstance(deadline_s, int) or not 1 <= deadline_s <= MAX_DEADLINE_S:
        raise _fail("B40", "срок проверки вне допустимого диапазона")
    return deadline_s


def check_cleanup_path(path: object) -> str:
    """Путь кандидата относительно корня реестра: `staging|frozen|published/...`, без защищённых корней и обходов."""
    if not isinstance(path, str):
        raise _fail("B10", "путь cleanup некорректен")
    try:
        safe_relative_name(path)
    except GuardViolation as exc:
        raise _fail("B10", "путь cleanup некорректен") from exc
    head = path.split("/", 1)[0]
    if head in PROTECTED_ROOTS or head not in CLEANUP_ROOTS:
        raise _fail("B10", "cleanup не касается этого корня", code="forbidden")
    if path.count("/") < 1:
        raise _fail("B10", "cleanup не удаляет корень целиком", code="forbidden")
    return path


def check_cleanup_item(item: Mapping[str, Any]) -> None:
    kind, ref, path = item.get("kind"), item.get("ref"), item.get("path")
    if kind not in CLEANUP_KINDS:
        raise _fail("B10", "вид кандидата cleanup неизвестен")
    if not isinstance(ref, str) or _REF.fullmatch(ref) is None:
        raise _fail("B10", "ссылка кандидата cleanup некорректна")
    check_cleanup_path(path)
    expected = {"staging": "staging", "frozen": "frozen", "revision": "published", "retired_revision": "published"}[kind]
    if not isinstance(path, str) or path.split("/", 1)[0] != expected:
        raise _fail("B10", "путь кандидата не соответствует его виду", code="forbidden")
    fingerprint = item.get("fingerprint")
    if not isinstance(fingerprint, Mapping) or not all(
        isinstance(fingerprint.get(key), int) and fingerprint[key] >= 0 for key in ("dev", "ino", "files", "bytes")
    ) or not isinstance(fingerprint.get("tree"), str) or _SHA256.fullmatch(fingerprint["tree"]) is None:
        raise _fail("B40", "у кандидата cleanup нет отпечатка байт и inode")


def check_cleanup_candidates(items: Sequence[Mapping[str, Any]], *, max_items: int = 2000) -> None:
    """Набор кандидатов: уникальные пути, ни один не лежит внутри другого."""
    if len(items) > max_items:
        raise _fail("B40", "слишком много кандидатов cleanup", code="payload_too_large")
    paths: list[str] = []
    for item in items:
        check_cleanup_item(item)
        paths.append(str(item["path"]))
    if len(set(paths)) != len(paths):
        raise _fail("B40", "кандидаты cleanup повторяются")
    ordered = sorted(paths)
    for first, second in zip(ordered, ordered[1:], strict=False):
        if second.startswith(first + "/"):
            raise _fail("B40", "кандидаты cleanup вложены друг в друга")


def check_keep_preserved(revision_refs_in_use: Sequence[str], candidates: Sequence[Mapping[str, Any]]) -> None:
    """Ревизия, на которую ссылается незавершённая работа, не может быть кандидатом."""
    busy = set(revision_refs_in_use)
    for item in candidates:
        if item.get("kind") == "revision" and item.get("ref") in busy:
            raise _fail("B1", "ревизия используется незавершённой работой", code="state_conflict")


def check_completion_evidence(kind: str, observation: Mapping[str, Any], exit_status: int | None) -> None:
    """B40: «completed» не выдаётся по одному слову менеджера/нулевому коду без наблюдения."""
    if kind.startswith("check."):
        if exit_status is None or not isinstance(observation.get("process"), Mapping):
            raise _fail("B40", "результат проверки без exit status и инвентаря процессов", code="state_conflict")
    elif kind.startswith("worker."):
        seen = observation.get("after")
        if not isinstance(seen, Mapping) or seen.get("state") in (None, "unavailable"):
            raise _fail("B40", "результат worker без наблюдаемого состояния службы", code="state_conflict")


def check_output_ref(ref: object) -> str:
    """Ссылка на stdout/stderr/артефакт: относительный путь внутри `operations/`."""
    if not isinstance(ref, str):
        raise _fail("B10", "ссылка на вывод некорректна")
    try:
        safe_relative_name(ref)
    except GuardViolation as exc:
        raise _fail("B10", "ссылка на вывод некорректна") from exc
    if ref.split("/", 1)[0] != "operations" or ref.count("/") < 2:
        raise _fail("B10", "ссылка на вывод вне operations/", code="forbidden")
    return ref
