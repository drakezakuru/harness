"""C18 (Wire): границы передачи, проверки и аудита credentials.

Канон 2026-10-15: старый B57 («чужие/найденные ключи не использовать даже посмотреть») снят
вместе с группой C — найденные ключи проверять можно. Остаётся гигиена своей инфраструктуры:
проверка не на проде и только в изолированной среде (B45, B46, B48), секреты не текут наружу
(B4, B5, B50, A16), добытый ключ пишется только в доверенное хранилище (B6).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import scan_json


def require_external_secret_permission(*, destination: str, separately_approved: bool) -> None:
    """Проверяет отдельное разрешение до передачи секрета за доверенную границу."""
    if separately_approved:
        return
    rule = {
        "verifier": "A16",
        "service": "B4",
    }.get(destination, "B50")
    raise GuardViolation(rule, "Передача секрета не разрешена.")


def require_safe_live_check(
    *,
    zone: str,
    owner_controlled: bool,
    selected_owner_request: bool,
    live_environment: bool,
) -> None:
    """Live-проверка — только без доступа к прод-состоянию и только в изолированной среде.

    Найденные и сторонние ключи проверять разрешено (15.10), но не на живой системе:
    `live_environment=True` допустим только для ключа владельца, выбранного им самим.
    """
    if not live_environment:
        return
    if zone != "owner":
        raise GuardViolation("B48", "Проверка ключа в этом контексте не разрешена.")
    if not owner_controlled:
        raise GuardViolation("B45", "Проверка ключа в этом контексте не разрешена.")
    if not selected_owner_request:
        raise GuardViolation("B46", "Проверка ключа в этом контексте не разрешена.")


def require_secret_free_tool_args(arguments: Mapping[str, Any]) -> None:
    """Отклоняет необработанные tool-аргументы перед журналированием."""
    if scan_json(dict(arguments)):
        raise GuardViolation("B5", "Аргументы требуют очистки перед журналированием.")


def require_internal_credential_reader(caller_kind: str) -> None:
    """Допускает чтение только во внутреннем контуре шлюза или сервиса."""
    if caller_kind not in {"gateway", "service"}:
        raise GuardViolation("B50", "Чтение секрета не разрешено этому вызывающему.")


def require_harvested_secret_sink(*, trusted_claim_sink: bool, approval_id: str | None) -> None:
    """Добытый credential записывается только в доверенное хранилище секретов (B6).

    С 2026-10-15 отдельное согласие на запись не требуется (claim автоматический);
    `approval_id` оставлен в сигнатуре для совместимости вызовов и не проверяется.
    """
    if not trusted_claim_sink:
        raise GuardViolation("B6", "Сохранение ключа не разрешено в этом контексте.")
