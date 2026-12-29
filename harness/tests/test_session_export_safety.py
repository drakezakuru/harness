"""D2 public-CLI and helper safety tests for private session reads and explicit export output."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
from pathlib import Path

import pytest

from sqwidix import cli
from sqwidix.cli import EXIT_USAGE, main
from sqwidix.port import ToolError
from sqwidix.session import SESSION_ID, SessionError
from sqwidix.session_export_guard import (
    InvalidSessionID,
    SessionExportGuardError,
    SourceChangedDuringRead,
    UnsafeExportOutput,
    UnsafeSessionSource,
    check_export_output,
    identity_key,
    read_session_journal,
    safe_write_export_text,
    validate_session_id,
)
from sqwidix.tui.chat_sessions import export_session_markdown, read_session_records_with_skips


def _dir(path: Path) -> Path:
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


def _private_session_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sid: str = "s-ok",
    raw: bytes | None = None,
    with_checkpoint: dict | None = None,
) -> dict[str, Path]:
    root = _dir(tmp_path / "private")
    home = _dir(root / "home")
    for var in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(home))
    ws = _dir(root / "ws")
    sessions = _dir(root / "sessions")
    sdir = _dir(sessions / sid)
    journal = sdir / "session.jsonl"
    if raw is None:
        raw = (
            b'{"kind":"start","task":"safe task","agent":"root"}\n'
            b'{"kind":"report","summary":"safe done","agent":"root","stop_reason":"finish","steps":1,"usd":0.0}\n'
        )
    journal.write_bytes(raw)
    os.chmod(journal, 0o600)
    if with_checkpoint is not None:
        checkpoint = sdir / "checkpoint.json"
        checkpoint.write_text(json.dumps(with_checkpoint), encoding="utf-8")
        os.chmod(checkpoint, 0o600)
    cfg = root / "config.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{sessions}"\n',
        encoding="utf-8",
    )
    os.chmod(cfg, 0o600)
    return {
        "root": root,
        "home": home,
        "ws": ws,
        "sessions": sessions,
        "sdir": sdir,
        "journal": journal,
        "cfg": cfg,
    }


def _invoke(argv: list[str], monkeypatch: pytest.MonkeyPatch | None = None) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    rc = main(argv, stdout=out, stderr=err, stdin=io.StringIO(""))
    return rc, out.getvalue(), err.getvalue()


def _dir_entries(path: Path) -> set[str]:
    return {item.name for item in path.iterdir()}


def test_validate_session_id_fullmatch_and_policy():
    assert validate_session_id("ok-1_A") == "ok-1_A"
    for bad in ("ok\n", "ok\r", "ok ", "ok/../x", "", ".", "../x", "a" * 65, "secrets", "credentials", "foo.session"):
        with pytest.raises(InvalidSessionID) as caught:
            validate_session_id(bad)
        assert isinstance(caught.value, ToolError)
        assert caught.value.code == "invalid_session_id"
    assert SESSION_ID.match("ok\n") is not None
    assert SESSION_ID.fullmatch("ok\n") is None


def test_export_rejects_newline_session_id_without_leaking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch, sid="ok\n")
    fixture["journal"].write_bytes(b'{"kind":"start","task":"NEWLINE_ID_MARKER"}\n')
    os.chmod(fixture["journal"], 0o600)

    rc, out, err = _invoke(["sessions", "export", "ok\n", "--config", str(fixture["cfg"])])
    assert rc == EXIT_USAGE and out == ""
    assert "NEWLINE_ID_MARKER" not in err and "ok\n" not in err
    assert "недопустимый id" in err

    rc_review, out_review, err_review = _invoke(
        ["review", "session", "ok\n", "--config", str(fixture["cfg"]), "--json"]
    )
    assert rc_review == EXIT_USAGE
    payload = json.loads(out_review)
    assert payload["type"] == "error" and payload["exit_code"] == EXIT_USAGE
    assert "NEWLINE_ID_MARKER" not in out_review and "NEWLINE_ID_MARKER" not in err_review
    assert "ok\n" not in err_review

    with pytest.raises(SessionError):
        read_session_records_with_skips(fixture["sessions"], "ok\n")
    with pytest.raises(ToolError):
        read_session_journal(fixture["sessions"], "ok\n")


def test_export_rejects_symlink_session_dir_and_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    outside_dir = _dir(fixture["root"] / "outside-dir")
    outside_file = outside_dir / "session.jsonl"
    outside_bytes = b'{"kind":"start","task":"OUTSIDE_DIR_MARKER"}\n'
    outside_file.write_bytes(outside_bytes)
    os.chmod(outside_file, 0o600)
    (fixture["sessions"] / "sym-dir").symlink_to(outside_dir, target_is_directory=True)

    rc, out, err = _invoke(["sessions", "export", "sym-dir", "--config", str(fixture["cfg"])])
    assert rc == EXIT_USAGE and out == ""
    assert "OUTSIDE_DIR_MARKER" not in out and "OUTSIDE_DIR_MARKER" not in err
    assert outside_file.read_bytes() == outside_bytes

    (fixture["sessions"] / "sym-file").mkdir(mode=0o700)
    os.chmod(fixture["sessions"] / "sym-file", 0o700)
    (fixture["sessions"] / "sym-file" / "session.jsonl").symlink_to(outside_file)
    rc2, out2, err2 = _invoke(["sessions", "export", "sym-file", "--config", str(fixture["cfg"])])
    assert rc2 == EXIT_USAGE and out2 == ""
    assert "OUTSIDE_DIR_MARKER" not in out2 and "OUTSIDE_DIR_MARKER" not in err2
    assert outside_file.read_bytes() == outside_bytes
    with pytest.raises(ToolError):
        export_session_markdown(fixture["sessions"], "sym-file")


def test_export_rejects_symlinked_base_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    moved = fixture["root"] / "moved-sessions"
    os.rename(fixture["sessions"], moved)
    (fixture["sessions"]).symlink_to(moved, target_is_directory=True)
    rc, out, err = _invoke(["sessions", "export", "s-ok", "--config", str(fixture["cfg"])])
    assert rc == EXIT_USAGE and out == ""
    assert "safe task" not in out and "safe task" not in err


def test_export_rejects_loose_modes_without_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    sdir, journal = fixture["sdir"], fixture["journal"]
    before = journal.read_bytes()

    os.chmod(sdir, 0o755)
    rc, out, _err = _invoke(["sessions", "export", "s-ok", "--config", str(fixture["cfg"])])
    assert rc == EXIT_USAGE and out == ""
    assert stat.S_IMODE(sdir.stat().st_mode) == 0o755
    assert journal.read_bytes() == before

    os.chmod(sdir, 0o700)
    os.chmod(journal, 0o644)
    rc2, out2, _err2 = _invoke(["sessions", "export", "s-ok", "--config", str(fixture["cfg"])])
    assert rc2 == EXIT_USAGE and out2 == ""
    assert stat.S_IMODE(journal.stat().st_mode) == 0o644
    assert journal.read_bytes() == before
    with pytest.raises(UnsafeSessionSource):
        export_session_markdown(fixture["sessions"], "s-ok")

    os.chmod(journal, 0o600)
    os.chmod(fixture["sessions"], 0o775)
    rc3, out3, _err3 = _invoke(["sessions", "export", "s-ok", "--config", str(fixture["cfg"])])
    assert rc3 == EXIT_USAGE and out3 == ""
    assert stat.S_IMODE(fixture["sessions"].stat().st_mode) == 0o775


def test_export_rejects_fifo_journal_without_blocking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    journal = fixture["journal"]
    journal.unlink()
    os.mkfifo(journal, 0o600)
    os.chmod(journal, 0o600)
    assert stat.S_ISFIFO(journal.stat().st_mode)
    rc, out, err = _invoke(["sessions", "export", "s-ok", "--config", str(fixture["cfg"])])
    assert rc == EXIT_USAGE and out == ""
    assert stat.S_ISFIFO(journal.stat().st_mode)
    assert "небезопасный" in err


def test_export_rejects_source_clobber_and_inside_source_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    sdir, journal = fixture["sdir"], fixture["journal"]
    before_digest = hashlib.sha256(journal.read_bytes()).hexdigest()

    for target in (journal, sdir / "out.md", sdir / "nested" / "out.md", sdir / "checkpoint.json"):
        rc, out, err = _invoke(
            ["sessions", "export", "s-ok", "-o", str(target), "--config", str(fixture["cfg"])]
        )
        assert rc == EXIT_USAGE and out == ""
        assert "небезопасный путь вывода" in err
        assert str(fixture["root"]) not in err and "safe task" not in err
    assert hashlib.sha256(journal.read_bytes()).hexdigest() == before_digest
    assert _dir_entries(sdir) == {"session.jsonl"}
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600


def test_export_output_guard_rejects_secret_vcs_and_unsafe_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    root, cfg = fixture["root"], fixture["cfg"]
    before_digest = hashlib.sha256(fixture["journal"].read_bytes()).hexdigest()

    for rel in (".env", ".env.local", ".git/config", "harness.toml", "id_rsa", "x.pem", "x.session"):
        target = root / rel
        rc, out, _err = _invoke(["sessions", "export", "s-ok", "-o", str(target), "--config", str(cfg)])
        assert rc == EXIT_USAGE and out == ""
        assert not target.exists()
    assert not (root / ".git").exists()

    victim = root / "victim.txt"
    victim.write_text("VICTIM_UNCHANGED", encoding="utf-8")
    os.chmod(victim, 0o600)
    symlink_target = root / "report-link.md"
    symlink_target.symlink_to(victim)
    rc, _out, err = _invoke(["sessions", "export", "s-ok", "-o", str(symlink_target), "--config", str(cfg)])
    assert rc == EXIT_USAGE and victim.read_text(encoding="utf-8") == "VICTIM_UNCHANGED"
    assert str(root) not in err

    dangling = root / "dangling.md"
    dangling.symlink_to(root / "does-not-exist")
    rc, _out, _err = _invoke(["sessions", "export", "s-ok", "-o", str(dangling), "--config", str(cfg)])
    assert rc == EXIT_USAGE and dangling.is_symlink() and not (root / "does-not-exist").exists()

    real_parent = _dir(root / "real-parent")
    parent_link = root / "parent-link"
    parent_link.symlink_to(real_parent, target_is_directory=True)
    rc, _out, _err = _invoke(
        ["sessions", "export", "s-ok", "-o", str(parent_link / "out.md"), "--config", str(cfg)]
    )
    assert rc == EXIT_USAGE and not (real_parent / "out.md").exists()

    hardlink_target = root / "hardlink.md"
    os.link(victim, hardlink_target)
    rc, _out, _err = _invoke(["sessions", "export", "s-ok", "-o", str(hardlink_target), "--config", str(cfg)])
    assert rc == EXIT_USAGE and victim.read_text(encoding="utf-8") == "VICTIM_UNCHANGED"
    assert hardlink_target.stat().st_ino == victim.stat().st_ino

    out_dir = _dir(root / "outdir")
    rc, _out, _err = _invoke(["sessions", "export", "s-ok", "-o", str(out_dir), "--config", str(cfg)])
    assert rc == EXIT_USAGE and out_dir.is_dir()

    fifo = root / "out.fifo"
    os.mkfifo(fifo, 0o600)
    os.chmod(fifo, 0o600)
    rc, _out, _err = _invoke(["sessions", "export", "s-ok", "-o", str(fifo), "--config", str(cfg)])
    assert rc == EXIT_USAGE and stat.S_ISFIFO(fifo.stat().st_mode)

    assert hashlib.sha256(fixture["journal"].read_bytes()).hexdigest() == before_digest
    assert _dir_entries(fixture["sdir"]) == {"session.jsonl"}
    assert "VICTIM_UNCHANGED" not in _err


def test_export_safe_new_and_existing_output_atomic_0600(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    root, cfg = fixture["root"], fixture["cfg"]
    expected = export_session_markdown(fixture["sessions"], "s-ok")

    new_path = root / "report.md"
    rc, out, err = _invoke(["sessions", "export", "s-ok", "-o", str(new_path), "--config", str(cfg)])
    assert rc == 0 and err == "" and "отчёт сохранён" in out
    assert new_path.read_text(encoding="utf-8") == expected
    assert stat.S_IMODE(new_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(fixture["journal"].stat().st_mode) == 0o600
    assert _dir_entries(root) == {"config.toml", "report.md", "sessions", "home", "ws"}

    existing = root / "existing.md"
    existing.write_text("OLD CONTENT", encoding="utf-8")
    os.chmod(existing, 0o644)
    rc2, out2, _err2 = _invoke(["sessions", "export", "s-ok", "-o", str(existing), "--config", str(cfg)])
    assert rc2 == 0 and "отчёт сохранён" in out2
    assert existing.read_text(encoding="utf-8") == expected
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600

    nested = root / "new-parent" / "deep" / "report.md"
    rc3, _out3, _err3 = _invoke(["sessions", "export", "s-ok", "-o", str(nested), "--config", str(cfg)])
    assert rc3 == 0 and nested.read_text(encoding="utf-8") == expected
    assert stat.S_IMODE(nested.stat().st_mode) == 0o600
    assert stat.S_IMODE(nested.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(nested.parent.parent.stat().st_mode) == 0o700


def test_export_stdout_and_json_flag_keep_markdown_and_redact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    synth_key = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    protected_text = "Authorization: Bearer " + synth_key
    raw = (
        json.dumps({"kind": "start", "task": "redaction task " + protected_text, "agent": "root"}).encode() + b"\n"
        + b'{broken RAW_DAMAGED_BODY_MARKER\n'
        + json.dumps({
            "kind": "report", "summary": "summary " + protected_text,
            "agent": "root", "stop_reason": "finish",
        }).encode() + b"\n"
    )
    fixture = _private_session_fixture(tmp_path, monkeypatch, raw=raw)
    before = fixture["journal"].read_bytes()
    expected = export_session_markdown(fixture["sessions"], "s-ok")
    assert synth_key not in expected
    assert "[секрет вырезан]" in expected
    assert "RAW_DAMAGED_BODY_MARKER" not in expected

    rc, out, err = _invoke(["sessions", "export", "s-ok", "--config", str(fixture["cfg"])])
    assert rc == 0 and err == "" and out == expected
    assert synth_key not in out and "RAW_DAMAGED_BODY_MARKER" not in out
    assert "Пропущено повреждённых строк: 1" in out

    rc_json, out_json, _ = _invoke(
        ["sessions", "export", "s-ok", "--json", "--config", str(fixture["cfg"])]
    )
    assert rc_json == 0 and out_json == expected
    assert not out_json.lstrip().startswith("{")
    assert fixture["journal"].read_bytes() == before
    assert stat.S_IMODE(fixture["journal"].stat().st_mode) == 0o600
    assert "report.md" not in _dir_entries(fixture["root"])
    assert _dir_entries(fixture["sdir"]) == {"session.jsonl"}


def test_journal_parser_physical_lf_sequences_utf8_and_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    raw = (
        b'{"kind":"start","task":"hello","agent":"root"}\n'
        b"\n"
        b"   \n"
        b'["not","a","dict"]\n'
        b'{broken RAW_BAD_BODY_MARKER\n'
        b'{"kind":"note","text":"bad\xffbyte"}\n'
        b'{"kind":"note","text":"sep \xe2\x80\xa8 and \xe2\x80\xa9 kept"}\n'
        b'{"kind":"note","text":"literal \xef\xbf\xbd valid","escaped":"\\ufffd"}\n'
        b'{"kind":"report","summary":"done","agent":"root","stop_reason":"finish"}\n'
        b'{"kind":"note","text":"truncated\xff'
    )
    fixture = _private_session_fixture(tmp_path, monkeypatch, raw=raw)
    journal = fixture["journal"]
    before_digest = hashlib.sha256(journal.read_bytes()).hexdigest()

    result = read_session_journal(fixture["sessions"], "s-ok")
    assert len(result.records) == 5
    assert result.skipped_lines == 3
    assert result.blank_lines == 2
    assert result.physical_lines == 10
    assert result.utf8_replaced_lines == 2
    assert result.record_seqs == (1, 6, 7, 8, 9)
    assert result.skipped_seqs == (4, 5, 10)
    assert result.utf8_replaced_seqs == (6, 10)
    assert result.bytes_read == len(raw)
    assert result.sha256 == before_digest
    assert result.changed_during_read is False
    assert result.source_identity.st_uid == os.geteuid()
    assert result.source_identity.st_size == len(raw)
    assert result.source_identity.st_atime_ns > 0
    assert stat.S_IMODE(result.source_identity.st_mode) == 0o600
    assert identity_key(result.source_identity) == identity_key(result.post_read_identity)
    assert result.path_identity is not None and identity_key(result.path_identity) == identity_key(result.source_identity)
    assert identity_key(result.session_dir_identity) == identity_key(os.stat(fixture["sdir"]))

    # U+2028/U+2029 inside the JSON string stay one valid row (LF-only physical split).
    assert result.records[2]["text"] == "sep \u2028 and \u2029 kept"
    # Raw literal U+FFFD and escaped \ufffd are valid UTF-8 and are not replacement counts.
    assert result.records[3]["text"] == "literal \ufffd valid"
    assert result.records[3]["escaped"] == "\ufffd"
    # Invalid UTF-8 in a syntactically valid JSON row is replaced for parsing but not skipped.
    assert result.records[1]["text"] == "bad\ufffdbyte"

    legacy, skipped = read_session_records_with_skips(fixture["sessions"], "s-ok")
    assert legacy == result.records and skipped == 3
    md = export_session_markdown(fixture["sessions"], "s-ok")
    assert "Пропущено повреждённых строк: 3" in md
    assert "sep \u2028 and \u2029 kept" in md
    assert "RAW_BAD_BODY_MARKER" not in md
    assert "truncated" not in md
    assert hashlib.sha256(journal.read_bytes()).hexdigest() == before_digest
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600


def test_journal_captures_changed_during_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    journal = fixture["journal"]
    original_read = os.read
    appended = {"done": False}

    def mutating_read(fd: int, n: int) -> bytes:
        chunk = original_read(fd, n)
        if not appended["done"] and chunk:
            appended["done"] = True
            with open(journal, "ab") as fh:
                fh.write(b'{"kind":"note","text":"late append"}\n')
        return chunk

    monkeypatch.setattr("sqwidix.session_export_guard.os.read", mutating_read)
    result = read_session_journal(fixture["sessions"], "s-ok")
    assert appended["done"] is True
    assert result.changed_during_read is True
    appended["done"] = False
    with pytest.raises(SourceChangedDuringRead):
        export_session_markdown(fixture["sessions"], "s-ok")


def test_export_cli_refuses_changed_source_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    journal = fixture["journal"]
    original_read = os.read
    appended = {"done": False}

    def mutating_read(fd: int, n: int) -> bytes:
        chunk = original_read(fd, n)
        if not appended["done"] and chunk:
            appended["done"] = True
            with open(journal, "ab") as fh:
                fh.write(b'{"kind":"note","text":"late append"}\n')
        return chunk

    monkeypatch.setattr("sqwidix.session_export_guard.os.read", mutating_read)
    target = fixture["root"] / "changed-report.md"
    rc, out, err = _invoke(
        ["sessions", "export", "s-ok", "-o", str(target), "--config", str(fixture["cfg"])]
    )
    assert rc == EXIT_USAGE and out == ""
    assert not target.exists()
    assert "изменён" in err


def test_safe_write_verifies_source_unchanged_before_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _private_session_fixture(tmp_path, monkeypatch)
    result = read_session_journal(fixture["sessions"], "s-ok")
    target = fixture["root"] / "verified-report.md"
    replacement = fixture["root"] / "replacement.jsonl"
    replacement.write_bytes(b'{"kind":"start","task":"changed"}\n')
    os.chmod(replacement, 0o600)
    os.replace(replacement, fixture["journal"])

    with pytest.raises(SourceChangedDuringRead):
        safe_write_export_text(
            target,
            "report",
            protected_session=(fixture["sessions"], "s-ok"),
            protected_dir_identity=(result.session_dir_identity.st_dev, result.session_dir_identity.st_ino),
            protected_file_identities=[(result.source_identity.st_dev, result.source_identity.st_ino)],
        )
    assert not target.exists()
    assert {p.name for p in fixture["root"].iterdir()} == {
        "config.toml", "home", "sessions", "ws",
    }
    assert {p.name for p in fixture["sdir"].iterdir()} == {"session.jsonl"}


def test_safe_write_failure_cleans_temp_and_keeps_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = _dir(tmp_path / "write")
    target = root / "existing.md"
    target.write_text("ORIGINAL", encoding="utf-8")
    os.chmod(target, 0o600)
    real_replace = os.replace

    def boom_replace(*args, **kwargs):
        raise OSError("simulated publish failure")

    monkeypatch.setattr("sqwidix.session_export_guard.os.replace", boom_replace)
    with pytest.raises(UnsafeExportOutput):
        safe_write_export_text(target, "NEW")
    assert target.read_text(encoding="utf-8") == "ORIGINAL"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert _dir_entries(root) == {"existing.md"}
    monkeypatch.setattr("sqwidix.session_export_guard.os.replace", real_replace)

    out = safe_write_export_text(target, "NEW")
    assert out == target
    assert target.read_text(encoding="utf-8") == "NEW"
    assert _dir_entries(root) == {"existing.md"}
