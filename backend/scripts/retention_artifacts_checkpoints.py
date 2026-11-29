#!/usr/bin/env python3
"""Retention артефактов и чекпоинтов (P42).

Артефакты: удаляются только те, что старше срока и ни на что не ссылаются
(pins/favorites, artifact_tasks, protected_files, file_versions, file_write_intents,
derived_from, agent_checkpoints). Классификация `secret` и `quarantined` не удаляются.
Файл blob'а удаляется после строки БД; строка удаляется первой, чтобы не оставить
ссылку на отсутствующий файл.

Чекпоинты (`agent_checkpoints`) — append-only (dontdo/guards/append_only.py;
метка в коде — B21, в каноническом ЗАПРЕТЫ.md тот же запрет — B23): DELETE
запрещён триггером для всех ролей. Скрипт только считает их и честно сообщает,
что для удаления нужно решение владельца и изменение границы; флаг
--delete-checkpoints всегда отказывает.

По умолчанию — dry-run. Запись требует --apply. Роль — `swarmdeck_retention`
(DSN из файла 600); для DELETE на artifacts нужен грант из migrations/0070.

Примеры:
    python3 scripts/retention_artifacts_checkpoints.py --dsn-file /path/retention.dsn \
        --storage-root /srv/swarmdeck/data/artifacts --days 30 --max-gb 20
    python3 scripts/retention_artifacts_checkpoints.py --dsn-file ... --days 30 --apply
"""

from __future__ import annotations

import argparse
import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:  # psycopg нужен только при запуске, не при --help
    import psycopg
except ImportError:  # pragma: no cover - среда без зависимостей
    psycopg = None  # type: ignore[assignment]


DEFAULT_DAYS = 30
DEFAULT_MIN_AGE_HOURS = 24
DEFAULT_MAX_GB = 20.0
DEFAULT_BATCH = 500

# Минимум прав, без которого SELECT-часть скрипта не работает. Совпадает с
# migrations/0070_artifacts_retention.py; DELETE на artifacts нужен только --apply.
REQUIRED_SELECT_TABLES = (
    "artifacts",
    "artifact_pins",
    "protected_files",
    "file_versions",
    "file_write_intents",
    "evidence",
    "session_runs",
    "source_items",
)
REQUIRED_SELECT_COLUMNS = (
    ("artifact_tasks", "artifact_id"),
    ("agent_checkpoints", "created_at"),
    ("agent_checkpoints", "summary_artifact_id"),
    ("agent_checkpoints", "message_artifact_ids"),
    ("external_operations", "result_artifact_id"),
    ("journal_entries", "payload_artifact_id"),
    ("outbox_events", "artifact_ids"),
    ("rollback_points", "manifest_artifact_id"),
    ("task_waits", "checkpoint_artifact_id"),
    ("tasks", "artifact_ids"),
    ("tasks", "input_artifact_ids"),
    ("telegram_media_jobs", "artifact_id"),
    ("telegram_reconciliations", "evidence_artifact_id"),
)


@dataclass(frozen=True)
class Config:
    days: int
    min_age_hours: int
    max_bytes: int
    include_secret: bool
    batch: int
    storage_root: Path
    apply: bool


def _read_dsn(path: Path | None, value: str | None) -> str:
    if value:
        return value
    if path is None:
        raise SystemExit(
            "нужен --dsn-file (600) или --dsn / SWARMDECK_RETENTION_DSN_FILE"
        )
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise SystemExit(f"{path}: нужен обычный файл с правами 600")
    dsn = path.read_text(encoding="utf-8").strip()
    if not dsn:
        raise SystemExit(f"{path}: пуст")
    return dsn


def _normalize_dsn(dsn: str) -> str:
    # config.py хранит asyncpg-URL; psycopg понимает тот же URL без "+asyncpg".
    return dsn.replace("postgresql+asyncpg://", "postgresql://", 1)


