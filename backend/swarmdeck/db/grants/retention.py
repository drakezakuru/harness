"""Права роли — сгенерировано scripts/generate_grants.py из чистой БД после миграций.

Не редактировать вручную: измените миграции и перегенерируйте.
"""

from swarmdeck.db.roles import RETENTION

ROLE = RETENTION

TABLES = {
    "artifact_pins": frozenset({"SELECT"}),
    "artifacts": frozenset({"DELETE", "SELECT"}),
    "command_receipts": frozenset({"DELETE", "SELECT"}),
    "evidence": frozenset({"DELETE", "SELECT"}),
    "feed_counters": frozenset({"SELECT"}),
    "feed_events": frozenset({"DELETE", "SELECT"}),
    "file_versions": frozenset({"SELECT"}),
    "file_write_intents": frozenset({"SELECT"}),
    "finding_evidence": frozenset({"DELETE", "SELECT"}),
    "findings": frozenset({"DELETE", "SELECT"}),
    "login_attempts": frozenset({"DELETE", "SELECT"}),
    "network_readiness": frozenset({"DELETE", "SELECT"}),
    "outbox_deliveries": frozenset({"DELETE", "SELECT"}),
    "outbox_events": frozenset({"DELETE", "SELECT"}),
    "owner_command_registry": frozenset({"DELETE", "SELECT"}),
    "owner_sessions": frozenset({"DELETE", "SELECT"}),
    "protected_files": frozenset({"SELECT"}),
    "session_runs": frozenset({"DELETE", "SELECT"}),
    "source_items": frozenset({"DELETE", "SELECT"}),
    "task_frames": frozenset({"DELETE", "SELECT"}),
}

COLUMNS = {
    ("agent_checkpoints", "SELECT"): frozenset({"created_at", "message_artifact_ids", "summary_artifact_id"}),
    ("artifact_tasks", "SELECT"): frozenset({"artifact_id"}),
    ("external_operations", "SELECT"): frozenset({"result_artifact_id"}),
    ("journal_entries", "SELECT"): frozenset({"payload_artifact_id"}),
    ("rollback_points", "SELECT"): frozenset({"manifest_artifact_id"}),
    ("task_waits", "SELECT"): frozenset({"checkpoint_artifact_id"}),
    ("tasks", "SELECT"): frozenset({"artifact_ids", "input_artifact_ids"}),
    ("telegram_media_jobs", "SELECT"): frozenset({"artifact_id"}),
    ("telegram_reconciliations", "SELECT"): frozenset({"evidence_artifact_id"}),
}

SEQUENCES = {
}
