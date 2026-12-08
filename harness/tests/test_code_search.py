from __future__ import annotations

from pathlib import Path

from sqwidix.code_search import (
    ReadTracker,
    enclosing_symbol_for_line,
    extract_code_symbols,
    sniper_search,
    split_identifier,
)
from sqwidix.tools import LocalPort


def test_split_identifier_and_extract_python_symbols() -> None:
    assert "async" in split_identifier("runAsyncLoop")
    assert "loop" in split_identifier("runAsyncLoop")
    assert "user" in split_identifier("get_user_profile")

    src = (
        "class AuthService:\n"
        "    def verify_token(self, token: str) -> bool:\n"
        "        return bool(token)\n\n"
        "def helper_fn() -> int:\n"
        "    return 42\n"
    )
    syms = extract_code_symbols(src, "auth.py")
    names = [s.name for s in syms]
    assert "AuthService" in names
    assert "verify_token" in names
    assert "helper_fn" in names
    enc = enclosing_symbol_for_line(syms, 3)
    assert enc is not None and enc.name == "verify_token"


def test_sniper_search_ranks_matching_symbol_and_file(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "billing.py").write_text(
        "def calculate_invoice_total(items):\n"
        "    return sum(i.price for i in items)\n",
        encoding="utf-8",
    )
    (src_dir / "other.py").write_text(
        "def unrelated_helper():\n"
        "    return 'hello'\n",
        encoding="utf-8",
    )
    hits = sniper_search(tmp_path, "calculate invoice total", limit=5)
    assert hits
    assert hits[0].path.endswith("billing.py")
    assert hits[0].symbol is not None
    assert hits[0].symbol.name == "calculate_invoice_total"


def test_shared_read_cache_deduplicates_and_invalidates_on_write(tmp_path: Path) -> None:
    f = tmp_path / "notes.txt"
    f.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

    tracker = ReadTracker()
    port_a = LocalPort(tmp_path, read_tracker=tracker)
    port_b = LocalPort(tmp_path, read_tracker=tracker)

    first = port_a.read("notes.txt")
    assert "alpha" in first
    # Второй вызов из другого порта/воркера с тем же ReadTracker даёт cache hit
    second = port_b.read("notes.txt")
    assert "read cache hit" in second

    # После записи через port_a кэш инвалидируется
    port_a.write("notes.txt", "delta\nepsilon\n")
    third = port_b.read("notes.txt")
    assert "delta" in third
    assert "read cache hit" not in third


def test_text_search_skips_protected_files_and_wraps_matching_lines(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("alpha\nmatch ordinary line\nomega\n", encoding="utf-8")
    (tmp_path / ".env").write_text("match hidden line\n", encoding="utf-8")
    (tmp_path / "alias").symlink_to(tmp_path / ".env")
    port = LocalPort(tmp_path)

    result = port.search_text("match")
    assert "untrusted" in result
    assert "notes.txt:2:match ordinary line" in result
    assert "match hidden line" not in result
    assert "notes.txt:2:" in port.grep("match", "notes.txt")


def test_line_slices_have_their_own_read_cache(tmp_path: Path) -> None:
    (tmp_path / "notes.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    port = LocalPort(tmp_path, read_tracker=ReadTracker())

    assert "beta" in port.read("notes.txt", start_line=2, end_line=2)
    assert "l" in port.read("notes.txt", offset=1, limit=1)
    assert "cache hit" in port.read("notes.txt", start_line=2, end_line=2)
    assert "cache hit" in port.read("notes.txt", offset=1, limit=1)