def _ref_filter(alias: str = "a") -> str:
    """Условия «артефакт ни на что не ссылается». Дублируются в DELETE (защита от гонки)."""
    a = alias
    return f"""
      AND NOT EXISTS (SELECT 1 FROM artifact_pins p WHERE p.artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM artifact_tasks t WHERE t.artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM protected_files f WHERE f.current_artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM file_versions v WHERE v.artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM file_write_intents w WHERE w.content_artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM artifacts d WHERE d.derived_from = {a}.artifact_id)
      AND NOT EXISTS (
          SELECT 1 FROM agent_checkpoints k
          WHERE k.summary_artifact_id = {a}.artifact_id
             OR {a}.artifact_id = ANY (k.message_artifact_ids)
      )
      AND NOT EXISTS (SELECT 1 FROM evidence e WHERE e.artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM external_operations o WHERE o.result_artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM journal_entries j WHERE j.payload_artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM outbox_events ob WHERE {a}.artifact_id = ANY (ob.artifact_ids))
      AND NOT EXISTS (SELECT 1 FROM rollback_points rp WHERE rp.manifest_artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM session_runs sr WHERE sr.transcript_artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM source_items si WHERE si.artifact_id = {a}.artifact_id)
      AND NOT EXISTS (SELECT 1 FROM task_waits tw WHERE tw.checkpoint_artifact_id = {a}.artifact_id)
      AND NOT EXISTS (
          SELECT 1 FROM tasks tk
          WHERE {a}.artifact_id = ANY (tk.artifact_ids)
             OR {a}.artifact_id = ANY (tk.input_artifact_ids)
      )
      AND NOT EXISTS (SELECT 1 FROM telegram_media_jobs tm WHERE tm.artifact_id = {a}.artifact_id)
      AND NOT EXISTS (
          SELECT 1 FROM telegram_reconciliations tr
          WHERE tr.evidence_artifact_id = {a}.artifact_id
      )"""


def _eligible_cte(include_secret: bool) -> str:
    secret_filter = "" if include_secret else "AND a.classification <> 'secret'"
    return f"""
eligible AS (
    SELECT a.artifact_id, a.bytes, a.created_at, a.storage_key, a.classification, a.state
    FROM artifacts a
    WHERE a.state IN ('staged', 'available')
      {secret_filter}
      {_ref_filter("a")}
      AND a.created_at < now() - make_interval(hours => %(min_age_hours)s)
)"""


def _stats(conn: Any, cfg: Config) -> dict[str, Any]:
    include_secret = cfg.include_secret
    secret_filter = "" if include_secret else "AND classification <> 'secret'"
    total_row = conn.execute(
        f"SELECT count(*), COALESCE(sum(bytes), 0) FROM artifacts "
        f"WHERE state <> 'deleted' {secret_filter}"
    ).fetchone()
    total_count, total_bytes = int(total_row[0]), int(total_row[1])

    cte = _eligible_cte(include_secret)
    age_row = conn.execute(
        f"WITH {cte} SELECT count(*), COALESCE(sum(bytes), 0) "
        "FROM eligible WHERE created_at < now() - make_interval(days => %(days)s)",
        {"min_age_hours": cfg.min_age_hours, "days": cfg.days},
    ).fetchone()
    cap_row = conn.execute(
        f"WITH {cte} SELECT count(*), COALESCE(sum(bytes), 0), min(created_at), max(created_at) "
        "FROM eligible",
        {"min_age_hours": cfg.min_age_hours},
    ).fetchone()
    return {
        "total_artifacts": total_count,
        "total_bytes": total_bytes,
        "age_eligible": {"count": int(age_row[0]), "bytes": int(age_row[1])},
        "reference_free_eligible": {
            "count": int(cap_row[0]),
            "bytes": int(cap_row[1]),
            "oldest": cap_row[2].isoformat() if cap_row[2] else None,
            "newest": cap_row[3].isoformat() if cap_row[3] else None,
        },
    }


def _missing_grants(conn: Any, apply: bool) -> list[str]:
    """Проверяет права до чтения данных: понятная ошибка вместо permission denied."""
    missing: list[str] = []
    for table in REQUIRED_SELECT_TABLES:
        ok = conn.execute(
            "SELECT has_table_privilege(current_user, %s, 'SELECT')", (table,)
        ).fetchone()[0]
        if not ok:
            missing.append(f"SELECT ON {table}")
    for table, column in REQUIRED_SELECT_COLUMNS:
        ok = conn.execute(
            "SELECT has_column_privilege(current_user, %s, %s, 'SELECT')",
            (table, column),
        ).fetchone()[0]
        if not ok:
            missing.append(f"SELECT ({column}) ON {table}")
    if apply and not conn.execute(
        "SELECT has_table_privilege(current_user, 'artifacts', 'DELETE')"
    ).fetchone()[0]:
        missing.append("DELETE ON artifacts")
    return missing


