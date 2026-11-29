"""Тесты единого пульса (services/heartbeat.py): запись/чтение, протухание, формат, CLI. Сеть и БД не используются."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from swarmdeck.services import heartbeat

NOW = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC)


def names(pulses):
    return [p.name for p in pulses]


# ── запись и чтение ──────────────────────────────────────────────────────────


def test_beat_writes_and_read_all_roundtrips(tmp_path):
    heartbeat.beat("worker", "busy", "tick #42", directory=tmp_path, pid=4242, now=NOW)
    pulses = heartbeat.read_all(300, directory=tmp_path, now=NOW + timedelta(seconds=10))
    assert names(pulses) == ["worker"]
    pulse = pulses[0]
    assert pulse.status == "busy" and pulse.note == "tick #42" and pulse.pid == 4242
    assert pulse.ts == NOW and pulse.age_s == pytest.approx(10.0) and pulse.stale is False
    assert pulse.error is None


def test_last_beat_wins_for_same_name(tmp_path):
    heartbeat.beat("bot", "busy", "poll", directory=tmp_path, now=NOW)
    heartbeat.beat("bot", "alive", "idle", directory=tmp_path, now=NOW + timedelta(seconds=30))
    pulses = heartbeat.read_all(300, directory=tmp_path, now=NOW + timedelta(seconds=31))
    assert len(pulses) == 1 and pulses[0].status == "alive" and pulses[0].note == "idle"
    assert pulses[0].age_s == pytest.approx(1.0)


def test_multiple_writers_are_listed_sorted_by_name(tmp_path):
    heartbeat.beat("roy-h", "alive", directory=tmp_path, now=NOW)
    heartbeat.beat("scheduler", "alive", directory=tmp_path, now=NOW)
    heartbeat.beat("bot", "stuck", "no updates 10m", directory=tmp_path, now=NOW)
    assert names(heartbeat.read_all(300, directory=tmp_path, now=NOW)) == ["bot", "roy-h", "scheduler"]


def test_beat_returns_pulse_and_leaves_no_tmp_files(tmp_path):
    pulse = heartbeat.beat("worker", directory=tmp_path, now=NOW)
    assert pulse.name == "worker" and pulse.status == "alive" and pulse.pid is not None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["worker.json"]


def test_missing_directory_reads_as_empty(tmp_path):
    assert heartbeat.read_all(300, directory=tmp_path / "nope", now=NOW) == []


# ── протухание ───────────────────────────────────────────────────────────────


def test_stale_flag_depends_on_max_age(tmp_path):
    heartbeat.beat("roy-h", "alive", directory=tmp_path, now=NOW)
    fresh = heartbeat.read_all(300, directory=tmp_path, now=NOW + timedelta(seconds=299))
    assert fresh[0].stale is False and fresh[0].age_s == pytest.approx(299.0)
    stale = heartbeat.read_all(300, directory=tmp_path, now=NOW + timedelta(seconds=301))
    assert stale[0].stale is True and stale[0].age_s == pytest.approx(301.0)


def test_stale_boundary_is_strictly_greater_than_max_age(tmp_path):
    heartbeat.beat("roy-h", "alive", directory=tmp_path, now=NOW)
    (pulse,) = heartbeat.read_all(300, directory=tmp_path, now=NOW + timedelta(seconds=300))
    assert pulse.stale is False


def test_each_pulse_ages_on_its_own(tmp_path):
    heartbeat.beat("old", "alive", directory=tmp_path, now=NOW)
    heartbeat.beat("new", "alive", directory=tmp_path, now=NOW + timedelta(seconds=400))
    pulses = heartbeat.read_all(300, directory=tmp_path, now=NOW + timedelta(seconds=500))
    by_name = {p.name: p for p in pulses}
    assert by_name["old"].stale is True and by_name["new"].stale is False


@pytest.mark.parametrize("bad", [0, -1, -0.5, True, "300"])
def test_max_age_must_be_a_positive_number(tmp_path, bad):
    with pytest.raises(heartbeat.HeartbeatError):
        heartbeat.read_all(bad, directory=tmp_path, now=NOW)


# ── формат ───────────────────────────────────────────────────────────────────


def test_on_disk_format_is_single_json_line_with_contract_keys(tmp_path):
    heartbeat.beat("roy-h", "busy", "шаг 12", directory=tmp_path, pid=777, now=NOW)
    raw = (tmp_path / "roy-h.json").read_text(encoding="utf-8")
    assert raw.count("\n") == 1  # одна строка, читается и json.loads, и построчно
    row = json.loads(raw)
    assert set(row) == {"v", "name", "ts", "status", "note", "pid"}
    assert row["v"] == 1 and row["name"] == "roy-h" and row["status"] == "busy"
    assert row["note"] == "шаг 12" and row["pid"] == 777
    ts = datetime.fromisoformat(row["ts"])
    assert ts == NOW and ts.tzinfo is not None  # время всегда с часовым поясом


def test_pulse_to_dict_has_reader_fields(tmp_path):
    heartbeat.beat("roy-h", "alive", directory=tmp_path, now=NOW)
    (pulse,) = heartbeat.read_all(300, directory=tmp_path, now=NOW)
    assert set(pulse.to_dict()) == {"name", "ts", "status", "note", "pid", "age_s", "stale", "error"}


@pytest.mark.parametrize("bad", ["", "Bad", "-x", "a/b", "a.b", "a b", "агент", "x" * 65, "a:b"])
def test_name_is_validated(tmp_path, bad):
    with pytest.raises(heartbeat.HeartbeatError):
        heartbeat.beat(bad, directory=tmp_path, now=NOW)


@pytest.mark.parametrize("good", ["a", "roy-h", "bridge-dashscope_2", "0" * 64])
def test_name_valid_forms(tmp_path, good):
    heartbeat.beat(good, directory=tmp_path, now=NOW)


@pytest.mark.parametrize("bad", ["dead", "Alive", "", "ok"])
def test_status_is_one_of_alive_busy_stuck(tmp_path, bad):
    with pytest.raises(heartbeat.HeartbeatError):
        heartbeat.beat("worker", bad, directory=tmp_path, now=NOW)


@pytest.mark.parametrize("status", heartbeat.STATUSES)
def test_all_statuses_roundtrip(tmp_path, status):
    heartbeat.beat("worker", status, directory=tmp_path, now=NOW)
    (pulse,) = heartbeat.read_all(300, directory=tmp_path, now=NOW)
    assert pulse.status == status


def test_note_is_truncated_and_stripped_to_printable(tmp_path):
    heartbeat.beat("worker", "alive", "строка1\nстрока2\t" + "x" * 300, directory=tmp_path, now=NOW)
    (pulse,) = heartbeat.read_all(300, directory=tmp_path, now=NOW)
    assert len(pulse.note) == heartbeat.MAX_NOTE
    assert "\n" not in pulse.note and "\t" not in pulse.note
    assert pulse.note.startswith("строка1строка2")


def test_naive_time_is_rejected(tmp_path):
    with pytest.raises(heartbeat.HeartbeatError):
        heartbeat.beat("worker", directory=tmp_path, now=datetime(2026, 10, 17))
    with pytest.raises(heartbeat.HeartbeatError):
        heartbeat.read_all(300, directory=tmp_path, now=datetime(2026, 10, 17))


@pytest.mark.parametrize("bad", [0, -5, True, "4242"])
def test_pid_must_be_a_positive_int(tmp_path, bad):
    with pytest.raises(heartbeat.HeartbeatError):
        heartbeat.beat("worker", directory=tmp_path, pid=bad, now=NOW)


# ── битые файлы не роняют читателя ───────────────────────────────────────────


@pytest.mark.parametrize(
    "body, reason",
    [
        ("{не json", "corrupt_json"),
        ('["список"]', "corrupt_json"),
        (json.dumps({"v": 1, "name": "Bad Name", "ts": NOW.isoformat(), "status": "alive"}), "bad_name"),
        (json.dumps({"v": 1, "name": "x", "ts": "не-дата", "status": "alive"}), "bad_ts"),
        (json.dumps({"v": 1, "name": "x", "ts": "2026-10-17 12:00:00", "status": "alive"}), "bad_ts"),
        (json.dumps({"v": 1, "name": "x", "ts": NOW.isoformat(), "status": "flying"}), "bad_status"),
    ],
)
def test_corrupt_file_reads_as_stale_pulse_with_error(tmp_path, body, reason):
    (tmp_path / "x.json").write_text(body, encoding="utf-8")
    heartbeat.beat("ok", "alive", directory=tmp_path, now=NOW)
    pulses = {p.name: p for p in heartbeat.read_all(300, directory=tmp_path, now=NOW)}
    broken = pulses["x"]
    assert broken.error == reason and broken.stale is True and broken.status == "unknown"
    assert broken.ts is not None  # запасной ориентир — mtime файла
    assert pulses["ok"].error is None and pulses["ok"].stale is False


def test_extra_and_missing_optional_keys_in_file_are_tolerated(tmp_path):
    row = {"v": 1, "name": "old-agent", "ts": NOW.isoformat(), "status": "alive", "unexpected": True, "pid": "777"}
    (tmp_path / "old-agent.json").write_text(json.dumps(row), encoding="utf-8")
    (pulse,) = heartbeat.read_all(300, directory=tmp_path, now=NOW)
    assert pulse.error is None and pulse.pid is None and pulse.note == ""


# ── каталог по умолчанию ─────────────────────────────────────────────────────


def test_default_dir_prefers_explicit_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARMDECK_HEARTBEAT_DIR", str(tmp_path / "hb"))
    monkeypatch.setenv("SWARMDECK_ARTIFACT_DIR", str(tmp_path / "art"))
    assert heartbeat.default_dir() == tmp_path / "hb"


def test_default_dir_falls_back_to_artifact_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("SWARMDECK_HEARTBEAT_DIR", raising=False)
    monkeypatch.setenv("SWARMDECK_ARTIFACT_DIR", str(tmp_path / "art"))
    assert heartbeat.default_dir() == tmp_path / "art" / "heartbeat"


def test_default_dir_without_env_is_a_loud_error(monkeypatch):
    monkeypatch.delenv("SWARMDECK_HEARTBEAT_DIR", raising=False)
    monkeypatch.delenv("SWARMDECK_ARTIFACT_DIR", raising=False)
    with pytest.raises(heartbeat.HeartbeatError):
        heartbeat.default_dir()


def test_beat_and_read_all_use_default_dir_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("SWARMDECK_HEARTBEAT_DIR", str(tmp_path / "hb"))
    heartbeat.beat("worker", now=NOW)
    assert (tmp_path / "hb" / "worker.json").is_file()
    assert names(heartbeat.read_all(300, now=NOW)) == ["worker"]


# ── CLI (к нему обращается bash-сторона роя) ─────────────────────────────────


def test_cli_beat_and_read_jsonl(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARMDECK_HEARTBEAT_DIR", str(tmp_path))
    assert heartbeat.main(["beat", "roy-h", "busy", "шаг 12", "--pid", "4242"]) == 0
    written = json.loads(capsys.readouterr().out)
    assert written["name"] == "roy-h" and written["status"] == "busy" and written["pid"] == 4242
    assert heartbeat.main(["read", "--max-age", "300"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["name"] == "roy-h" and row["stale"] is False and row["note"] == "шаг 12"


def test_cli_beat_rejects_bad_input_without_writing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARMDECK_HEARTBEAT_DIR", str(tmp_path))
    assert heartbeat.main(["beat", "Bad Name"]) == 2
    assert "heartbeat:" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_cli_read_of_empty_dir_prints_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARMDECK_HEARTBEAT_DIR", str(tmp_path))
    assert heartbeat.main(["read"]) == 0
    assert capsys.readouterr().out == ""


def test_cli_without_dir_env_fails_loudly(monkeypatch, capsys):
    monkeypatch.delenv("SWARMDECK_HEARTBEAT_DIR", raising=False)
    monkeypatch.delenv("SWARMDECK_ARTIFACT_DIR", raising=False)
    assert heartbeat.main(["read"]) == 2
    assert "heartbeat:" in capsys.readouterr().err


def test_cli_stale_prints_only_stale_names(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SWARMDECK_HEARTBEAT_DIR", str(tmp_path))
    assert heartbeat.main(["beat", "fresh"]) == 0
    capsys.readouterr()
    (tmp_path / "broken.json").write_text("{не json", encoding="utf-8")
    assert heartbeat.main(["stale", "--max-age", "300"]) == 0
    assert capsys.readouterr().out == "broken\n"  # fresh не протух, битый файл — протух


# ── try_beat: наблюдение не ломает наблюдаемое ───────────────────────────────


def test_try_beat_returns_pulse_on_success(tmp_path):
    pulse = heartbeat.try_beat("worker", "alive", directory=tmp_path, now=NOW)
    assert pulse is not None and pulse.name == "worker"


def test_try_beat_swallows_errors_and_returns_none(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARMDECK_HEARTBEAT_DIR", raising=False)
    monkeypatch.delenv("SWARMDECK_ARTIFACT_DIR", raising=False)
    assert heartbeat.try_beat("worker") is None  # каталог не настроен — и никакого исключения
    assert heartbeat.try_beat("Bad Name", directory=tmp_path) is None  # битый ввод — тоже
