"""Официальные домены сервисов. Класс источника присваивает сервер по списку владельца: ни модель, ни сама страница его не задают.

Запись `example.com` покрывает хост `example.com` и `www.example.com`; поддомены — только явной записью `*.example.com`
(общие площадки вроде `github.io` владелец не добавляет). Официальной считается только страница по https, финальный адрес которой
(после редиректов) попадает в список."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.official_domains import OfficialDomainRow
from swarmdeck.services.common import database_errors
from swarmdeck.wire.c10_findings import SourceKind
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

MAX_DOMAINS = 500
_DOMAIN = re.compile(r"(\*\.)?([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?")


def _ascii(host: str) -> str:
    """Unicode-хост → punycode (так его видит соединение); непреобразуемый остаётся как есть и не совпадёт ни с чем."""
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def normalize(value: object) -> str:
    domain = value.strip().lower().rstrip(".") if isinstance(value, str) else ""
    if domain.startswith("*."):
        domain = "*." + _ascii(domain[2:])
    else:
        domain = _ascii(domain)
    try:
        ipaddress.ip_address(domain.removeprefix("*."))
    except ValueError:
        pass
    else:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="domain", code="ip_not_allowed")])
    if len(domain) > 253 or not _DOMAIN.fullmatch(domain):
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="domain", code="invalid_domain")])
    return domain


def candidates(host: str) -> list[str]:
    """Записи списка, которые покрывают хост."""
    host = _ascii(host.lower().rstrip("."))
    bare = host.removeprefix("www.")
    parts = host.split(".")
    return list({host, bare, *(f"*.{'.'.join(parts[i:])}" for i in range(1, len(parts) - 1))})


@database_errors
async def list_domains(session: AsyncSession) -> list[str]:
    return list(await session.scalars(select(OfficialDomainRow.domain).order_by(OfficialDomainRow.domain)))


@database_errors
async def set_official(session: AsyncSession, domain: object, *, official: bool) -> list[str]:
    """Добавляет или убирает запись; повтор той же команды ничего не меняет."""
    name = normalize(domain)
    if official:
        known = await list_domains(session)
        if name in known:
            return known
        if len(known) >= MAX_DOMAINS:
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="domain", code="too_many")])
        await session.execute(insert(OfficialDomainRow).values(domain=name).on_conflict_do_nothing())
    else:
        await session.execute(delete(OfficialDomainRow).where(OfficialDomainRow.domain == name))
    return await list_domains(session)


@database_errors
async def classify(session: AsyncSession, url: str) -> SourceKind:
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return SourceKind.unknown
    if parts.scheme != "https" or not host:
        return SourceKind.unknown
    found = await session.scalar(select(OfficialDomainRow.domain).where(OfficialDomainRow.domain.in_(candidates(host))).limit(1))
    return SourceKind.official if found is not None else SourceKind.unknown