def _checkpoints(conn: Any, days: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT count(*), "
        "COALESCE(sum(pg_column_size(c.summary_artifact_id)), 0) "
        "+ COALESCE(sum(pg_column_size(c.message_artifact_ids)), 0), "
        "count(*) FILTER (WHERE c.created_at < now() - make_interval(days => %(days)s)), "
        "min(c.created_at), max(c.created_at) "
        "FROM agent_checkpoints c",
        {"days": days},
    ).fetchone()
    trigger = conn.execute(
        "SELECT 1 FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'agent_checkpoints' "
        "AND NOT t.tgisinternal AND pg_get_triggerdef(t.oid) ILIKE '%DELETE%' LIMIT 1"
    ).fetchone()
    return {
        "total": int(row[0]),
        "bytes": int(row[1]),
        "older_than_days": int(row[2]),
        "oldest": row[3].isoformat() if row[3] else None,
        "newest": row[4].isoformat() if row[4] else None,
        "append_only_delete_trigger": trigger is not None,
        "policy": (
            "не удаляются: agent_checkpoints входит в dontdo APPEND_ONLY_TABLES (B21; "
            "в каноническом ЗАПРЕТЫ.md — B23); удаление требует решения владельца и "
            "изменения границы, а не тихого DELETE"
        ),
    }


def _delete_batch(conn: Any, cfg: Config) -> list[tuple[Any, str, int]]:
    cte = _eligible_cte(cfg.include_secret)
    query = f"""
WITH {cte},
age_pick AS (
    SELECT artifact_id FROM eligible
    WHERE created_at < now() - make_interval(days => %(days)s)
    ORDER BY created_at, artifact_id
    LIMIT %(limit)s
),
pick AS (
    SELECT artifact_id FROM age_pick
    UNION
    SELECT artifact_id FROM (
        SELECT artifact_id FROM eligible
        WHERE %(max_bytes)s > 0
          AND (SELECT COALESCE(sum(bytes), 0) FROM artifacts WHERE state <> 'deleted') > %(max_bytes)s
        ORDER BY created_at, artifact_id
        LIMIT %(limit)s
    ) oldest_when_over_cap
),
candidates AS (SELECT artifact_id FROM pick LIMIT %(limit)s)
DELETE FROM artifacts a
USING candidates c
WHERE a.artifact_id = c.artifact_id
  {_ref_filter("a")}
RETURNING a.artifact_id, a.storage_key, a.bytes
"""
    params = {
        "min_age_hours": cfg.min_age_hours,
        "days": cfg.days,
        "max_bytes": cfg.max_bytes,
        "limit": cfg.batch,
    }
    rows = conn.execute(query, params).fetchall()
    return [(row[0], str(row[1]), int(row[2])) for row in rows]


def _unlink_blob(root: Path, storage_key: str) -> tuple[bool, str | None]:
    """Удаляет только обычный файл внутри root; символические ссылки и выход за root запрещены."""
    try:
        raw = root / storage_key
        parent = raw.parent.resolve(strict=False)
        if parent != root and root not in parent.parents:
            return False, "путь вне storage-root"
        info = raw.lstat()  # не идём по символической ссылке
        if not stat.S_ISREG(info.st_mode):
            return False, "не обычный файл"
        raw.unlink()
        return True, None
    except FileNotFoundError:
        return False, "файл уже отсутствует"
    except OSError as exc:
        return False, exc.__class__.__name__


