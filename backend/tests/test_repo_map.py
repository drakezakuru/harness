"""Карта репозитория: символы, размеры, поиск и кэш по mtime."""

from __future__ import annotations

import os
import time
from pathlib import Path

from swarmdeck.agents.repo_map import RepoMapCache

SOURCE = '''\
class TargetService:
    def solve(self):
        return 1

def target_helper():
    return 2

async def other():
    return 3
'''


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_repo_map_collects_symbols_sizes_and_parse_errors(tmp_path: Path):
    main = _write(tmp_path, "pkg/main.py", SOURCE)
    _write(tmp_path, "pkg/broken.py", "def unfinished(:\n")
    _write(tmp_path, ".venv/hidden.py", "def hidden(): pass\n")
    _write(tmp_path, "notes.txt", "def not_python(): pass\n")

    mapping = RepoMapCache().get(tmp_path)
    entry = next(item for item in mapping.files if item.path == "pkg/main.py")
    assert entry.size == main.stat().st_size
    assert [(symbol.name, symbol.kind, symbol.line) for symbol in entry.symbols] == [
        ("TargetService", "class", 1), ("solve", "method", 2),
        ("target_helper", "function", 5), ("other", "function", 8),
    ]
    broken = next(item for item in mapping.files if item.path == "pkg/broken.py")
    assert broken.parse_error is not None and broken.symbols == ()
    assert all("hidden" not in item.path for item in mapping.files)
    assert all("notes.txt" not in item.path for item in mapping.files)


def test_repo_map_search_by_symbol_name(tmp_path: Path):
    _write(tmp_path, "a.py", SOURCE)
    _write(tmp_path, "b.py", "class OtherTarget:\n    pass\n")
    mapping = RepoMapCache().get(tmp_path)
    found = mapping.search("target")
    assert {item["name"] for item in found} == {"TargetService", "target_helper", "OtherTarget"}
    assert {item["kind"] for item in found} == {"class", "function"}
    assert all(item["line"] > 0 and item["path"] for item in found)
    assert mapping.search("target", limit=1)[:1][0]["name"] in {"TargetService", "target_helper", "OtherTarget"}
    assert mapping.search("   ") == ()


def test_repo_map_cache_rebuilds_only_on_mtime_change(tmp_path: Path):
    cache = RepoMapCache()
    target = _write(tmp_path, "a.py", SOURCE)
    first = cache.get(tmp_path)
    assert (first.generation, cache.rebuilds, cache.hits) == (1, 1, 0)
    assert cache.get(tmp_path) is first
    assert (first.generation, cache.rebuilds, cache.hits) == (1, 1, 1)

    later = time.time() + 5
    os.utime(target, (later, later))
    second = cache.get(tmp_path)
    assert second is not first and second.generation == 2 and cache.rebuilds == 2

    _write(tmp_path, "b.py", "def added(): pass\n")
    third = cache.get(tmp_path)
    assert third.generation == 3 and len(third.files) == 2 and cache.rebuilds == 3


def test_repo_map_1000_files_keeps_context_bounded(tmp_path: Path):
    for index in range(1000):
        _write(tmp_path, f"pkg{index % 10}/module_{index}.py", f"class C{index}:\n    def m{index}(self): pass\n")
    cache = RepoMapCache()
    mapping = cache.get(tmp_path)
    assert len(mapping.files) == 1000 and mapping.symbol_count == 2000
    assert cache.hits == 0 and cache.rebuilds == 1

    context = mapping.render(max_chars=4096)
    assert len(context) <= 4096
    assert "… обрезано" in context and "файлов=1000" in context
    assert len(mapping.render(max_chars=4096, query="C999")) <= 4096
    assert mapping.search("m999")[0]["path"] == "pkg9/module_999.py"
    assert cache.get(tmp_path) is mapping and cache.hits == 1
