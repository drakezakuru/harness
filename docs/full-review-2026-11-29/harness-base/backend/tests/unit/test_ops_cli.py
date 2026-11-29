import pytest

from swarmdeck.ops.__main__ import main


def test_missing_configuration_is_reported_without_a_traceback(monkeypatch, capsys):
    monkeypatch.delenv("SWARMDECK_BACKUP_DIR", raising=False)
    assert main(["backup"]) == 2
    assert "SWARMDECK_BACKUP_DIR не задан" in capsys.readouterr().err


def test_verify_of_a_missing_archive_is_a_failure_not_a_crash(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("SWARMDECK_BACKUP_DIR", str(tmp_path))
    assert main(["verify"]) == 2
    assert "нет копий" in capsys.readouterr().err


def test_restore_of_a_missing_archive_is_refused_without_a_traceback(monkeypatch, tmp_path, capsys):
    dsn = tmp_path / "dsn"
    dsn.write_text("host=/nonexistent user=x dbname=postgres")
    dsn.chmod(0o600)
    monkeypatch.setenv("SWARMDECK_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("SWARMDECK_RESTORE_TEST_DSN_FILE", str(dsn))
    code = main(["restore", str(tmp_path / "absent.tar.gz"), "--new-db", "swd_never"])
    assert code in (1, 2)
    assert "Traceback" not in capsys.readouterr().err


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _dsn(tmp_path, name="dsn"):
    path = tmp_path / name
    path.write_text("host=/nonexistent user=x dbname=postgres")
    path.chmod(0o600)
    return path


def test_backup_prints_name_and_removed_count_and_passes_artifact_root(monkeypatch, tmp_path, capsys):
    from swarmdeck.ops import __main__ as cli

    seen = {}

    def fake_create(target, directory, *, artifact_root, keep):
        seen.update(directory=directory, artifact_root=artifact_root, keep=keep)
        return _Obj(path=tmp_path / "копия.tar.gz", removed=[])

    pruned = []
    monkeypatch.setattr(cli, "create_backup", fake_create)
    monkeypatch.setattr(cli, "prune_backups", lambda directory: pruned.append(directory) or ["a", "b"])
    monkeypatch.setenv("SWARMDECK_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("SWARMDECK_BACKUP_DSN_FILE", str(_dsn(tmp_path)))
    monkeypatch.delenv("SWARMDECK_ARTIFACT_DIR", raising=False)
    assert main(["backup"]) == 0 and seen["artifact_root"] is None
    assert seen["keep"] is None and pruned == [tmp_path]  # счётная ротация выключена, политика владельца применена к каталогу
    assert "копия: копия.tar.gz; удалено старых: 2" in capsys.readouterr().out
    monkeypatch.setenv("SWARMDECK_ARTIFACT_DIR", str(tmp_path / "art"))
    assert main(["backup"]) == 0 and seen["artifact_root"] == tmp_path / "art"


@pytest.mark.parametrize(("ok", "code", "text"), [(True, 0, "архив исправен: a.tar.gz"), (False, 1, "архив НЕ исправен: a.tar.gz")])
def test_verify_reports_problems_and_exit_code(monkeypatch, tmp_path, capsys, ok, code, text):
    from swarmdeck.ops import __main__ as cli

    monkeypatch.setattr(cli, "verify_archive", lambda path: _Obj(ok=ok, problems=[] if ok else ["битый манифест"]))
    monkeypatch.setenv("SWARMDECK_BACKUP_DIR", str(tmp_path))
    assert main(["verify", str(tmp_path / "a.tar.gz")]) == code
    out = capsys.readouterr().out
    assert text in out and (("битый манифест" in out) is (not ok))


def test_verify_without_argument_takes_the_latest_archive(monkeypatch, tmp_path, capsys):
    from swarmdeck.ops import __main__ as cli
    from swarmdeck.ops.backup import ARCHIVE_PREFIX, ARCHIVE_SUFFIX

    for stamp in ("1", "3", "2"):
        (tmp_path / f"{ARCHIVE_PREFIX}{stamp}{ARCHIVE_SUFFIX}").write_bytes(b"")
    opened = []
    monkeypatch.setattr(cli, "verify_archive", lambda path: opened.append(path.name) or _Obj(ok=True, problems=[]))
    monkeypatch.setenv("SWARMDECK_BACKUP_DIR", str(tmp_path))
    assert main(["verify"]) == 0
    assert opened == [f"{ARCHIVE_PREFIX}3{ARCHIVE_SUFFIX}"]


@pytest.mark.parametrize(("ok", "code", "text"), [(True, 0, "восстановление проверено: таблиц 7; заметка"), (False, 1, "восстановление НЕ прошло: таблиц 7; заметка")])
def test_check_restore_prints_tables_note_and_mismatches(monkeypatch, tmp_path, capsys, ok, code, text):
    from swarmdeck.ops import __main__ as cli

    names = []

    def fake_check(archive, *, admin, new_db):
        names.append(new_db)
        return _Obj(ok=ok, tables=7, note="заметка", mismatches=[] if ok else ["tasks: 3 != 2"])

    monkeypatch.setattr(cli, "check_restore", fake_check)
    monkeypatch.setenv("SWARMDECK_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("SWARMDECK_RESTORE_TEST_DSN_FILE", str(_dsn(tmp_path)))
    assert main(["check-restore", str(tmp_path / "a.tar.gz")]) == code
    out = capsys.readouterr().out
    assert text in out and (("tasks: 3 != 2" in out) is (not ok))
    assert names[0].startswith("swd_check_") and len(names[0]) == len("swd_check_") + 12


def test_restore_prints_state_and_a_refusal_goes_to_stderr_with_exit_1(monkeypatch, tmp_path, capsys):
    from swarmdeck.ops import __main__ as cli
    from swarmdeck.ops.restore import RestoreRefused

    state = _Obj(state=_Obj(value="quarantine"), restore_epoch=4, reconciliation_operation_ids=["x"])
    monkeypatch.setattr(cli, "restore_backup", lambda archive, **kw: state)
    monkeypatch.setenv("SWARMDECK_BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("SWARMDECK_RESTORE_TEST_DSN_FILE", str(_dsn(tmp_path)))
    assert main(["restore", "a.tar.gz", "--new-db", "swd_new"]) == 0
    assert "восстановлено в swd_new: quarantine; restore_epoch 4; неизвестных исходов: 1" in capsys.readouterr().out

    def refuse(archive, **kw):
        raise RestoreRefused("схема новее", ("0099",))

    monkeypatch.setattr(cli, "restore_backup", refuse)
    assert main(["restore", "a.tar.gz", "--new-db", "swd_new"]) == 1
    err = capsys.readouterr().err
    assert "восстановление отклонено: схема новее" in err and "  - 0099" in err
