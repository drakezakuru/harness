"""Durable delivery-obligation ledger: DELIVERY-1..3 of the verified spec."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

MAX_ATTEMPTS = 3
STALE_AFTER_SECONDS = 24 * 60 * 60
RETENTION_SECONDS = 7 * 24 * 60 * 60
MAX_ROWS = 500

RECOVERED_MARKER = "♻️ Recovered reply — the gateway restarted during delivery, so this may be a duplicate:\n\n"
RECONNECTED_MARKER = (
    "♻️ Recovered reply — the messaging platform reconnected after the original "
    "delivery failed, so this may be a duplicate:\n\n"
)
FLOOD_MARKER = (
    "♻️ Recovered reply — the messaging platform's rate limit refused the original, so part of "
    "it may already have arrived above:\n\n"
)
FLOOD_ERROR_PREFIX = "flood_control:"
FLOOD_RETRY_DEFAULT_SECONDS = 60.0
FLOOD_RETRY_CAP_SECONDS = 15 * 60.0
FLOOD_RETRY_SLACK_SECONDS = 2.0
RETRY_BACKOFF_SECONDS = (30.0, 120.0)
RUNTIME_RETRYABLE_ERRORS = frozenset({"send_path_degraded"})
DEAD_TARGET_ERRORS = frozenset({"dead_target", "chat_not_found", "bot_blocked", "user_deactivated"})
_RAW_FLOOD = re.compile(r"flood control exceeded.*?retry in\s+(\d+(?:\.\d+)?)", re.IGNORECASE)


def raw_flood_wait(text: str) -> Optional[float]:
    match = _RAW_FLOOD.search(text or "")
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def is_flood_error(error: Any) -> bool:
    text = str(error or "").strip().lower()
    return text.startswith(FLOOD_ERROR_PREFIX) or raw_flood_wait(text) is not None


def is_reconnect_only(error: Any) -> bool:
    return str(error or "").strip().lower() in RUNTIME_RETRYABLE_ERRORS


def flood_wait_seconds(error: Any, default: float = FLOOD_RETRY_DEFAULT_SECONDS) -> float:
    text = str(error or "").strip().lower()
    wait = default
    if text.startswith(FLOOD_ERROR_PREFIX):
        try:
            wait = float(text[len(FLOOD_ERROR_PREFIX):].strip())
        except ValueError:
            wait = default
    else:
        raw = raw_flood_wait(text)
        if raw is not None:
            wait = raw
    return wait if wait > 0 else default


def flood_retry_delay(seconds: Any) -> float:
    try:
        wait = float(seconds)
    except (TypeError, ValueError):
        wait = FLOOD_RETRY_DEFAULT_SECONDS
    return min(max(wait, 0.0), FLOOD_RETRY_CAP_SECONDS) + FLOOD_RETRY_SLACK_SECONDS


def flood_not_before(updated_at: Any, last_error: Any) -> float:
    try:
        stamp = float(updated_at or 0.0)
    except (TypeError, ValueError):
        stamp = 0.0
    return stamp + flood_wait_seconds(last_error)


def retry_not_before(updated_at: Any, last_error: Any, attempts: Any) -> Optional[float]:
    """Earliest resend time, or None when the row must be left alone."""
    if is_flood_error(last_error):
        return flood_not_before(updated_at, last_error)
    text = str(last_error or "").strip().lower()
    if is_reconnect_only(text):
        try:
            return float(updated_at or 0.0)
        except (TypeError, ValueError):
            return 0.0
    if text in DEAD_TARGET_ERRORS:
        return None
    spent = int(attempts or 0)
    if spent >= MAX_ATTEMPTS - 1:
        return None
    try:
        stamp = float(updated_at or 0.0)
    except (TypeError, ValueError):
        stamp = 0.0
    return stamp + RETRY_BACKOFF_SECONDS[spent]


def compute_obligation_id(session_key: str, message_ref: str, content: str) -> str:
    raw = f"{session_key}|{message_ref}|{content}".encode("utf-8", "replace")
    return hashlib.sha256(raw).hexdigest()[:24]


class DeliveryLedger:
    """SQLite-backed obligation ledger with owner stamps, CAS claims and markers."""

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        clock: Callable[[], float] = time.time,
        owner: Optional[tuple[int, Optional[int]]] = None,
        alive: Optional[Callable[[Any, Any], bool]] = None,
    ) -> None:
        self.clock = clock
        self.owner = owner or (os.getpid(), int(time.time()))
        self.alive = alive or self._default_alive
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = None
        with self._lock:
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS delivery_obligations (
                    obligation_id TEXT PRIMARY KEY,
                    session_key TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    chat_id TEXT NOT NULL,
                    thread_id TEXT,
                    content TEXT NOT NULL,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    owner_pid INTEGER,
                    owner_started_at INTEGER,
                    last_error TEXT,
                    adapter_profile TEXT
                )"""
            )
            self._conn.commit()

    @staticmethod
    def _default_alive(pid: Any, started_at: Any) -> bool:
        try:
            value = int(pid)
        except (TypeError, ValueError):
            return False
        return value > 0 and Path(f"/proc/{value}").exists()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def record(
        self,
        *,
        obligation_id: str,
        session_key: str,
        platform: str,
        chat_id: str,
        content: str,
        thread_id: Optional[str] = None,
        adapter_profile: Optional[str] = None,
    ) -> str:
        now = self.clock()
        with self._tx() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO delivery_obligations
                   (obligation_id, session_key, platform, chat_id, thread_id, content,
                    state, attempts, created_at, updated_at, owner_pid, owner_started_at, adapter_profile)
                   VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?)""",
                (
                    obligation_id, session_key, platform, str(chat_id), thread_id, content,
                    now, now, self.owner[0], self.owner[1], str(adapter_profile or "default"),
                ),
            )
            self._prune(conn, now)
        return obligation_id

    def state(self, obligation_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM delivery_obligations WHERE obligation_id=?", (obligation_id,)
            ).fetchone()
        return dict(zip(self._columns(), row)) if row else None

    @staticmethod
    def _columns() -> list[str]:
        return [
            "obligation_id", "session_key", "platform", "chat_id", "thread_id", "content",
            "state", "attempts", "created_at", "updated_at", "owner_pid", "owner_started_at",
            "last_error", "adapter_profile",
        ]

    def _update(self, obligation_id: str, state: str, error: str = "") -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE delivery_obligations SET state=?, updated_at=?, last_error=? WHERE obligation_id=?",
                (state, self.clock(), error[:500] if error else None, obligation_id),
            )

    def mark_attempting(self, obligation_id: str) -> None:
        self._update(obligation_id, "attempting")

    def mark_delivered(self, obligation_id: str) -> None:
        self._update(obligation_id, "delivered")

    def mark_failed(self, obligation_id: str, error: str = "") -> None:
        self._update(obligation_id, "failed", error)

    def release_runtime_claim(self, obligation_id: str, error: str = "") -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                """UPDATE delivery_obligations
                   SET state='failed', attempts=CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END,
                       updated_at=?, last_error=?
                   WHERE obligation_id=? AND state='attempting'
                     AND owner_pid IS ? AND owner_started_at IS ?""",
                (self.clock(), error[:500] if error else None, obligation_id, self.owner[0], self.owner[1]),
            )
            return bool(cursor.rowcount)

    def _claimed(
        self,
        row: dict[str, Any],
        *,
        needs_marker: bool,
        marker: Optional[str],
        flood: bool = False,
        runtime: bool = False,
        adopted: bool = False,
    ) -> dict[str, Any]:
        claimed = {
            "obligation_id": row["obligation_id"],
            "session_key": row["session_key"],
            "platform": row["platform"],
            "chat_id": row["chat_id"],
            "content": row["content"],
            "profile": row["adapter_profile"] or "default",
            "attempts": int(row["attempts"] or 0),
            "needs_marker": needs_marker,
        }
        if needs_marker and marker:
            claimed["marker"] = marker
        if runtime:
            claimed["runtime_recovery"] = True
        if adopted:
            claimed["adopted"] = True
            claimed["not_before"] = flood_not_before(row["updated_at"], row["last_error"])
        return claimed

    def sweep_recoverable(
        self,
        now: Optional[float] = None,
        *,
        deliverable_platforms: Optional[set[str]] = None,
        deliverable_targets: Optional[set[tuple[str, str]]] = None,
        alive: Optional[Callable[[Any, Any], bool]] = None,
    ) -> list[dict[str, Any]]:
        now = self.clock() if now is None else now
        owner_probe = alive or self.alive
        claimed: list[dict[str, Any]] = []
        with self._tx() as conn:
            rows = conn.execute(
                """SELECT * FROM delivery_obligations
                   WHERE state IN ('pending', 'attempting', 'failed')"""
            ).fetchall()
            for raw in rows:
                row = dict(zip(self._columns(), raw))
                if owner_probe(row["owner_pid"], row["owner_started_at"]):
                    continue
                if int(row["attempts"] or 0) >= MAX_ATTEMPTS or (now - float(row["created_at"])) > STALE_AFTER_SECONDS:
                    conn.execute(
                        "UPDATE delivery_obligations SET state='abandoned', updated_at=? WHERE obligation_id=?",
                        (now, row["obligation_id"]),
                    )
                    continue
                if deliverable_platforms is not None and row["platform"] not in deliverable_platforms:
                    continue
                if deliverable_targets is not None and (row["platform"], row["adapter_profile"]) not in deliverable_targets:
                    continue
                flood = row["state"] == "failed" and is_flood_error(row["last_error"])
                if flood and now < flood_not_before(row["updated_at"], row["last_error"]):
                    conn.execute(
                        """UPDATE delivery_obligations SET owner_pid=?, owner_started_at=?,
                           adapter_profile=COALESCE(adapter_profile, 'default')
                           WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                        (self.owner[0], self.owner[1], row["obligation_id"], row["owner_pid"], row["owner_pid"]),
                    )
                    claimed.append(self._claimed(row, needs_marker=False, marker=None, flood=True, adopted=True))
                    continue
                cursor = conn.execute(
                    """UPDATE delivery_obligations
                       SET owner_pid=?, owner_started_at=?, attempts=attempts+1, updated_at=?,
                           adapter_profile=COALESCE(adapter_profile, 'default'), state='attempting',
                           last_error=CASE WHEN ? THEN NULL ELSE last_error END
                       WHERE obligation_id=? AND (owner_pid IS ? OR owner_pid=?)""",
                    (
                        self.owner[0], self.owner[1], now, 1 if flood else 0,
                        row["obligation_id"], row["owner_pid"], row["owner_pid"],
                    ),
                )
                if cursor.rowcount:
                    marker = FLOOD_MARKER if flood else RECOVERED_MARKER
                    needs_marker = row["state"] != "pending" or int(row["attempts"] or 0) > 0
                    claimed.append(
                        self._claimed(row, needs_marker=needs_marker, marker=marker, flood=flood)
                    )
        return claimed

    def sweep_failed_for_runtime(self, platform: str, *, now: Optional[float] = None, profile: Optional[str] = None) -> list[dict[str, Any]]:
        now = self.clock() if now is None else now
        expected = "default" if not profile or profile == "default" else str(profile)
        claimed: list[dict[str, Any]] = []
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM delivery_obligations WHERE state='failed' AND platform=?", (platform,)
            ).fetchall()
            for raw in rows:
                row = dict(zip(self._columns(), raw))
                if row["adapter_profile"] != expected or row["owner_pid"] != self.owner[0] or row["owner_started_at"] != self.owner[1]:
                    continue
                due = retry_not_before(row["updated_at"], row["last_error"], row["attempts"])
                if due is None:
                    continue
                if int(row["attempts"] or 0) >= MAX_ATTEMPTS or (now - float(row["created_at"])) > STALE_AFTER_SECONDS:
                    conn.execute(
                        """UPDATE delivery_obligations SET state='abandoned', updated_at=?
                           WHERE obligation_id=? AND state='failed' AND owner_pid IS ? AND owner_started_at IS ?""",
                        (now, row["obligation_id"], self.owner[0], self.owner[1]),
                    )
                    continue
                if now < due:
                    continue
                cursor = conn.execute(
                    """UPDATE delivery_obligations SET state='attempting', attempts=attempts+1,
                       updated_at=?, last_error=NULL
                       WHERE obligation_id=? AND state='failed' AND owner_pid IS ? AND owner_started_at IS ?""",
                    (now, row["obligation_id"], self.owner[0], self.owner[1]),
                )
                if cursor.rowcount:
                    flood = is_flood_error(row["last_error"])
                    claimed.append(
                        self._claimed(
                            row,
                            needs_marker=True,
                            marker=FLOOD_MARKER if flood else RECONNECTED_MARKER,
                            flood=flood,
                            runtime=True,
                        )
                    )
        return claimed

    def pending_retries(self, *, now: Optional[float] = None) -> list[dict[str, Any]]:
        now = self.clock() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                """SELECT platform, adapter_profile, updated_at, last_error, attempts, created_at
                   FROM delivery_obligations
                   WHERE state='failed' AND owner_pid IS ? AND owner_started_at IS ?""",
                (self.owner[0], self.owner[1]),
            ).fetchall()
        earliest: dict[tuple[str, str], float] = {}
        for platform, profile, updated_at, last_error, attempts, created_at in rows:
            if is_reconnect_only(last_error):
                continue
            due = retry_not_before(updated_at, last_error, attempts)
            if due is None or int(attempts or 0) >= MAX_ATTEMPTS or (now - float(created_at)) > STALE_AFTER_SECONDS:
                continue
            key = (platform, profile or "default")
            if key not in earliest or due < earliest[key]:
                earliest[key] = due
        return [
            {"platform": platform, "profile": profile, "not_before": due}
            for (platform, profile), due in sorted(earliest.items())
        ]

    @staticmethod
    def _prune(conn: sqlite3.Connection, now: float) -> None:
        conn.execute(
            "DELETE FROM delivery_obligations WHERE state IN ('delivered', 'abandoned') AND updated_at < ?",
            (now - RETENTION_SECONDS,),
        )
        total = conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0]
        if total > MAX_ROWS:
            conn.execute(
                """DELETE FROM delivery_obligations WHERE obligation_id IN (
                     SELECT obligation_id FROM delivery_obligations
                     ORDER BY CASE state WHEN 'delivered' THEN 0 WHEN 'abandoned' THEN 1 ELSE 2 END,
                              updated_at ASC LIMIT ?)""",
                (total - MAX_ROWS,),
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def ledger_enabled(config: Optional[dict[str, Any]] = None) -> bool:
    config = config or {}
    value = (config.get("gateway") or {}).get("delivery_ledger", True)
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "off"}
    return bool(value)
