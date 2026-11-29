"""Планировщик: реестр встроенных jobs.

Канон 2026-10-15 (решение владельца): старый B36 («только согласованные jobs, скрытой
автоматики нет») снят вместе с A9 — автопроверка моделей, автосбор источников, суточные
выжимки и новые jobs разрешены. `ALLOWED_JOBS` остаётся как список встроенных задач для
видимости в панели, а не как запрет; `validate_job_name` ничего не отклоняет.
"""

ALLOWED_JOBS = frozenset(
    {
        "source_sweep",
        "key_expiry_reminder",
        "backup",
        "restore_test",
        "retention",
        "daily_usage_report",
        "usage_rollup",
        "balance_snapshot",
        "feeds_sweep",
        # разрешены решением владельца 2026-10-15 (сняты A9/B31/B36/B38):
        "model_verification",
        "verify_cron",
        "exclude_fake_models",
        "first_research",
        "telegram_digest",
        "lolz_collect",
        "quarantine_sweep",
        "swarm_alerts",
        "jailbreak_scout",
        "swarm_daily",
        "weekly_review",
        "findings_followup",
        "findings_search",
        "waits_followup",
        "findings_workspace_sync",
        "proxy_probe",
        "competitor_angle",
        "roy_requeue",
    }
)
DEFAULT_DISABLED_JOBS = frozenset({"balance_snapshot", "feeds_sweep", "swarm_daily", "weekly_review", "findings_followup", "proxy_probe", "competitor_angle"})  # включаются из панели


def validate_job_name(name: str) -> None:
    """Пропускает любое имя (с 2026-10-15). Реестр выше — перечень встроенных задач, не запрет."""
    return None
