"""Разбор входного JSON загрузчика пула прокси (без БД)."""

import pytest

from swarmdeck.ops import claim_load_proxies as loader


def test_parse_entries_ok_and_defaults():
    entries = loader.parse_entries(
        [
            {"host": "p1.example.com", "port": 8080, "kind": "http", "country": "us", "secret_ref": "p1.pass"},
            {"host": "p2.example.com", "port": 1080, "kind": "socks5"},
        ]
    )
    assert entries[0] == {
        "host": "p1.example.com", "port": 8080, "kind": "http", "country": "us",
        "secret_ref": "p1.pass", "label": "p1.example.com:8080",
    }
    assert entries[1]["country"] is None and entries[1]["secret_ref"] is None


def test_parse_entries_rejects_bad_shape():
    with pytest.raises(ValueError):
        loader.parse_entries({"host": "x"})
    with pytest.raises(ValueError):
        loader.parse_entries([{"host": "x", "port": 8080}])  # нет kind
    with pytest.raises(ValueError):
        loader.parse_entries([{"host": "x", "port": 0, "kind": "http"}])
    with pytest.raises(ValueError):
        loader.parse_entries([{"host": "x", "port": 70000, "kind": "http"}])
    with pytest.raises(ValueError):
        loader.parse_entries([{"host": "x", "port": True, "kind": "http"}])  # bool — не порт
    with pytest.raises(ValueError):
        loader.parse_entries([{"host": "x", "port": 8080, "kind": "ftp"}])
    with pytest.raises(ValueError):
        loader.parse_entries([{"host": "x", "port": 8080, "kind": "http", "password": "s3cr3t"}])  # лишнее поле
    with pytest.raises(ValueError):
        loader.parse_entries(["не-объект"])
