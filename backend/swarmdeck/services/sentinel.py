"""Тир 4 «sentinel» (архитектура ролей 2026-10-17): детектив гигиены секретов и сети.

Ищет секреты там, где их быть не должно: логи, диффы патчей, карточки находок, черновики постов
contenter'а, артефакты. Ищет сетевые аномалии (B38): адреса metadata облаков, выходы в host-сеть,
обращения к соседям по подсети. Паттерны секретов — только из `dontdo.guards.secrets`
(переиспользуются, не дублируются); классификация адресов — из `dontdo.guards.network`.

Жёсткие границы:
- файлы-хранилища секретов (.env, *.session, ключи, ~/.ssh, secrets/) НЕ читаются никогда:
  там секрету быть положено; сканируются только места, где секрета быть не должно;
- значения секретов никуда не копируются: в находке — тип, место и отпечаток (B2/B6/B7);
- сервис только читает: SELECT'ы и чтение файлов, мутаций нет (ни UPDATE, ни unlink);
- алерт — только через почтальона (`services/postman.py`), напрямую в Telegram — никогда;
- дедуп алертов на источник: 30 минут (`SourceDeduper`; поверх — дедуп почтальона по
  (source, dedupe_key), который переживает рестарт процесса).

Периодический запуск привязывается к планировщику отдельно (точка подключения — в отчёте агента).
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.network import classify_ip
from dontdo.guards.secrets import scan_json, scan_lines
from swarmdeck.core.models.findings import FindingRow, OfferRevisionRow
from swarmdeck.core.models.journal import JournalEntry
from swarmdeck.core.models.patches import PatchRow
from swarmdeck.core.models.posts import PostDraft
from swarmdeck.services import postman

log = logging.getLogger("swarmdeck.sentinel")

DEFAULT_DEDUP_WINDOW = timedelta(minutes=30)  # «один источник — не чаще 30 минут» (как у почтальона)
MAX_FILE_BYTES = 8 * 1024 * 1024  # больше не читаем; усечение честно помечается в отчёте (B22)
DB_LIMIT = 500  # верх потока на один коллектор за проход
MAX_FINDINGS_PER_ITEM = 200  # сверх — счётчик overflow, алерт не распухает
ALERT_LINES_LIMIT = 20  # строк находок в одном алерте
ALERT_TEXT_LIMIT = 3900  # запас под TEXT_LIMIT почтальона (4032)

# Места, где секрету быть ПОЛОЖЕНО: sentinel их не открывает (см. сид роли, правило 1).
_FORBIDDEN_BASENAMES = frozenset(
    {".env", ".netrc", ".pgpass", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
     "credentials.json", "secrets.json", "secrets.yaml", "secrets.yml"}
)
_FORBIDDEN_SUFFIXES = (".session", ".session-journal", ".pem", ".key", ".p12", ".pfx", ".kdbx")
_FORBIDDEN_PREFIXES = (".env.",)  # .env.local, .env.prod и т. п.
_FORBIDDEN_DIR_PARTS = frozenset({".ssh", ".gnupg", "secrets"})

# Сетевые аномалии: контексты, в которых адрес — это попытка достучаться, а не шум.
_URL_RE = re.compile(r"(?i)\bhttps?://([^\s/\"'<>]+)")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_HOST_NETWORK_RE = re.compile(
    r"(?i)(?:--net(?:work)?[ =]host\b|network_mode\s*[:=]\s*[\"']?host\b|host\.docker\.internal\b)"
)
# Суффиксы внутренних имён — как в dontdo.guards.network (_REGISTRY_BAD_SUFFIXES); там они
# приватные, поэтому здесь своё зеркало для детекции (политика остаётся в dontdo).
_INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet")
_NET_KINDS = frozenset({"net_metadata", "net_host_network", "net_subnet_neighbor"})


@dataclass(frozen=True)
class Finding:
    """Одна находка. `detail` — только для сетевых находок (адрес/маркер; это не секрет).

    Для секретов значение не сохраняется нигде: fingerprint — sha256-префикс от
    (kind + строка целиком), позволяет сверить два вхождения одного места, ничего не раскрывая.
    """

    kind: str  # тип из dontdo.guards.secrets (llm_key, …) или net_*
    source: str  # где найдено: "agent.log", "post_drafts/<id>", "patches/<id>", …
    location: str  # "строка N" или jsonpath ("$.terms.api_key"); может быть ""
    fingerprint: str  # "sha256:" + 12 hex; отпечаток места, не значения
    detail: str = ""  # только для net_*: совпавший адрес/хост


@dataclass(frozen=True)
class ScanItem:
    """Документ на проверку: имя источника и текст. Значения секретов в name не помещают."""

    source: str
    text: str


@dataclass(frozen=True)
class FileScan:
    path: str
    findings: tuple[Finding, ...]
    skipped: str | None = None  # причина пропуска: "secret_store:*", "binary", "unreadable:*"
    truncated: bool = False  # файл прочитан не целиком (честная пометка, а не тихая потеря)


@dataclass
class ScanReport:
    """Итог прохода; сводка для ведомости и журнала джоба (без значений секретов)."""

    scanned: int = 0
    skipped_forbidden: list[str] = field(default_factory=list)
    skipped_other: list[str] = field(default_factory=list)
    truncated: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    overflow: int = 0  # находки сверх MAX_FINDINGS_PER_ITEM на источник
    alerts_sent: int = 0
    alerts_deduped: int = 0

    def summary(self) -> str:
        """Одна строка для журнала джоба (как у соседних джобов)."""
        return (
            f"проверено {self.scanned}, находок {len(self.findings)}"
            f" (секреты: {sum(1 for f in self.findings if f.kind not in _NET_KINDS)},"
            f" сеть: {sum(1 for f in self.findings if f.kind in _NET_KINDS)}),"
            f" алертов {self.alerts_sent}, дедуп {self.alerts_deduped},"
            f" пропущено хранилищ {len(self.skipped_forbidden)}"
        )


# ----------------------------------------------------------------------------------------------------------------------
# Отпечатки и детекция (чистые функции)
# ----------------------------------------------------------------------------------------------------------------------


def _fingerprint(kind: str, text: str) -> str:
    digest = hashlib.sha256(f"{kind}\n{text.strip()}".encode()).hexdigest()
    return f"sha256:{digest[:12]}"


def forbidden_reason(path: str | Path) -> str | None:
    """Причина, по которой путь не открывается (хранилище секретов), или None."""
    p = Path(path)
    name = p.name.lower()
    if name in _FORBIDDEN_BASENAMES:
        return "secret_store:name"
    if any(name.startswith(prefix) for prefix in _FORBIDDEN_PREFIXES):
        return "secret_store:env"
    if any(name.endswith(suffix) for suffix in _FORBIDDEN_SUFFIXES):
        return "secret_store:suffix"
    if {part.lower() for part in p.parts} & _FORBIDDEN_DIR_PARTS:
        return "secret_store:dir"
    return None


def _url_host(netloc: str) -> str:
    host = netloc.rsplit("@", 1)[-1]  # userinfo отбрасываем, он нам не нужен
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end > 0 else ""
    return host.split(":", 1)[0].lower().rstrip(".")


def _classify_host(host: str) -> str | None:
    """Вид аномалии по хосту из URL или None. loopback/localhost не флагаются: мосты роя на 127.0.0.1 — норма."""
    try:
        ip = ip_address(host)
    except ValueError:
        if host != "localhost" and any(host.endswith(sfx) for sfx in _INTERNAL_SUFFIXES):
            return "net_subnet_neighbor"
        return None
    reason = classify_ip(ip)
    if reason is None or reason in ("loopback", "unspecified"):
        return None
    if reason in ("metadata", "link_local"):
        return "net_metadata"
    return "net_subnet_neighbor"  # private / reserved / not_global / embedded_*


def _net_hits(line: str) -> list[tuple[str, str]]:
    """(kind, token) по строке. Секреты здесь не ищутся — только адреса и маркеры host-сети."""
    hits: list[tuple[str, str]] = []
    if _HOST_NETWORK_RE.search(line):
        hits.append(("net_host_network", "host-network"))
    for match in _URL_RE.finditer(line):
        host = _url_host(match.group(1))
        if host:
            kind = _classify_host(host)
            if kind is not None:
                hits.append((kind, host))
    for match in _IPV4_RE.finditer(line):
        token = match.group()
        try:
            ip = ip_address(token)
        except ValueError:
            continue  # 999.1.2.3 — не адрес
        if classify_ip(ip) == "metadata":
            hits.append(("net_metadata", token))
    return hits


def scan_item(item: ScanItem, *, max_findings: int = MAX_FINDINGS_PER_ITEM) -> tuple[list[Finding], int]:
    """Сканирует один документ. Возвращает (находки, сколько сверх лимита отброшено)."""
    findings: list[Finding] = []
    lines = item.text.splitlines()
    for lineno, kind in scan_lines(lines):
        findings.append(
            Finding(kind=kind, source=item.source, location=f"строка {lineno}",
                    fingerprint=_fingerprint(kind, lines[lineno - 1]))
        )
    for lineno, line in enumerate(lines, 1):
        seen: set[tuple[str, str]] = set()
        for kind, token in _net_hits(line):
            if (kind, token) in seen:
                continue  # http://169.254.169.254/ даёт тот же токен дважды (URL + голый IP)
            seen.add((kind, token))
            findings.append(
                Finding(kind=kind, source=item.source, location=f"строка {lineno}",
                        fingerprint=_fingerprint(kind, token), detail=token)
            )
    if len(findings) > max_findings:
        return findings[:max_findings], len(findings) - max_findings
    return findings, 0


def scan_items(items: Iterable[ScanItem]) -> tuple[list[Finding], int]:
    """Пачка документов; второе число — суммарный overflow."""
    all_findings: list[Finding] = []
    overflow = 0
    for item in items:
        found, over = scan_item(item)
        all_findings.extend(found)
        overflow += over
    return all_findings, overflow


def scan_payload(source: str, obj: Any) -> list[Finding]:
    """JSON-полезная нагрузка (например, terms карточки находки) — через scan_json dontdo; значения не возвращаются."""
    return [
        Finding(kind=f.kind, source=source, location=f.path, fingerprint=_fingerprint(f.kind, f.path))
        for f in scan_json(obj)
    ]


# ----------------------------------------------------------------------------------------------------------------------
# Файлы (логи, артефакты на диске): только чтение
# ----------------------------------------------------------------------------------------------------------------------


def collect_files(root: str | Path, *, suffixes: tuple[str, ...] | None = None) -> Iterator[Path]:
    """Файлы под корнем (или сам файл); симлинки пропускаются — могут вести в хранилище секретов."""
    base = Path(root)
    if base.is_file() and not base.is_symlink():
        yield base
        return
    if not base.is_dir():
        return
    for path in sorted(base.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if suffixes is not None and path.suffix.lower() not in suffixes:
            continue
        yield path


def scan_file(path: str | Path, *, max_bytes: int = MAX_FILE_BYTES) -> FileScan:
    """Читает и сканирует один файл. Хранилища секретов не открываются вовсе (skipped=secret_store:*)."""
    p = Path(path)
    source = str(p)
    reason = forbidden_reason(p)
    if reason is not None:
        return FileScan(path=source, findings=(), skipped=reason)
    try:
        with p.open("rb") as fh:
            data = fh.read(max_bytes + 1)
    except OSError as exc:
        return FileScan(path=source, findings=(), skipped=f"unreadable:{type(exc).__name__}")
    if b"\x00" in data[:8192]:
        return FileScan(path=source, findings=(), skipped="binary")
    truncated = len(data) > max_bytes
    text = data[:max_bytes].decode("utf-8", errors="replace")
    findings, _ = scan_item(ScanItem(source=source, text=text))
    return FileScan(path=source, findings=tuple(findings), truncated=truncated)


# ----------------------------------------------------------------------------------------------------------------------
# Коллекторы из БД: только SELECT, ничего не пишут
# ----------------------------------------------------------------------------------------------------------------------


async def collect_post_drafts(session: AsyncSession, *, limit: int = DB_LIMIT) -> list[ScanItem]:
    """Черновики и одобренные посты contenter'а: гейт перед публикацией (секрет в посте — утечка наружу)."""
    rows = (
        await session.execute(
            select(PostDraft.id, PostDraft.title, PostDraft.html)
            .where(PostDraft.status.in_(("draft", "approved")))
            .order_by(PostDraft.updated_at.desc())
            .limit(limit)
        )
    ).all()
    return [ScanItem(source=f"post_drafts/{row.id}", text=f"{row.title}\n{row.html}") for row in rows]


