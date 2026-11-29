"""Чистка папок кодера: что попадает под удаление, что нет, и что предпросмотр ничего не удаляет."""

import os
import subprocess
import time
import uuid

import pytest

from swarmdeck.ops import sandbox_cleanup as cleanup

DAY = 86400


def make_run(root, *, age_days, files=("a.txt",), name=None):
    folder = root / (name or str(uuid.uuid4()))
    folder.mkdir()
    for index, file in enumerate(files):
        (folder / file).write_text("x" * 10 * (index + 1), encoding="utf-8")
    moment = time.time() - age_days * DAY
    for path in (*folder.iterdir(), folder):
        os.utime(path, (moment, moment))
    return folder


def test_only_old_run_folders_without_a_live_container_are_candidates(tmp_path):
    old = make_run(tmp_path, age_days=40)
    fresh = make_run(tmp_path, age_days=3)
    live = make_run(tmp_path, age_days=90)
    other = make_run(tmp_path, age_days=90, name="работа-владельца")  # имя не UUID запуска
    (tmp_path / "stray.txt").write_text("файл, не папка", encoding="utf-8")
    link = tmp_path / str(uuid.uuid4())
    link.symlink_to(old)
    found = cleanup.find_candidates(tmp_path, days=30, live={live.name})
    assert [c.path for c in found] == [old] and found[0].bytes == 10 and found[0].age_days >= 39
    assert fresh.exists() and live.exists() and other.exists()


def test_the_newest_file_inside_decides_the_age_not_the_folder_itself(tmp_path):
    folder = make_run(tmp_path, age_days=60, files=("old.txt", "recent.txt"))
    recent = time.time() - 2 * DAY
    os.utime(folder / "recent.txt", (recent, recent))
    assert cleanup.find_candidates(tmp_path, days=30, live=set()) == []


def test_removal_refuses_anything_outside_the_root_or_a_link(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = make_run(tmp_path, age_days=90)
    outside_candidate = cleanup.Candidate(outside, outside.name, 1, 90)
    with pytest.raises(ValueError):
        cleanup.remove(outside_candidate, root)
    link = root / str(uuid.uuid4())
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        cleanup.remove(cleanup.Candidate(link, link.name, 1, 90), root)
    assert outside.exists()


def run_main(monkeypatch, tmp_path, *args, live=()):
    monkeypatch.setattr(cleanup, "live_run_ids", lambda: set(live))
    return cleanup.main(["--root", str(tmp_path), *args])


def test_the_default_run_only_previews_and_apply_deletes_exactly_the_candidates(tmp_path, monkeypatch, capsys):
    old = make_run(tmp_path, age_days=45)
    fresh = make_run(tmp_path, age_days=1)
    assert run_main(monkeypatch, tmp_path) == 0
    out = capsys.readouterr().out
    assert old.name in out and "Предпросмотр: ничего не удалено" in out and old.exists()
    assert run_main(monkeypatch, tmp_path, "--apply") == 0
    assert not old.exists() and fresh.exists() and "Удалено папок: 1" in capsys.readouterr().out


def test_a_short_period_or_a_missing_root_or_an_unverifiable_docker_changes_nothing(tmp_path, monkeypatch, capsys):
    old = make_run(tmp_path, age_days=45)
    assert run_main(monkeypatch, tmp_path, "--days", "0.5", "--apply") == 2
    assert cleanup.main(["--root", str(tmp_path / "нет-такой", ), "--apply"]) == 2

    def no_docker():
        raise subprocess.CalledProcessError(1, "docker")

    monkeypatch.setattr(cleanup, "live_run_ids", no_docker)
    assert cleanup.main(["--root", str(tmp_path), "--apply"]) == 2
    assert old.exists() and "ничего не удаляется" in capsys.readouterr().err


def test_live_runs_are_read_from_the_container_labels(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="run-1\n\nrun-2\n", stderr="")

    monkeypatch.setattr(cleanup.subprocess, "run", fake_run)
    assert cleanup.live_run_ids() == {"run-1", "run-2"} and "label=swarmdeck.run_id" in seen["argv"]
