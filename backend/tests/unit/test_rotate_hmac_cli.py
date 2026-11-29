"""CLI ротации ключа отпечатков: проверка входа до обращения к БД и сообщения без значений."""

import os
import uuid

import pytest

from swarmdeck import rotate_hmac


def key_file(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    os.chmod(path, 0o600)
    return str(path)


@pytest.fixture
def base_env(tmp_path, monkeypatch):
    values = {
        "SWARMDECK_DATABASE_URL": "postgresql+asyncpg://u@/db", "SWARMDECK_OWNER_ID": str(uuid.UUID(int=0x707)),
        "SWARMDECK_CSRF_KEY_FILE": key_file(tmp_path, "csrf", b"c" * 40), "SWARMDECK_FEED_KEY_FILE": key_file(tmp_path, "feed", b"f" * 40),
        "SWARMDECK_MASTER_KEY_FILE": key_file(tmp_path, "master", b"m" * 32), "SWARMDECK_HMAC_KEY_FILE": key_file(tmp_path, "hmac", b"h" * 32), "SWARMDECK_NEW_HMAC_KEY_FILE": key_file(tmp_path, "new", b"n" * 32),
        "SWARMDECK_NEW_HMAC_KEY_VERSION": "2",
    }
    for name in [n for n in os.environ if n.startswith("SWARMDECK_")]:
        monkeypatch.delenv(name)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


def test_a_successful_run_reports_the_count_and_what_to_do_next(base_env, monkeypatch, capsys):
    seen = {}

    async def fake_run(master_file, new_key, version):
        seen.update(master=master_file, key=new_key, version=version)
        return 3

    monkeypatch.setattr(rotate_hmac, "_run", fake_run)
    assert rotate_hmac.main() == 0
    out = capsys.readouterr().out
    assert "Пересчитано отпечатков: 3" in out and "SWARMDECK_HMAC_KEY_FILE" in out
    assert seen == {"master": base_env["SWARMDECK_MASTER_KEY_FILE"], "key": b"n" * 32, "version": 2}


@pytest.mark.parametrize("drop", ["SWARMDECK_NEW_HMAC_KEY_FILE", "SWARMDECK_MASTER_KEY_FILE", "SWARMDECK_NEW_HMAC_KEY_VERSION"])
def test_a_missing_input_stops_before_anything_runs(base_env, monkeypatch, capsys, drop):
    monkeypatch.delenv(drop)

    async def must_not_run(*args):
        raise AssertionError("ротация не должна стартовать")

    monkeypatch.setattr(rotate_hmac, "_run", must_not_run)
    assert rotate_hmac.main() == 2
    assert "Ротация не выполнена" in capsys.readouterr().err


@pytest.mark.parametrize("version", ["abc", "", "1.5"])
def test_a_non_integer_version_is_refused(base_env, monkeypatch, capsys, version):
    monkeypatch.setenv("SWARMDECK_NEW_HMAC_KEY_VERSION", version)
    assert rotate_hmac.main() == 2 and "ValueError" in capsys.readouterr().err


def test_a_key_file_with_open_permissions_is_refused_and_the_message_has_no_key_material(base_env, monkeypatch, capsys, tmp_path):
    loose = tmp_path / "loose"
    loose.write_bytes(b"s" * 32)
    os.chmod(loose, 0o644)
    monkeypatch.setenv("SWARMDECK_NEW_HMAC_KEY_FILE", str(loose))
    assert rotate_hmac.main() == 2
    err = capsys.readouterr().err
    assert "Ротация не выполнена" in err and "s" * 32 not in err and str(loose) not in err


def test_a_refusal_from_the_service_is_reported_by_type_only(base_env, monkeypatch, capsys):
    from swarmdeck.wire.errors import ErrorCode, SwarmError

    async def refuse(*args):
        raise SwarmError(ErrorCode.validation_error)

    monkeypatch.setattr(rotate_hmac, "_run", refuse)
    assert rotate_hmac.main() == 2 and "SwarmError" in capsys.readouterr().err


async def test_run_reads_the_master_key_rotates_in_one_transaction_and_always_disposes_the_engine(base_env, monkeypatch):
    seen = {}
    events = []

    class Engine:
        async def dispose(self):
            events.append("dispose")

    class Tx:
        async def __aenter__(self):
            events.append("begin")
            return "session"

        async def __aexit__(self, kind, *rest):
            events.append("rollback" if kind else "commit")
            return False

    async def fake_rotate(session, *, master_keys, new_hmac_key, new_version):
        seen.update(session=session, master=master_keys.key_for(1), key=new_hmac_key, version=new_version)
        if seen.get("fail"):
            raise RuntimeError("упал")
        return 7

    monkeypatch.setattr(rotate_hmac, "make_engine", lambda url, **kw: Engine())
    monkeypatch.setattr(rotate_hmac, "make_sessionmaker", lambda engine: "sm")
    monkeypatch.setattr(rotate_hmac, "transaction", lambda sm: Tx())
    monkeypatch.setattr(rotate_hmac, "rotate_hmac_fingerprints", fake_rotate)

    assert await rotate_hmac._run(base_env["SWARMDECK_MASTER_KEY_FILE"], b"n" * 32, 2) == 7
    assert seen == {"session": "session", "master": b"m" * 32, "key": b"n" * 32, "version": 2}
    assert events == ["begin", "commit", "dispose"]

    events.clear()
    seen["fail"] = True
    with pytest.raises(RuntimeError):
        await rotate_hmac._run(base_env["SWARMDECK_MASTER_KEY_FILE"], b"n" * 32, 2)
    assert events == ["begin", "rollback", "dispose"]  # при ошибке ничего не фиксируется, соединения не текут
