"""Незашифрованный архив не принимает секретные файлы: проверка идёт до любых действий (базы и каталога не нужно)."""

from pathlib import Path

import pytest

from swarmdeck.ops.backup import BackupError, PgTarget, create_backup
from swarmdeck.wire import c16_backup as w


def test_a_secret_extra_file_is_refused_before_anything_is_touched(tmp_path):
    secret = tmp_path / "token.txt"
    secret.write_text("synthetic")
    target = PgTarget.from_conninfo("host=/nonexistent dbname=x")
    with pytest.raises(BackupError):
        create_backup(target, tmp_path / "out", extra_files=[(secret, "extras/token.txt", w.Classification.secret)])
    assert not Path(tmp_path / "out").exists()