def _prune_empty_dirs(root: Path, storage_key: str) -> None:
    directory = (root / storage_key).parent
    while directory != root and root in directory.parents:
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def run(cfg: Config, dsn: str) -> tuple[int, dict[str, Any]]:
    if psycopg is None:
        raise SystemExit("нет psycopg; запустите интерпретатором из venv проекта (backend/.venv/bin/python)")
    result: dict[str, Any] = {
        "mode": "apply" if cfg.apply else "dry-run",
        "days": cfg.days,
        "min_age_hours": cfg.min_age_hours,
        "max_bytes": cfg.max_bytes,
        "include_secret": cfg.include_secret,
        "storage_root": str(cfg.storage_root),
        "started_at": datetime.now(UTC).isoformat(),
    }
    with psycopg.connect(_normalize_dsn(dsn), connect_timeout=10) as conn:
        conn.autocommit = False
        role, can_delete = conn.execute(
            "SELECT current_user, has_table_privilege(current_user, 'artifacts', 'DELETE')"
        ).fetchone()
        result["role"] = role
        result["can_delete_artifacts"] = bool(can_delete)
        missing = _missing_grants(conn, cfg.apply)
        result["missing_grants"] = missing
        if missing:
            result["error"] = (
                "не хватает прав; примените migrations/0070_artifacts_retention.py "
                "(GRANT SELECT на колонки-ссылки и GRANT DELETE ON artifacts) "
                "и перегенерируйте backend/swarmdeck/db/grants/retention.py"
            )
            conn.rollback()
            return 3, result

        result["artifacts"] = _stats(conn, cfg)
        result["checkpoints"] = _checkpoints(conn, cfg.days)
        conn.rollback()

        if not cfg.apply:
            result["deleted"] = {
                "count": 0,
                "bytes": 0,
                "files_removed": 0,
                "file_errors": [],
            }
            return 0, result

        deleted = 0
        deleted_bytes = 0
        removed = 0
        file_errors: list[dict[str, str]] = []
        batches = 0
        while batches < 1000:
            batches += 1
            try:
                rows = _delete_batch(conn, cfg)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            if not rows:
                break
            deleted += len(rows)
            deleted_bytes += sum(row[2] for row in rows)
            for artifact_id, storage_key, _ in rows:
                ok, error = _unlink_blob(cfg.storage_root, storage_key)
                if ok:
                    removed += 1
                    _prune_empty_dirs(cfg.storage_root, storage_key)
                else:
                    file_errors.append(
                        {"artifact_id": str(artifact_id), "error": error or "?"}
                    )
            if len(rows) < cfg.batch:
                break
        result["deleted"] = {
            "count": deleted,
            "bytes": deleted_bytes,
            "files_removed": removed,
            "file_errors": file_errors,
            "batches": batches,
        }
        result["finished_at"] = datetime.now(UTC).isoformat()
        return 0, result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--dsn-file",
        type=Path,
        default=Path(os.environ["SWARMDECK_RETENTION_DSN_FILE"])
        if os.environ.get("SWARMDECK_RETENTION_DSN_FILE")
        else None,
        help="файл 600 с DSN роли retention",
    )
    parser.add_argument("--dsn", help="DSN строкой (не печатается); лучше --dsn-file")
    parser.add_argument(
        "--storage-root",
        type=Path,
        default=Path(os.environ["SWARMDECK_ARTIFACT_DIR"])
        if os.environ.get("SWARMDECK_ARTIFACT_DIR")
        else None,
        help="корень файлов артефактов (SWARMDECK_ARTIFACT_DIR)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=f"срок хранения артефактов, дней (по умолчанию {DEFAULT_DAYS})",
    )
    parser.add_argument(
        "--min-age-hours",
        type=int,
        default=DEFAULT_MIN_AGE_HOURS,
        help="моложе этого не удалять даже при превышении --max-gb",
    )
    parser.add_argument(
        "--max-gb",
        type=float,
        default=DEFAULT_MAX_GB,
        help="мягкий потолок объёма артефактов, ГБ; 0 — без потолка",
    )
    parser.add_argument(
        "--include-secret",
        action="store_true",
        help="разрешить удаление старых неиспользуемых secret-артефактов (по умолчанию нет)",
    )
    parser.add_argument("--batch", type=int, default=DEFAULT_BATCH)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="выполнить удаление (по умолчанию только отчёт)",
    )
    parser.add_argument(
        "--delete-checkpoints",
        action="store_true",
        help="не поддерживается: append-only (B21/B23); всегда отказ",
    )
    parser.add_argument(
        "--report-file", type=Path, help="куда дополнительно записать JSON-отчёт"
    )
    args = parser.parse_args(argv)

    if args.days < 0 or args.min_age_hours < 0 or args.max_gb < 0 or args.batch < 1:
        parser.error("days/min-age-hours/max-gb должны быть >= 0, batch >= 1")
    if args.storage_root is None:
        parser.error("нужен --storage-root или SWARMDECK_ARTIFACT_DIR")
    if args.delete_checkpoints:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "agent_checkpoints append-only (B21/B23); удаление не выполняется. Нужно решение владельца и правка dontdo/guards/append_only.py",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 3

    cfg = Config(
        days=args.days,
        min_age_hours=args.min_age_hours,
        max_bytes=int(args.max_gb * 1024**3),
        include_secret=args.include_secret,
        batch=args.batch,
        storage_root=args.storage_root.resolve(),
        apply=args.apply,
    )
    code, result = run(cfg, _read_dsn(args.dsn_file, args.dsn))
    if args.report_file:
        try:
            args.report_file.write_text(
                json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            result["report_file_error"] = f"{exc.__class__.__name__}: {exc}"
            code = 3
    result["ok"] = code == 0
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
