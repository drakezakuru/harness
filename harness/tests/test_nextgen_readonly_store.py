"""Read-only observation of existing NextGen state; no provider activity."""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from sqwidix.nextgen_store import NextGenStore, StoreError
from sqwidix.nextgen_work import SCHEMA_VERSION


def _state_files(root: Path) -> dict[str, tuple[str, int]]:
    return {
        str(path.relative_to(root)): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mode)
        for path in sorted(root.iterdir()) if path.is_file()
    }


def test_readonly_preserves_existing_state_and_blocks_writes(tmp_path: Path):
    directory = tmp_path / "state"
    with NextGenStore(directory) as original:
        before = original.status()
    assert before["initialized"] is False
    expected = _state_files(directory)

    with NextGenStore(directory, readonly=True) as store:
        assert store.status() == before
        assert store._execute(lambda conn: conn.execute("PRAGMA query_only").fetchone()[0]) == 1

        def forbidden(_conn):
            raise AssertionError("a write callback must not run in observation mode")

        with pytest.raises(StoreError, match="store:read_only"):
            store._execute(forbidden, write=True)
        with pytest.raises(StoreError, match="store:untrusted_data") as failure:
            store._execute(lambda conn: conn.execute(
                "INSERT INTO metadata(key,value) VALUES('must-not-write','unchanged')"))
        assert isinstance(failure.value.__cause__, sqlite3.Error)
        assert store.status() == before
    assert _state_files(directory) == expected


def test_readonly_rejects_writable_composition_sidecar(tmp_path: Path):
    directory = tmp_path / "state"
    with NextGenStore(directory):
        pass
    expected = _state_files(directory)
    with NextGenStore(directory, readonly=True) as store:
        with pytest.raises(StoreError, match="store:read_only"):
            store.program()
        assert getattr(store, "_program_store", None) is None
    assert not (directory / "composition").exists()
    assert _state_files(directory) == expected


def test_readonly_never_creates_missing_or_empty_state(tmp_path: Path):
    missing = tmp_path / "not-created"
    with pytest.raises(StoreError):
        NextGenStore(missing, readonly=True)
    assert not missing.exists()

    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    with pytest.raises(StoreError):
        NextGenStore(empty, readonly=True)
    assert [path.name for path in empty.iterdir()] == []

    with pytest.raises(TypeError, match="store:readonly_requires_bool"):
        NextGenStore(tmp_path / "other", readonly=1)
    assert not (tmp_path / "other").exists()


def test_readonly_rejects_schema_change_but_legacy_default_still_writes(tmp_path: Path):
    directory = tmp_path / "schema"
    with NextGenStore(directory) as original:
        assert original._execute(lambda conn: conn.execute("PRAGMA query_only").fetchone()[0]) == 0
        original._execute(lambda conn: conn.execute(
            "INSERT INTO metadata(key,value) VALUES('fixture','initial')"), write=True)
    with sqlite3.connect(directory / "state.sqlite3") as conn:
        conn.execute("PRAGMA user_version=" + str(SCHEMA_VERSION + 1))
    with pytest.raises(StoreError, match="store:schema_version"):
        NextGenStore(directory, readonly=True)

    legacy = tmp_path / "legacy"
    with NextGenStore(legacy) as store:
        assert (legacy / "state.sqlite3").is_file()
        assert store.status()["initialized"] is False
