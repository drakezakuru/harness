"""Atomic write, secret-deny, symlink/hardlink refusal, and crash simulation tests (B2 / SAF-02)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from sqwidix.atomic_write import (
    ConflictError,
    atomic_write_bytes,
    atomic_write_text,
    safe_append_private_line,
    safe_open_read_bytes,
    sha256_bytes,
)
from sqwidix.patch import apply_search_replace, apply_unified_diff
from sqwidix.port import ToolError
from sqwidix.snapshot import create_snapshot
from sqwidix.tools import LocalPort


def test_secret_path_write_denied(tmp_path: Path) -> None:
    port = LocalPort(tmp_path)
    for target in (".env", ".env.prod", "sub/credentials.json", "id_rsa", "id_ed25519", "key.pem", "a.pfx", ".npmrc", "authorized_keys"):
        with pytest.raises(ToolError):
            port.write(target, "SECRET")
        assert not (tmp_path / target).exists()


def test_patch_atomic_write(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "app.py"
    f.write_text("def val():\n    return 1\n", encoding="utf-8")

    # Simulate failure right before os.replace -> original file remains untouched and no .tmp leaks
    orig_replace = os.replace

    def boom_replace(src, dst, **kw):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr("sqwidix.atomic_write.os.replace", boom_replace)
    with pytest.raises(ToolError):
        apply_search_replace(tmp_path, "app.py", "return 1", "return 2")
    assert f.read_text(encoding="utf-8") == "def val():\n    return 1\n"
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]

    monkeypatch.setattr("sqwidix.atomic_write.os.replace", orig_replace)
    res = apply_search_replace(tmp_path, "app.py", "return 1", "return 2")
    assert res["base_sha256"] == sha256_bytes(b"def val():\n    return 1\n")
    assert res["result_sha256"] == sha256_bytes(b"def val():\n    return 2\n")
    assert f.read_text(encoding="utf-8") == "def val():\n    return 2\n"

    diff = "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def val():\n-    return 2\n+    return 3\n"
    assert apply_unified_diff(tmp_path, diff) == ["app.py"]
    assert f.read_text(encoding="utf-8") == "def val():\n    return 3\n"


def test_atomic_write_base_sha_conflict(tmp_path: Path) -> None:
    f = tmp_path / "data.txt"
    f.write_text("v1", encoding="utf-8")
    with pytest.raises(ConflictError):
        atomic_write_text(f, "v2", workspace=tmp_path, expected_base_sha256="0" * 64)
    assert f.read_text(encoding="utf-8") == "v1"


def test_env_not_in_snapshot(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("TOP_SECRET=1\n", encoding="utf-8")
    (ws / "main.py").write_text("print('ok')\n", encoding="utf-8")
    manifest = create_snapshot(ws, tmp_path / "cycle", "c1")
    paths = [f.path for f in manifest.files]
    assert "main.py" in paths
    assert ".env" not in paths
    assert any(e.path == ".env" and e.reason == "secret_or_vcs" for e in manifest.excluded)
    assert manifest.complete is False


def test_symlink_hardlink_traversal_denied(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE", encoding="utf-8")
    (ws / "sym.txt").symlink_to(outside)

    port = LocalPort(ws)
    with pytest.raises(ToolError):
        port.read("sym.txt")
    with pytest.raises(ToolError):
        port.write("sym.txt", "overwrite")
    with pytest.raises(ToolError):
        port.read("../outside.txt")
    with pytest.raises(ToolError):
        port.write("../outside.txt", "evil")
    assert outside.read_text(encoding="utf-8") == "OUTSIDE"


def test_hardlink_secret_read_and_snapshot_denied(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    secret = ws / ".env"
    secret.write_text("API_KEY=secret\n", encoding="utf-8")
    os.link(secret, ws / "innocent.txt")

    port = LocalPort(ws)
    with pytest.raises(ToolError, match="hardlink|жёсткие ссылки"):
        port.read("innocent.txt")
    with pytest.raises(ToolError, match="hardlink|жёсткие ссылки"):
        port.write("innocent.txt", "overwrite")

    manifest = create_snapshot(ws, tmp_path / "cycle", "c1")
    assert all(f.path not in (".env", "innocent.txt") for f in manifest.files)
    assert any(e.path == "innocent.txt" and e.reason == "hardlink" for e in manifest.excluded)


def test_search_files_and_code_search_exclude_secrets_and_symlinks(tmp_path: Path) -> None:
    from sqwidix.code_search import sniper_search

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("FINDME_TOKEN=sk-1234567890123456\n", encoding="utf-8")
    (ws / "leak.py").symlink_to(ws / ".env")
    (ws / "ok.py").write_text("def findme_fn():\n    return 1\n", encoding="utf-8")

    port = LocalPort(ws)
    found = port.search_files("*")
    assert "ok.py" in found
    assert ".env" not in found
    assert "leak.py" not in found

    hits = sniper_search(ws, "findme")
    assert [h.path for h in hits] == ["ok.py"]


def test_search_replace_ambiguous_rejected_and_fuzzy_cascade(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "dup.txt").write_text("item = 1\nitem = 1\n", encoding="utf-8")
    with pytest.raises(ToolError, match="ожидалось 1 совпадений"):
        apply_search_replace(ws, "dup.txt", "item = 1", "item = 2")
    assert (ws / "dup.txt").read_text(encoding="utf-8") == "item = 1\nitem = 1\n"

    # Fuzzy unique context match on .txt (trailing space difference, unique match)
    (ws / "notes.txt").write_text("header\nalpha   \nbeta\n", encoding="utf-8")
    res = apply_search_replace(ws, "notes.txt", "alpha\nbeta", "ALPHA\nBETA", allow_fuzzy=True)
    assert res.get("fuzzy_matched") is True
    assert "ALPHA" in (ws / "notes.txt").read_text(encoding="utf-8")

    # Ambiguous fuzzy -> 0 bytes written
    (ws / "multi.txt").write_text("x  \ny\nx \ny\n", encoding="utf-8")
    with pytest.raises(ToolError, match="неоднозначный fuzzy anchor"):
        apply_search_replace(ws, "multi.txt", "x\ny", "X\nY", allow_fuzzy=True)
    assert (ws / "multi.txt").read_text(encoding="utf-8") == "x  \ny\nx \ny\n"


def test_fuzzy_rejects_python_indent_shift_and_crlf_binary_preserved(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    # Python/YAML/Makefile MUST reject indentation-shift fuzzy match
    py_orig = "def f():\n    return 1\n"
    (ws / "mod.py").write_text(py_orig, encoding="utf-8")
    with pytest.raises(ToolError):
        apply_search_replace(ws, "mod.py", "def f():\nreturn 1", "def f():\n    return 2", allow_fuzzy=True)
    assert (ws / "mod.py").read_text(encoding="utf-8") == py_orig

    # CRLF preserved in apply_unified_diff; binary NUL file rejected
    (ws / "win.txt").write_bytes(b"line1\r\nline2\r\n")
    diff = "--- a/win.txt\n+++ b/win.txt\n@@ -1,2 +1,2 @@\n line1\n-line2\n+line2_new\n"
    apply_unified_diff(ws, diff)
    assert (ws / "win.txt").read_bytes() == b"line1\r\nline2_new\r\n"

    (ws / "bin.dat").write_bytes(b"\x00\x01\x02hello\n")
    with pytest.raises(ToolError, match="бинарный"):
        apply_unified_diff(ws, "--- a/bin.dat\n+++ b/bin.dat\n@@ -1 +1 @@\n-hello\n+bye\n")


def _write_append_sentinel(path: Path) -> Path:
    path.write_bytes(b"KEEP\n")
    os.chmod(path, 0o644)
    return path


def _assert_append_sentinel_untouched(path: Path) -> None:
    assert path.read_bytes() == b"KEEP\n"
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o644


def test_safe_append_private_line_rejects_parent_escape_before_mutation(tmp_path: Path) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    outside = _write_append_sentinel(tmp_path / "outside.txt")
    with pytest.raises(ToolError):
        safe_append_private_line(pinned, "../outside.txt", "EVIL\n")
    _assert_append_sentinel_untouched(outside)


def test_safe_append_private_line_rejects_absolute_path_before_mutation(tmp_path: Path) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    outside = _write_append_sentinel(tmp_path / "outside.txt")
    with pytest.raises(ToolError):
        safe_append_private_line(pinned, str(outside), "EVIL\n")
    _assert_append_sentinel_untouched(outside)


def test_safe_append_private_line_rejects_intermediate_symlink_before_mutation(tmp_path: Path) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside = _write_append_sentinel(outside_dir / "outside.txt")
    (pinned / "escape").symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(ToolError):
        safe_append_private_line(pinned, "escape/outside.txt", "EVIL\n")
    _assert_append_sentinel_untouched(outside)
    assert [entry.name for entry in outside_dir.iterdir()] == ["outside.txt"]


def test_safe_append_private_line_single_name_appends_and_stays_0600(tmp_path: Path) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    target = pinned / "notes.jsonl"
    target.write_bytes(b"KEEP\n")
    os.chmod(target, 0o644)
    safe_append_private_line(pinned, "notes.jsonl", "APPENDED\n")
    assert target.read_bytes() == b"KEEP\nAPPENDED\n"
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    assert [entry.name for entry in pinned.iterdir()] == ["notes.jsonl"]


def test_safe_append_private_line_nested_relative_control_matches_safe_reader(tmp_path: Path) -> None:
    pinned = tmp_path / "pinned"
    pinned.mkdir()
    nested = pinned / "sub"
    nested.mkdir()
    target = nested / "notes.jsonl"
    target.write_bytes(b"KEEP\n")
    os.chmod(target, 0o644)
    safe_append_private_line(pinned, "sub/notes.jsonl", "NESTED\n")
    assert target.read_bytes() == b"KEEP\nNESTED\n"
    assert stat.S_IMODE(os.lstat(target).st_mode) == 0o600
    raw, digest, _ = safe_open_read_bytes(pinned, "sub/notes.jsonl")
    assert raw == b"KEEP\nNESTED\n"
    assert digest == sha256_bytes(raw)

