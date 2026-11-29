"""Планировщик: с 2026-10-15 (B36 снят) новые jobs разрешены; реестр — перечень встроенных."""

from dontdo.guards.scheduler import ALLOWED_JOBS, DEFAULT_DISABLED_JOBS, validate_job_name


def test_any_job_name_is_allowed() -> None:
    for name in ("verify_cron", "exclude_fake_models", "first_research", "model_verification", "telegram_digest", "lolz_collect", "", "Backup"):
        validate_job_name(name)


def test_registry_lists_the_builtin_jobs_including_model_verification() -> None:
    assert {"backup", "restore_test", "source_sweep", "feeds_sweep"} <= ALLOWED_JOBS
    assert {"model_verification", "verify_cron", "telegram_digest", "lolz_collect"} <= ALLOWED_JOBS
    assert DEFAULT_DISABLED_JOBS <= ALLOWED_JOBS


def test_default_disabled_jobs_are_operational_only() -> None:
    # выключенные по умолчанию — настройка включения из панели, а не запрет
    assert DEFAULT_DISABLED_JOBS == frozenset(
        {
            "balance_snapshot",
            "feeds_sweep",
            "swarm_daily",
            "weekly_review",
            "findings_followup",
            "proxy_probe",
            "competitor_angle",
        }
    )
