"""backup-keeper: разбор состояния архивов, ведомость, RTO-замер (моки команд).

Реальные systemd/ssh/pg_restore/alembic здесь не запускаются: Probe подменяется консервированным
выводом, функции восстановления — заглушками (живое восстановление проверяет интеграция
tests/integration/test_backup_restore.py, не юнит). Время тоже подменяется."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from swarmdeck.ops.backup import ARCHIVE_PREFIX, PgTarget, VerifyReport
from swarmdeck.services.backup_keeper import (
    ArchiveInfo,
    CmdResult,
    Finding,
    Inventory,
    ProbeOutcome,
    Statement,
    TimerPulse,
    TimerSpec,
    archive_stamp,
    assess_inventory,
    assess_pulse,
    aws_listing_argv,
    compare_counts,
    monthly_restore_check,
    newest_age_seconds,
    parse_archive_listing,
    parse_systemctl_show,
    parse_systemctl_timestamp,
    plan_rotation,
    read_pulse,
    render_statement_markdown,
    rotation_divergences,
    scan_directory,
    statement_from_dict,
    statement_to_dict,
    timer_argv,
    verify_restore,
    weekly_audit,
)
from swarmdeck.wire.errors import SwarmError

NOW = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC)


def _clock() -> datetime:
    return NOW


class FakeProbe:
    """Probe-заглушка: консервированный вывод по первому слову argv (или точному кортежу)."""

    def __init__(self, table: Mapping[object, CmdResult]) -> None:
        self.table = dict(table)
        self.calls: list[tuple[str, ...]] = []
        self.envs: list[Mapping[str, str] | None] = []

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float = 30.0
    ) -> CmdResult:
        self.calls.append(tuple(argv))
        self.envs.append(env)
        for key, result in self.table.items():
            if isinstance(key, str) and key in argv:
                return result
            if key == tuple(argv):
                return result
        return CmdResult(1, "неизвестная команда")


def _archive(name: str, age_hours: float) -> ArchiveInfo:
    return ArchiveInfo(name=name, size_bytes=1024, mtime=NOW - timedelta(hours=age_hours))


def _name(day: int, hour: int) -> str:
    # stamp формата %Y%m%dT%H%M%S%fZ: 8 цифр даты + T + HH + MMSS(0000) + ffffff(000000) + Z
    return f"{ARCHIVE_PREFIX}202610{day:02d}T{hour:02d}0000" "000000Z-abcd1234.tar.gz"


def _systemctl_ok(last: str = "Sat 2026-10-17 11:00:01 UTC") -> CmdResult:
    return CmdResult(
        0,
        f"LoadState=loaded\nActiveState=active\nLastTriggerUSec={last}\n"
        "NextElapseUSecRealtime=Sat 2026-10-17 12:00:01 UTC\n",
    )


# --- имена и листинги архивов ------------------------------------------------------------


def test_archive_stamp_parses_canonical_name():
    stamp = archive_stamp(_name(17, 11))
    assert stamp == datetime(2026, 10, 17, 11, 0, 0, tzinfo=UTC)


def test_archive_stamp_rejects_foreign_names():
    assert archive_stamp("random.tar.gz") is None
    assert archive_stamp(f"{ARCHIVE_PREFIX}not-a-stamp-abcd1234.tar.gz") is None
    assert archive_stamp(f"{ARCHIVE_PREFIX}20261017T11000000Z-abcd1234.tar.gz") is None  # 8 цифр после T


def test_scan_directory_lists_only_regular_archives(tmp_path):
    fresh = tmp_path / _name(17, 11)
    fresh.write_bytes(b"x")
    os.utime(fresh, (NOW.timestamp(), NOW.timestamp()))
    (tmp_path / "notes.txt").write_text("не архив")
    link = tmp_path / f"{ARCHIVE_PREFIX}20261017T10000000Z-abcd1234.tar.gz"
    link.symlink_to(fresh)
    found = scan_directory(tmp_path)
    assert [a.name for a in found] == [_name(17, 11)]
    assert found[0].mtime == NOW


def test_scan_directory_missing_is_oserror(tmp_path):
    with pytest.raises(OSError):
        scan_directory(tmp_path / "нет-такого")


def test_parse_archive_listing_skips_malformed_lines():
    text = (
        f"{_name(17, 11)} 2048 1760713201.5\n"
        "битая строка\n"
        f"{_name(16, 23)} нечисло 1760626800.0\n"
    )
    found = parse_archive_listing(text)
    assert [a.name for a in found] == [_name(17, 11)]  # битые строки пропущены
    assert found[-1].size_bytes == 2048
    assert found[-1].mtime == datetime.fromtimestamp(1760713201.5, UTC)


def test_aws_listing_argv_uses_batch_mode_and_find():
    argv = aws_listing_argv("~/backup-pull/swarmdeck", ssh_host="swarmdeck-aws")
    assert argv[:2] == ("ssh", "-o") and "BatchMode=yes" in argv and "swarmdeck-aws" in argv
    assert "find" in argv and "%f %s %T@\\n" in argv


# --- пульс таймеров ------------------------------------------------------------------------


def test_parse_systemctl_show_reads_key_value_lines():
    props = parse_systemctl_show("LoadState=loaded\nмусор без равно\nActiveState=active\n")
    assert props == {"LoadState": "loaded", "ActiveState": "active"}


def test_parse_systemctl_timestamp_accepts_utc_only():
    assert parse_systemctl_timestamp("Sat 2026-10-17 11:00:01 UTC") == datetime(
        2026, 10, 17, 11, 0, 1, tzinfo=UTC
    )
    assert parse_systemctl_timestamp("n/a") is None
    assert parse_systemctl_timestamp("") is None
    assert parse_systemctl_timestamp("Sat 2026-10-17 11:00:01 MSK") is None  # чужую зону не угадываем


def test_timer_argv_local_and_ssh():
    local = timer_argv(TimerSpec("swarmdeck-backup.timer"))
    assert local[0] == "systemctl" and "ssh" not in local
    remote = timer_argv(TimerSpec("swarmdeck-backup-pull.timer", via_ssh=True), ssh_host="swarmdeck-aws")
    assert remote[0] == "ssh" and "swarmdeck-aws" in remote and "systemctl" in remote


def test_read_pulse_parses_fresh_timer():
    probe = FakeProbe({"systemctl": _systemctl_ok()})
    pulse = read_pulse(TimerSpec("swarmdeck-backup-hourly.timer"), probe, _clock())
    assert pulse.reachable and pulse.load_state == "loaded" and pulse.active_state == "active"
    assert pulse.silence_seconds == pytest.approx(3599.0, abs=2)


def test_read_pulse_marks_unreachable_when_command_fails():
    probe = FakeProbe({"systemctl": CmdResult(None, "запуск не удался: OSError")})
    pulse = read_pulse(TimerSpec("swarmdeck-backup-hourly.timer"), probe, _clock())
    assert not pulse.reachable
    assert "OSError" in pulse.detail


def test_assess_pulse_passes_fresh_active_timer():
    spec = TimerSpec("swarmdeck-backup-hourly.timer", expected_interval_seconds=3600.0)
    pulse = TimerPulse(
        unit=spec.unit, via_ssh=False, reachable=True, load_state="loaded",
        active_state="active", last_trigger=NOW - timedelta(minutes=30), silence_seconds=1800.0,
    )
    assert assess_pulse(spec, pulse) == ()


def test_assess_pulse_flags_silence_inactive_missing_and_never_ran():
    spec = TimerSpec("swarmdeck-backup.timer", expected_interval_seconds=86400.0)
    silent = TimerPulse(
        unit=spec.unit, via_ssh=False, reachable=True, load_state="loaded",
        active_state="active", last_trigger=NOW - timedelta(hours=40),
        silence_seconds=40 * 3600.0,
    )
    kinds = [f.kind for f in assess_pulse(spec, silent)]
    assert kinds == ["timer_silent"]
    inactive = TimerPulse(unit=spec.unit, via_ssh=False, reachable=True, load_state="loaded",
                          active_state="inactive", last_trigger=NOW, silence_seconds=0.0)
    assert [f.kind for f in assess_pulse(spec, inactive)] == ["timer_inactive"]
    missing = TimerPulse(unit=spec.unit, via_ssh=False, reachable=True, load_state="not-found",
                         active_state="inactive")
    # unit не загружен → active_state неинформативен, сообщается только missing + never_ran
    assert [f.kind for f in assess_pulse(spec, missing)] == ["timer_missing", "timer_never_ran"]
    unreachable = TimerPulse(unit=spec.unit, via_ssh=True, reachable=False, detail="timeout")
    assert [f.kind for f in assess_pulse(spec, unreachable)] == ["probe_unavailable"]


# --- состояние архивов (RPO) ----------------------------------------------------------------


def test_assess_inventory_fresh_is_quiet():
    inventory = Inventory("vps", (_archive(_name(17, 11), 1.0),))
    assert assess_inventory(inventory, _clock()) == ()
    assert newest_age_seconds(inventory, _clock()) == pytest.approx(3600.0)


def test_assess_inventory_flags_stale_and_missing():
    stale = Inventory("vps", (_archive(_name(16, 9), 27.0),))
    (finding,) = assess_inventory(stale, _clock())
    assert finding.kind == "backup_stale" and finding.route == "conductor"
    (missing,) = assess_inventory(Inventory("vps"), _clock())
    assert missing.kind == "backup_missing"


def test_assess_inventory_errors_distinguish_vps_and_aws():
    (vps,) = assess_inventory(Inventory("vps", error="каталог не читается"), _clock())
    assert vps.kind == "inventory_unavailable"
    (aws,) = assess_inventory(Inventory("aws", error="канал не настроен"), _clock())
    assert aws.kind == "probe_unavailable"


# --- ротация: решённая схема ПД-6 -------------------------------------------------------------


def test_plan_rotation_keeps_24h_and_last_of_each_day():
    archives = [
        _archive(_name(17, 11), 1),    # в пределах 24ч
        _archive(_name(17, 5), 7),     # в пределах 24ч
        _archive(_name(16, 23), 13),   # в пределах 24ч (16-е 23:00, cutoff — 16-е 12:00)
        _archive(_name(16, 2), 34),    # старше 24ч (16-е 02:00), не последний за 16-е
        _archive(_name(16, 10), 26),   # старше 24ч (16-е 10:00) — последний за 16-е
        _archive(_name(15, 8), 52),    # старше 24ч, последний за 15-е
    ]
    plan = plan_rotation(archives, _clock())
    assert _name(16, 2) in plan.drop
    assert _name(16, 10) in plan.keep
    assert _name(15, 8) in plan.keep
    assert all(_name(17, h) in plan.keep for h in (5, 11)) and _name(16, 23) in plan.keep
    assert len(plan.keep) + len(plan.drop) == len(archives)


def test_plan_rotation_boundary_exactly_24h_stays():
    edge = _archive(_name(16, 12), 24.0)  # ровно cutoff: моложе окна — остаётся часовой
    plan = plan_rotation([edge], _clock())
    assert plan.keep == (edge.name,) and plan.drop == ()


def test_rotation_divergences_flag_short_window_and_missing_consolidation():
    # факт на VPS по документу: 7 новейших часовых — окно ~7ч < решённых 24ч
    weekless = Inventory("vps", tuple(_archive(_name(17, h), 12 - h) for h in range(5, 12)))
    kinds = [f.kind for f in rotation_divergences(weekless, _clock())]
    assert "rotation_window_short" in kinds
    assert "last_of_day_not_applied" not in kinds  # старше 24ч копий нет — консолидировать нечего
    old_day = Inventory(
        "aws",
        (_archive(_name(15, 3), 57), _archive(_name(15, 9), 51), _archive(_name(17, 11), 1)),
    )
    kinds = [f.kind for f in rotation_divergences(old_day, _clock())]
    assert "last_of_day_not_applied" in kinds


def test_rotation_divergences_quiet_when_scheme_applied():
    applied = Inventory(
        "vps",
        tuple([_archive(_name(17, h), 12 - h) for h in range(12)] + [_archive(_name(16, 23), 13), _archive(_name(15, 23), 37)]),
    )
    # окно >= 24ч (есть копия 37-часовой давности) и по одной копии на старые сутки
    assert rotation_divergences(applied, _clock()) == ()


# --- сверка чисел строк ------------------------------------------------------------------------


def test_compare_counts_flags_mismatch_and_extra_tables():
    mismatches = compare_counts({"tasks": 3, "feeds": 1}, {"tasks": 2, "feeds": 1, "jobs": 5})
    assert mismatches == ("tasks: в архиве 3, после восстановления 2", "jobs: есть после восстановления, но не записана в архиве")


def test_compare_counts_skips_quarantine_tables():
    assert compare_counts({"task_holds": 0}, {"task_holds": 7}) == ()


# --- проверка восстановления (RTO-замер, всё подменено) ------------------------------------------


class _FakeClock:
    """monotonic с шагом: каждый вызов += step — фазы получают ненулевую длительность."""

    def __init__(self, step: float = 5.0) -> None:
        self.value = 1000.0
        self.step = step

    def __call__(self) -> float:
        self.value += self.step
        return self.value


def _verify_ok(path: Path) -> VerifyReport:
    return VerifyReport(True, (), None)


def _verify_bad(path: Path) -> VerifyReport:
    return VerifyReport(False, ("хэш не сошёлся",), None)


def _restore_ok(archive: Path, *, admin: PgTarget, new_db: str, artifact_root: Path):
    return object()


_ADMIN = PgTarget.from_conninfo("host=/nonexistent dbname=postgres")


def _keeper_kwargs(**overrides):
    kwargs = {
        "verify": _verify_ok,
        "restore": _restore_ok,
        "expected_counts": lambda path: {"tasks": 3, "feeds": 1},
        "actual_counts": lambda target: {"tasks": 3, "feeds": 1},
        "db_exists": lambda admin, name: False,
        "drop_db": lambda admin, name: None,
        "monotonic": _FakeClock(),
    }
    kwargs.update(overrides)
    return kwargs


def test_verify_restore_full_success_measures_rto(tmp_path):
    probe = FakeProbe({"alembic": CmdResult(0, "INFO  [alembic] OK")})
    drops: list[str] = []
    kwargs = _keeper_kwargs(drop_db=lambda admin, name: drops.append(name))
    report = verify_restore(tmp_path / _name(17, 11), admin=_ADMIN, probe=probe, **kwargs)
    assert report.ok and report.rto_seconds > 0
    assert [(p.name, p.status) for p in report.phases] == [
        ("verify", "ok"), ("restore", "ok"), ("smoke_db", "ok"), ("migrations", "ok"), ("backend", "skipped"),
    ]
    assert drops and drops[0].startswith("swd_keeper_")  # временная БД убрана за собой
    # DSN временной БД передан миграциям только через env, не через argv
    alembic_call = next(i for i, call in enumerate(probe.calls) if "alembic" in call)
    assert "SWARMDECK_MIGRATION_DSN" in (probe.envs[alembic_call] or {})
    assert all("dsn" not in arg for arg in probe.calls[alembic_call])


def test_verify_restore_stops_at_invalid_archive(tmp_path):
    dropped: list[str] = []
    report = verify_restore(
        tmp_path / _name(17, 11),
        admin=_ADMIN,
        probe=FakeProbe({}),
        **_keeper_kwargs(verify=_verify_bad, drop_db=lambda admin, name: dropped.append(name)),
    )
    assert not report.ok and report.note == "архив не прошёл проверку"
    assert [p.name for p in report.phases] == ["verify"] and dropped == []


def test_verify_restore_counts_mismatch_is_failure(tmp_path):
    report = verify_restore(
        tmp_path / _name(17, 11),
        admin=_ADMIN,
        probe=FakeProbe({"alembic": CmdResult(0, "ok")}),
        **_keeper_kwargs(actual_counts=lambda target: {"tasks": 99, "feeds": 1}),
    )
    assert not report.ok and report.mismatches and "tasks" in report.mismatches[0]
    assert [p.name for p in report.phases] == ["verify", "restore", "smoke_db"]


def test_verify_restore_migrations_failure_stops_before_backend(tmp_path):
    calls: list[str] = []

    def backend(target) -> ProbeOutcome:
        calls.append("backend")
        return ProbeOutcome(True)

    probe = FakeProbe({"alembic": CmdResult(1, "alembic.util.exc.CommandError: boom")})
    report = verify_restore(
        tmp_path / _name(17, 11), admin=_ADMIN, probe=probe, backend_probe=backend, **_keeper_kwargs()
    )
    assert not report.ok and report.note == "миграции не накатились"
    assert [(p.name, p.status) for p in report.phases][-1] == ("migrations", "failed")
    assert calls == []  # до бэкенда не дошли


def test_verify_restore_backend_probe_failure(tmp_path):
    report = verify_restore(
        tmp_path / _name(17, 11),
        admin=_ADMIN,
        probe=FakeProbe({"alembic": CmdResult(0, "ok")}),
        backend_probe=lambda target: ProbeOutcome(False, "HTTP 503"),
        **_keeper_kwargs(),
    )
    assert not report.ok and report.note == "бэкенд не отвечает"
    assert report.phases[-1].name == "backend" and report.phases[-1].status == "failed"


def test_verify_restore_without_migrations_and_without_probe(tmp_path):
    report = verify_restore(
        tmp_path / _name(17, 11), admin=_ADMIN, probe=FakeProbe({}), run_migrations=False, **_keeper_kwargs()
    )
    assert report.ok
    assert [p.name for p in report.phases] == ["verify", "restore", "smoke_db", "backend"]


# --- еженедельный аудит -------------------------------------------------------------------------


def _weekly_setup(tmp_path, *, age_hours: float = 0.5) -> Path:
    directory = tmp_path / "backups"
    directory.mkdir()
    for hour in range(3):
        path = directory / _name(17, 11 - hour)
        path.write_bytes(b"x")
        moment = NOW - timedelta(hours=age_hours + hour)
        os.utime(path, (moment.timestamp(), moment.timestamp()))
    return directory


def test_weekly_audit_green_when_timers_and_copies_are_fresh(tmp_path):
    aws_listing = f"{_name(17, 11)} 2048 {NOW.timestamp() - 1800}\n"
    probe = FakeProbe({"systemctl": _systemctl_ok(), "find": CmdResult(0, aws_listing)})
    statement = weekly_audit(
        probe=probe, vps_directory=_weekly_setup(tmp_path), aws_host="swarmdeck-aws", now=_clock
    )
    assert statement.kind == "weekly" and statement.verdict == "green"
    assert any("swarmdeck-backup-hourly.timer" in line for line in statement.checked)
    assert any(line.startswith("архивы aws: 1 шт") for line in statement.checked)
    assert statement.extras["rotation"]["decided"].startswith("часовые копии живут 24ч")
    # ssh-пульс pull-таймера и листинг ушли на заданный хост
    assert any("swarmdeck-aws" in call for call in probe.calls)


def test_weekly_audit_marks_rotation_divergence_but_stays_informational(tmp_path):
    # 3 часовых копии за 3 часа: окно короче решённых 24ч — находка deployer'у, не красная
    probe = FakeProbe({"systemctl": _systemctl_ok()})
    statement = weekly_audit(probe=probe, vps_directory=_weekly_setup(tmp_path), now=_clock)
    kinds = [f.kind for f in statement.findings]
    assert "rotation_window_short" in kinds
    assert statement.verdict == "green"  # расхождение схемы — не отказ копий
    assert any(f.route == "deployer" for f in statement.findings)
    # AWS без aws_host: одна пометка на все AWS-проверки, ведомость не краснеет от этого
    assert kinds.count("probe_unavailable") == 2  # таймеры AWS + листинг AWS
    assert "aws" in statement.extras["rotation"]["observed"]


def test_weekly_audit_red_on_stale_or_missing_copies(tmp_path):
    probe = FakeProbe({"systemctl": _systemctl_ok()})
    stale = weekly_audit(
        probe=probe, vps_directory=_weekly_setup(tmp_path, age_hours=5.0), now=_clock
    )
    assert stale.verdict == "red"
    assert any(f.kind == "backup_stale" for f in stale.findings)
    empty = tmp_path / "empty"
    empty.mkdir()
    missing = weekly_audit(probe=probe, vps_directory=empty, now=_clock)
    assert missing.verdict == "red"
    assert any(f.kind == "backup_missing" for f in missing.findings)


def test_weekly_audit_red_on_silent_timer(tmp_path):
    silent = _systemctl_ok(last="Thu 2026-10-15 10:00:00 UTC")  # молчит ~50ч при часовом периоде
    probe = FakeProbe({"systemctl": silent})
    statement = weekly_audit(probe=probe, vps_directory=_weekly_setup(tmp_path), now=_clock)
    assert statement.verdict == "red"
    assert any(f.kind == "timer_silent" for f in statement.findings)


# --- ежемесячная проверка восстановления ---------------------------------------------------------


def test_monthly_restore_check_reports_rto_fact(tmp_path):
    directory = _weekly_setup(tmp_path)
    probe = FakeProbe({"alembic": CmdResult(0, "ok")})
    statement = monthly_restore_check(
        admin=_ADMIN,
        probe=probe,
        directory=directory,
        now=_clock,
        **_keeper_kwargs(),
    )
    assert statement.kind == "monthly" and statement.verdict == "green"
    rto = statement.extras["rto"]
    assert rto["rto_seconds"] > 0 and rto["archive"] == _name(17, 11)  # взялся новейший архив
    assert [p["name"] for p in rto["phases"]] == ["verify", "restore", "smoke_db", "migrations", "backend"]
    assert any("RTO-факт" in action for action in statement.actions)
    # пробник бэкенда не подключён — есть предложение подключить
    assert any("HttpBackendProbe" in proposal for proposal in statement.proposals)


def test_monthly_restore_check_red_without_archives(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    statement = monthly_restore_check(
        admin=_ADMIN,
        probe=FakeProbe({}),
        directory=empty,
        now=_clock,
        **_keeper_kwargs(),
    )
    assert statement.verdict == "red"
    assert any(f.kind == "backup_missing" for f in statement.findings)


def test_monthly_restore_check_red_on_rto_exceeded(tmp_path):
    directory = _weekly_setup(tmp_path)
    probe = FakeProbe({"alembic": CmdResult(0, "ok")})
    statement = monthly_restore_check(
        admin=_ADMIN,
        probe=probe,
        directory=directory,
        rto_target_seconds=1.0,  # цель нарочно меньше любого замера
        now=_clock,
        **_keeper_kwargs(),
    )
    assert statement.verdict == "red"
    assert any(f.kind == "rto_exceeded" for f in statement.findings)


# --- ведомость: формат, сериализация, рендер -----------------------------------------------------


def _sample_statement() -> Statement:
    return Statement(
        run_id="abc123",
        kind="weekly",
        started_at=NOW.isoformat(),
        finished_at=NOW.isoformat(),
        verdict="red",
        checked=("таймер `t.timer` (vps): active",),
        findings=(Finding("backup_stale", "vps", "последняя копия старше RPO", "conductor"),),
        actions=("таймеров сбойных: 0",),
        proposals=("настроить канал AWS",),
        extras={"rotation": {"decided": "часовые 24ч → последний дня", "observed": {"vps": "7 шт"}}},
    )


def test_statement_dict_roundtrip():
    statement = _sample_statement()
    restored = statement_from_dict(statement_to_dict(statement))
    assert restored == statement


def test_statement_from_dict_rejects_foreign_version():
    with pytest.raises(SwarmError):
        statement_from_dict({"version": 999})


def test_render_statement_markdown_has_unified_sections_and_extras():
    statement = _sample_statement()
    text = render_statement_markdown(statement)
    for section in ("## Период", "## Что проверено", "## Находки", "## Действия", "## Предложения"):
        assert section in text
    assert "## Ротация (ПД-6)" in text and "часовые 24ч → последний дня" in text
    assert "[backup_stale] `vps` → conductor" in text
    monthly = statement_from_dict(
        {
            **statement_to_dict(_sample_statement()),
            "kind": "monthly",
            "extras": {"rto": {"rto_seconds": 42.0, "rto_target_seconds": 3600.0, "phases": [
                {"name": "verify", "status": "ok", "duration_seconds": 1.5, "detail": ""},
            ]}},
        }
    )
    rendered = render_statement_markdown(monthly)
    assert "## RTO (ПД-6)" in rendered and "фаза `verify`: ok за 1.5s" in rendered


def test_store_save_is_noted_in_actions(tmp_path):
    class MemStore:
        def __init__(self) -> None:
            self.saved = []

        def load_latest(self, kind: str):
            return None

        def save(self, statement):
            self.saved.append(statement)
            return f"mem-{len(self.saved)}"

    store = MemStore()
    probe = FakeProbe({"systemctl": _systemctl_ok()})
    statement = weekly_audit(
        probe=probe, vps_directory=_weekly_setup(tmp_path), now=_clock, store=store
    )
    assert store.saved and statement.actions[-1].startswith("ведомость сохранена артефактом mem-1")
