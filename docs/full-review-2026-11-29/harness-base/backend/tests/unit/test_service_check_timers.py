"""service_check: таймеры по `systemctl show`, упавшие юниты, свод парсеров.

Живой systemd не трогаем: `subprocess.run` подменяется, проверяется разбор
вывода и логика алертов (запасной вариант — таймер есть, но не запускался).
"""

from datetime import UTC, datetime, timedelta

from swarmdeck.services import service_check as sc

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class _Completed:
    def __init__(self, stdout: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = ""
        self.returncode = returncode


def _stamp(moment: datetime) -> str:
    """Формат systemctl show при TZ=UTC/LC_ALL=C: `Thu 2026-11-05 12:56:40 UTC`."""
    return f"{_DAYS[moment.weekday()]} {moment.strftime('%Y-%m-%d %H:%M:%S')} UTC"


def _patch_run(monkeypatch, stdout: str, captured: dict | None = None) -> None:
    def fake_run(args, **kwargs):
        if captured is not None:
            captured["args"] = args
            captured["kwargs"] = kwargs
        return _Completed(stdout)

    monkeypatch.setattr(sc.subprocess, "run", fake_run)


def test_timer_state_healthy(monkeypatch):
    now = datetime.now(UTC)
    stdout = "\n".join([
        "ActiveState=active",
        f"LastTriggerUSec={_stamp(now - timedelta(minutes=5))}",
        "LoadState=loaded",
        f"NextElapseUSecRealtime={_stamp(now + timedelta(minutes=55))}",
    ])
    captured: dict = {}
    _patch_run(monkeypatch, stdout, captured)

    ok, detail = sc._timer_state("researcher-collect.timer", 2 * 3600)

    assert ok, detail
    assert "последний запуск" in detail and "следующий через" in detail
    # Смотрим именно systemctl show (свойства LAST/NEXT), а не list-timers.
    assert captured["args"][:2] == ["systemctl", "show"]
    assert "researcher-collect.timer" in captured["args"]
    assert "--property=LastTriggerUSec" in captured["args"]
    assert "--property=NextElapseUSecRealtime" in captured["args"]
    # Время просим в UTC/C-локали, иначе разбор зависит от локали хоста.
    assert captured["kwargs"]["env"]["TZ"] == "UTC"


def test_timer_state_stale_after_two_intervals(monkeypatch):
    now = datetime.now(UTC)
    stdout = "\n".join([
        "ActiveState=active",
        f"LastTriggerUSec={_stamp(now - timedelta(hours=5))}",
        "LoadState=loaded",
        "NextElapseUSecRealtime=",
    ])
    _patch_run(monkeypatch, stdout)

    ok, detail = sc._timer_state("collect-sources.timer", 2 * 3600)

    assert not ok
    assert "2× интервала" in detail


def test_timer_state_never_triggered(monkeypatch):
    stdout = "\n".join([
        "ActiveState=active",
        "LastTriggerUSec=",
        "LoadState=loaded",
        "NextElapseUSecRealtime=",
    ])
    _patch_run(monkeypatch, stdout)

    ok, detail = sc._timer_state("researcher-mail.timer", 3600)

    assert not ok and "не запускался" in detail


def test_timer_state_missing_unit(monkeypatch):
    stdout = "\n".join([
        "ActiveState=inactive",
        "LastTriggerUSec=",
        "LoadState=not-found",
        "NextElapseUSecRealtime=",
    ])
    _patch_run(monkeypatch, stdout)

    ok, detail = sc._timer_state("collect-sources.timer", 7200)

    assert not ok and "не найден" in detail


def test_timer_state_inactive(monkeypatch):
    now = datetime.now(UTC)
    stdout = "\n".join([
        "ActiveState=failed",
        f"LastTriggerUSec={_stamp(now)}",
        "LoadState=loaded",
        "NextElapseUSecRealtime=",
    ])
    _patch_run(monkeypatch, stdout)

    ok, detail = sc._timer_state("collect-sources.timer", 7200)

    assert not ok and "не активен" in detail


def test_timer_state_garbage_output(monkeypatch):
    _patch_run(monkeypatch, "")

    ok, detail = sc._timer_state("collect-sources.timer", 7200)

    assert not ok and "не вернул свойств" in detail


def test_failed_units_parsed(monkeypatch):
    stdout = (
        "researcher-collect.service loaded failed failed сбор по sources.yaml\n"
        "swarmdeck-backup.timer    loaded failed failed бэкап\n"
        "мусор без юнита\n"
    )
    _patch_run(monkeypatch, stdout)

    assert sc.failed_units() == [
        ("researcher-collect.service", "loaded failed failed"),
        ("swarmdeck-backup.timer", "loaded failed failed"),
    ]


def test_failed_units_empty(monkeypatch):
    _patch_run(monkeypatch, "")

    assert sc.failed_units() == []


def test_parser_timers_are_watched_with_intervals():
    intervals = dict(sc.TIMERS)

    assert intervals["researcher-collect.timer"] == 2 * 3600
    assert intervals["researcher-discover.timer"] == 4 * 3600
    assert intervals["researcher-mail.timer"] == 3600
    assert intervals["collect-sources.timer"] == 2 * 3600
    assert intervals["discover-ai.timer"] == 4 * 3600


def test_fresh_files_include_parsers_summary(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARMDECK_ALL_FINDS", raising=False)

    files = dict(sc._fresh_files())

    assert files[sc.PARSERS_ALL_FINDS] == 4 * 3600

    custom = tmp_path / "all-finds.jsonl"
    monkeypatch.setenv("SWARMDECK_ALL_FINDS", str(custom))
    assert dict(sc._fresh_files())[str(custom)] == 4 * 3600