async def collect_patch_diffs(session: AsyncSession, *, limit: int = DB_LIMIT) -> list[ScanItem]:
    """Диффы предложенных патчей: секрет в диффе попадёт в git при принятии (B1)."""
    rows = (
        await session.execute(
            select(PatchRow.patch_id, PatchRow.summary, PatchRow.diff_text)
            .order_by(PatchRow.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [ScanItem(source=f"patches/{row.patch_id}", text=f"{row.summary}\n{row.diff_text}") for row in rows]


async def collect_journal_summaries(session: AsyncSession, *, limit: int = DB_LIMIT) -> list[ScanItem]:
    """Сводки записей журнала сессий: payload живёт в артефактах, здесь — строка summary (B7)."""
    rows = (
        await session.execute(
            select(JournalEntry.entry_id, JournalEntry.summary)
            .order_by(JournalEntry.occurred_at.desc())
            .limit(limit)
        )
    ).all()
    return [ScanItem(source=f"journal/{row.entry_id}", text=row.summary) for row in rows]


async def collect_finding_cards(session: AsyncSession, *, limit: int = DB_LIMIT) -> list[ScanItem]:
    """Карточки находок: terms/assessment оффера — туда ключ не копируют, только флаг (B6); проверяем."""
    rows = (
        await session.execute(
            select(FindingRow.finding_id, OfferRevisionRow.terms, OfferRevisionRow.assessment)
            .join(OfferRevisionRow, FindingRow.offer_revision_id == OfferRevisionRow.offer_revision_id)
            .order_by(FindingRow.last_seen_at.desc())
            .limit(limit)
        )
    ).all()
    items = []
    for row in rows:
        text = json.dumps({"terms": row.terms, "assessment": row.assessment},
                          ensure_ascii=False, sort_keys=True, default=str)
        items.append(ScanItem(source=f"findings/{row.finding_id}", text=text))
    return items


DB_COLLECTORS: dict[str, Callable[..., Awaitable[list[ScanItem]]]] = {
    "post_drafts": collect_post_drafts,
    "patch_diffs": collect_patch_diffs,
    "journal": collect_journal_summaries,
    "findings": collect_finding_cards,
}


# ----------------------------------------------------------------------------------------------------------------------
# Дедуп и алерты через почтальона
# ----------------------------------------------------------------------------------------------------------------------


class SourceDeduper:
    """Не чаще одного алерта на источник за окно (30 минут по умолчанию).

    Процессный трекер: быстрый отсев до обращения к БД. Дедуп почтальона по
    (source, dedupe_key) остаётся вторым, настойчивым слоем — он переживает рестарт.
    """

    def __init__(self, window: timedelta = DEFAULT_DEDUP_WINDOW,
                 *, clock: Callable[[], datetime] | None = None) -> None:
        if window <= timedelta(0):
            raise ValueError("окно дедупа должно быть положительным")
        self.window = window
        self._clock = clock or (lambda: datetime.now(UTC))
        self._last: dict[str, datetime] = {}

    def allow(self, key: str, *, now: datetime | None = None) -> bool:
        now = now or self._clock()
        stale = [k for k, at in self._last.items() if at <= now - self.window]
        for k in stale:
            del self._last[k]
        last = self._last.get(key)
        if last is not None:
            return False
        self._last[key] = now
        return True

    def __len__(self) -> int:
        return len(self._last)


def format_alert(source: str, findings: Sequence[Finding], *, max_lines: int = ALERT_LINES_LIMIT) -> str:
    """Текст алерта для почтальона (HTML): типы, места, отпечатки — без значений секретов.

    Почтальон дополнительно вырезает секретоподобное своим redact, но контракт sentinel'а —
    не отправлять лишнего вовсе.
    """
    net = sum(1 for f in findings if f.kind in _NET_KINDS)
    secrets_n = len(findings) - net
    if secrets_n and net:
        what = f"секреты ({secrets_n}) и сетевые аномалии ({net})"
    elif secrets_n:
        what = f"секреты ({secrets_n})"
    else:
        what = f"сетевые аномалии ({net})"
    lines = [f"<b>sentinel: {what}</b>", f"Источник: {html.escape(source)}"]
    for f in findings[:max_lines]:
        row = f"• {f.kind}"
        if f.location:
            row += f" — {html.escape(f.location)}"
        if f.detail:  # только сетевые адреса, не секреты
            row += f" ({html.escape(f.detail)})"
        row += f" · {f.fingerprint}"
        lines.append(row)
    if len(findings) > max_lines:
        lines.append(f"…и ещё {len(findings) - max_lines} находок — полный список в ведомости.")
    lines.append("Значения не приводятся (B2/B6); sentinel только фиксирует — чистка не выполняется.")
    text = "\n".join(lines)
    if len(text) > ALERT_TEXT_LIMIT:
        text = text[: ALERT_TEXT_LIMIT - 40].rstrip() + "\n…[текст алерта усечён]"
    return text


EnqueueFn = Callable[..., Awaitable[Any]]  # сигнатура postman.enqueue


async def alert_findings(
    session: AsyncSession,
    findings: Sequence[Finding],
    *,
    deduper: SourceDeduper | None = None,
    now: datetime | None = None,
    enqueue: EnqueueFn = postman.enqueue,
) -> tuple[int, int]:
    """Группирует находки по источнику и ставит по одному алерту на источник через почтальона.

    Возвращает (отправлено, задедуплено). Напрямую в Telegram не ходит никогда.
    """
    deduper = deduper if deduper is not None else SourceDeduper()
    if now is None:
        now = deduper._clock()  # единые часы прохода: дедуп и почтальон видят одно «сейчас»
    by_source: dict[str, list[Finding]] = {}
    for f in findings:
        by_source.setdefault(f.source, []).append(f)
    sent = deduped = 0
    for source in sorted(by_source):
        if not deduper.allow(source, now=now):
            deduped += 1
            continue
        await enqueue(
            session,
            source="sentinel",
            priority=postman.Priority.alert,
            text=format_alert(source, by_source[source]),
            dedupe_key=f"sentinel:{source}",
            incident=True,
            at=now,
        )
        sent += 1
    return sent, deduped


# ----------------------------------------------------------------------------------------------------------------------
# Проход целиком
# ----------------------------------------------------------------------------------------------------------------------


async def run_scan(
    session: AsyncSession,
    *,
    paths: Iterable[str | Path] = (),
    db_sources: Iterable[str] = tuple(DB_COLLECTORS),
    deduper: SourceDeduper | None = None,
    now: datetime | None = None,
    enqueue: EnqueueFn = postman.enqueue,
    file_max_bytes: int = MAX_FILE_BYTES,
    db_limit: int = DB_LIMIT,
) -> ScanReport:
    """Один проход сторожа: файлы из `paths` + коллекторы БД из `db_sources`, затем алерты.

    Только чтение: файлы открываются на чтение, БД — SELECT'ами; мутаций нет.
    """
    report = ScanReport()
    items: list[ScanItem] = []
    for raw in paths:
        for path in collect_files(raw):
            scan = scan_file(path, max_bytes=file_max_bytes)
            if scan.skipped is not None:
                (report.skipped_forbidden if scan.skipped.startswith("secret_store")
                 else report.skipped_other).append(scan.path)
                continue
            report.scanned += 1
            if scan.truncated:
                report.truncated.append(scan.path)
            report.findings.extend(scan.findings)
    for name in db_sources:
        collector = DB_COLLECTORS.get(name)
        if collector is None:
            log.warning("sentinel: неизвестный источник БД %r — пропущен", name)
            continue
        collected = await collector(session, limit=db_limit)
        report.scanned += len(collected)
        items.extend(collected)
    found, overflow = scan_items(items)
    report.findings.extend(found)
    report.overflow += overflow
    report.alerts_sent, report.alerts_deduped = await alert_findings(
        session, report.findings, deduper=deduper, now=now, enqueue=enqueue
    )
    return report
