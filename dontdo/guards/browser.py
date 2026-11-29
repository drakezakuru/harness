"""Границы браузерного broker (→ п. B2, B38; нумерация от 2026-10-15).

Канон 2026-10-15: старые B34 (регистрация/вход по согласию) и B47 (неизвестная классификация)
сняты — claim автоматический, взаимодействие с формами регистрации, входа и оплаты разрешено.
Остаются: адресная политика (SSRF, B38) и защита секретов из ввода (B2).
"""

from __future__ import annotations

from typing import Protocol

from dontdo.guards import network
from dontdo.guards.base import GuardViolation


class Resolver(Protocol):
    async def resolve(self, host: str) -> list[str]: ...


async def validate_url(url: str, resolver: Resolver, *, allowed_ports: tuple[int, ...] = (80, 443)) -> network.FetchTarget:
    target = network.parse_fetch_url(url, allowed_ports=allowed_ports)
    addresses = [target.host] if target.is_ip_literal else await resolver.resolve(target.host)
    network.validate_resolution(addresses)
    return target


def classify_interaction(action: str, *, form_kind: str | None, input_type: str | None = None) -> None:
    """С 2026-10-15 ничего не запрещает: формы регистрации, входа и оплаты — штатная работа.

    Функция оставлена как единая точка проверки: если владелец вернёт ограничения,
    они появятся здесь, а вызывающий код менять не придётся.
    """
    return None


def reject_sensitive_input(text: str | None) -> None:
    if text is not None:
        from dontdo.guards.secrets import find_in_text

        if find_in_text(text):
            raise GuardViolation("B2", "Обнаружен чувствительный ввод.")
