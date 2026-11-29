"""T-18: политика хранения копий по решению владельца 2026-10-22.

Последние 48 часов — все часовые; старше — по одной в сутки (последняя часовая даты); старше 30 дней — удалить.
Только свои файлы по маске `swarmdeck-backup-*.tar.gz`; ручные дампы (`pre-*`, `swarmdeck-pre-*`) не трогаем.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

from swarmdeck.ops.backup import ARCHIVE_PREFIX, ARCHIVE_SUFFIX, plan_prune, prune_backups

NOW = datetime(2026, 10, 22, 12, 30, tzinfo=UTC)


def name(moment: datetime, ident: str = "aaaaaaaa") -> str:
    return f"{ARCHIVE_PREFIX}{moment.strftime('%Y%m%dT%H%M%S%f')}Z-{ident}{ARCHIVE_SUFFIX}"


def hourly(start: datetime, hours: int) -> list[datetime]:
    return [start + timedelta(hours=h) for h in range(hours)]


def test_everything_inside_48_hours_is_kept():
    moments = [NOW - timedelta(hours=h, minutes=5) for h in range(48)]  # 48 часовых копий, самая старая — 47 ч 5 мин
    assert plan_prune([name(m) for m in moments], NOW) == ()


def test_older_than_48_hours_leaves_one_per_day_the_last_hourly_of_that_date():
    day = datetime(2026, 10, 18, 0, 10, tzinfo=UTC)  # 4 суток назад, целиком за окном
    moments = hourly(day, 24)
    drop = plan_prune([name(m) for m in moments], NOW)
    assert len(drop) == 23
    assert name(moments[-1]) not in drop  # осталась последняя часовая этой даты (23:10)
    assert all(name(m) in drop for m in moments[:-1])


def test_older_than_30_days_is_deleted_even_when_it_is_the_only_copy_of_its_day():
    old = NOW - timedelta(days=31)
    just_inside = NOW - timedelta(days=29, hours=23)
    assert plan_prune([name(old), name(just_inside)], NOW) == (name(old),)


def test_forty_days_of_hourly_copies_collapse_to_the_window_plus_one_per_day():
    stamps = [NOW - timedelta(days=40) + timedelta(hours=h) for h in range(40 * 24)]
    names = {name(m): m for m in stamps}
    drop = set(plan_prune(list(names), NOW))
    kept = [m for n, m in names.items() if n not in drop]
    in_window = [m for m in kept if NOW - m < timedelta(hours=48)]
    daily = [m for m in kept if timedelta(hours=48) <= NOW - m < timedelta(days=30)]
    assert len(in_window) == 47  # ровно 48 ч назад — уже за окном
    assert len({m.date() for m in daily}) == len(daily)  # по одной на дату
    assert not [m for m in kept if NOW - m >= timedelta(days=30)]  # старше 30 дней не осталось
    assert 27 <= len(daily) <= 29 and len(kept) <= 77


def test_prune_touches_only_own_files_and_never_manual_dumps(tmp_path):
    keep_old = NOW - timedelta(days=60)
    own_old = tmp_path / name(keep_old)
    own_old.write_bytes(b"x")
    manual = [
        tmp_path / "pre-migration-0081.dump",
        tmp_path / "swarmdeck-pre-deploy-20260101.tar.gz",
        tmp_path / "pre-20250101.tar.gz",
        tmp_path / f"{ARCHIVE_PREFIX}manual-note.tar.gz",  # похоже на свой, но не по маске имени
        tmp_path / "notes.txt",
    ]
    for path in manual:
        path.write_bytes(b"m")
        os.utime(path, (0, 0))  # древние по mtime: удалять нельзя
    target = tmp_path / "elsewhere"
    target.write_bytes(b"t")
    link = tmp_path / name(NOW - timedelta(days=90), "bbbbbbbb")
    link.symlink_to(target)

    removed = prune_backups(tmp_path, NOW)

    assert [p.name for p in removed] == [own_old.name]
    assert not own_old.exists()
    assert all(path.exists() for path in manual)
    assert link.is_symlink() and target.exists()  # симлинк не удаляется


def test_prune_is_idempotent_and_keeps_the_newest_copy(tmp_path):
    for moment in hourly(NOW - timedelta(days=5), 24 * 5):
        (tmp_path / name(moment)).write_bytes(b"x")
    first = prune_backups(tmp_path, NOW)
    assert first and prune_backups(tmp_path, NOW) == ()
    assert (tmp_path / name(NOW - timedelta(hours=1))).exists()
