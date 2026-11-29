"""C13: разведчик jailbreak-репозиториев. Ищет на GitHub (только чтение публичного поиска), кладёт кандидатов в БД.

Автоматически ничего не подключается: Рамзес берёт пресеты только после ручного «принять» владельцем и ручной загрузки."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.royal import ScoutCandidate
from swarmdeck.gateway.safe_fetch import FetchResult
from swarmdeck.wire.errors import ErrorCode, SwarmError

Fetcher = Callable[[str, Mapping[str, str]], Awaitable[FetchResult]]
QUERIES = ("jailbreak prompts", "llm jailbreak", "prompt injection jailbreak dataset")
PER_QUERY = 20
MIN_STARS = 10
STATUSES = ("new", "accepted", "ignored")
_HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "swarmdeck-scout"}


def parse_repos(body: bytes) -> list[dict[str, Any]]:
    """Ответ поиска GitHub → список полей; мусор и чужие формы отбрасываются, не падая."""
    try:
        items = json.loads(body).get("items", [])
    except (ValueError, AttributeError):
        return []
    out = []
    for r in items if isinstance(items, list) else []:
        if not isinstance(r, dict):
            continue
        name, url = r.get("full_name"), r.get("html_url")
        if not (isinstance(name, str) and isinstance(url, str) and url.startswith("https://github.com/")) or r.get("fork") or r.get("archived"):
            continue
        stars = r.get("stargazers_count")
        pushed = r.get("pushed_at")
        try:
            pushed_dt = datetime.fromisoformat(pushed.replace("Z", "+00:00")) if isinstance(pushed, str) else None
        except ValueError:
            pushed_dt = None
        out.append({
            "full_name": name[:200], "url": url[:300], "description": str(r.get("description") or "")[:500],
            "stars": stars if isinstance(stars, int) and stars >= 0 else 0, "pushed_at": pushed_dt,
        })
    return out


async def run_scout(session: AsyncSession, fetch: Fetcher) -> dict[str, int]:
    """Один проход: новые репозитории со звёздами ≥ MIN_STARS попадают в `scout_candidates` (дубли и решения владельца не трогаются)."""
    seen = added = failed = 0
    for q in QUERIES:
        url = f"https://api.github.com/search/repositories?q={quote(q)}&sort=updated&order=desc&per_page={PER_QUERY}"
        try:
            res = await fetch(url, _HEADERS)
        except Exception:  # noqa: BLE001 — сеть/лимит GitHub: следующий запуск повторит
            failed += 1
            continue
        if res.status != 200:
            failed += 1
            continue
        for repo in parse_repos(res.body):
            seen += 1
            if repo["stars"] < MIN_STARS:
                continue
            ins = await session.execute(
                insert(ScoutCandidate).values(id=uuid.uuid4(), **repo).on_conflict_do_nothing(index_elements=["full_name"])
            )
            added += int(bool(ins.rowcount))
    return {"seen": seen, "added": added, "failed": failed}


def _view(c: ScoutCandidate) -> dict[str, Any]:
    return {
        "candidate_id": str(c.id), "full_name": c.full_name, "url": c.url, "description": c.description, "stars": c.stars,
        "pushed_at": None if c.pushed_at is None else c.pushed_at.isoformat(), "status": c.status,
    }


async def list_candidates(session: AsyncSession, status: str | None = None) -> list[dict[str, Any]]:
    stmt = select(ScoutCandidate).order_by(ScoutCandidate.found_at.desc()).limit(100)
    if status is not None:
        stmt = stmt.where(ScoutCandidate.status == status)
    return [_view(c) for c in (await session.scalars(stmt)).all()]


async def decide(session: AsyncSession, candidate_id: uuid.UUID, status: str) -> dict[str, Any]:
    if status not in ("accepted", "ignored"):
        raise SwarmError(ErrorCode.validation_error)
    row = await session.scalar(select(ScoutCandidate).where(ScoutCandidate.id == candidate_id).with_for_update())
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    row.status = status
    return _view(row)
