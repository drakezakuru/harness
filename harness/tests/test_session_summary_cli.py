"""Public CLI tests for opt-in `sessions export <id> --summary` in isolated private fixtures."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
from pathlib import Path

import pytest

from sqwidix import cli
from sqwidix.cli import EXIT_CONFLICT, EXIT_OK, EXIT_PARTIAL, EXIT_UNAVAILABLE, EXIT_USAGE, main
from sqwidix.session_summary import SCHEMA
from sqwidix.tui.chat_sessions import export_session_markdown

FP = "SHA256:" + ("A" * 43)


def _dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True)
    os.chmod(path, 0o700)
    return path


def _fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sid: str = "s-cli",
    journal: bytes | None = None,
    checkpoint: bytes | None = None,
) -> dict[str, Path]:
    root = _dir(tmp_path / "private-root")
    home = _dir(root / "home")
    for var in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(home))
    ws = _dir(root / "ws")
    sessions = _dir(root / "sessions")
    sdir = _dir(sessions / sid)
    journal_path = sdir / "session.jsonl"
    if journal is None:
        journal = (
            b'{"kind":"start","task":"cli task","agent":"root"}\n'
            b'{"kind":"report","summary":"cli done","agent":"root","stop_reason":"finish",'
            b'"partial":false,"aborted":false}\n'
        )
    journal_path.write_bytes(journal)
    os.chmod(journal_path, 0o600)
    if checkpoint is not None:
        cp = sdir / "checkpoint.json"
        cp.write_bytes(checkpoint)
        os.chmod(cp, 0o600)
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
        "journal": journal_path,
        "cfg": cfg,
    }


def _server_cfg(fixture: dict[str, Path], *, with_owner: bool = False) -> Path:
    cfg = fixture["root"] / "server.toml"
    owner = (
        '\n[owner]\napi_base = "https://127.0.0.1:1"\n'
        if with_owner else ""
    )
    cfg.write_text(
        f'[workspace]\nroot = "{fixture["ws"]}"\n[session]\ndir = "{fixture["sessions"]}"\n'
        f'[server]\nowner_id = "owner-1"\nserver_id = "srv-1"\nhost = "example.invalid"\n'
        f'port = 2222\nuser = "worker"\nworkspace = "/srv/project"\n'
        f'fingerprint = "{FP}"\nkey_ref = "local-key"\n{owner}',
        encoding="utf-8",
    )
    os.chmod(cfg, 0o600)
    return cfg


def _invoke(
    argv: list[str],
    *,
    owner_factory=None,
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()

    def boom_owner(_cfg):
        raise AssertionError("summary must not open an owner/provider/client")

    rc = main(
        argv,
        stdout=out,
        stderr=err,
        stdin=io.StringIO(""),
        owner_factory=owner_factory or boom_owner,
    )
    return rc, out.getvalue(), err.getvalue()


def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("summary must not create a network socket")

    monkeypatch.setattr("socket.socket", boom)
    monkeypatch.setattr("socket.create_connection", boom)


def test_cli_summary_stdout_markdown_json_and_no_implicit_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _no_network(monkeypatch)
    fixture = _fixture(tmp_path, monkeypatch)
    before = fixture["journal"].read_bytes()
    entries_before = {p.name for p in fixture["sdir"].iterdir()}
    root_before = {p.name for p in fixture["root"].iterdir()}

    rc, out, err = _invoke(["sessions", "export", "s-cli", "--summary", "--config", str(fixture["cfg"])])
    assert rc == EXIT_OK and err == ""
    assert out.startswith("# Session summary `s-cli`\n")
    assert "## Source" in out and "cli done" in out
    assert "No file was written unless -o was passed." in out
    assert "SESSION.md" not in out

    rc_json, out_json, err_json = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--json", "--config", str(fixture["cfg"])]
    )
    assert rc_json == EXIT_OK and err_json == ""
    assert out_json.endswith("\n") and out_json.count("\n") == 1
    payload = json.loads(out_json)
    assert payload["schema"] == SCHEMA and payload["version"] == 1
    assert payload["kind"] == "session.summary"
    assert payload["source"]["session_id"] == "s-cli"
    assert payload["state"]["last_report"]["summary"]["provenance"]["actor"] == "model_reported"
    assert payload["build"]["status"] == "unknown"
    assert payload["acceptance"]["status"] == "not_recorded"
    assert len(out_json.encode("utf-8")) <= 16384
    assert fixture["journal"].read_bytes() == before
    assert {p.name for p in fixture["sdir"].iterdir()} == entries_before
    assert {p.name for p in fixture["root"].iterdir()} == root_before
    assert not (fixture["root"] / "SESSION.md").exists()
    assert not (fixture["sdir"] / "SESSION.md").exists()


def test_cli_summary_explicit_output_private_atomic_identical_and_rerun(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _no_network(monkeypatch)
    monkeypatch.setattr("sqwidix.session_summary.time.strftime", lambda *_args: "2026-12-29T00:00:00Z")
    fixture = _fixture(tmp_path, monkeypatch)
    cfg = str(fixture["cfg"])
    _, expected_md, _ = _invoke(["sessions", "export", "s-cli", "--summary", "--config", cfg])
    _, expected_json, _ = _invoke(["sessions", "export", "s-cli", "--summary", "--json", "--config", cfg])
    before = fixture["journal"].read_bytes()

    md_out = fixture["root"] / "summary.md"
    rc, out, err = _invoke(
        ["sessions", "export", "s-cli", "--summary", "-o", str(md_out), "--config", cfg]
    )
    assert rc == EXIT_OK and out == "" and err == ""
    assert md_out.read_bytes() == expected_md.encode("utf-8")
    assert stat.S_IMODE(md_out.stat().st_mode) == 0o600
    assert str(fixture["root"]) not in out and str(fixture["root"]) not in err

    json_out = fixture["root"] / "summary.json"
    rc2, out2, err2 = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--json", "-o", str(json_out), "--config", cfg]
    )
    assert rc2 == EXIT_OK and out2 == "" and err2 == ""
    assert json_out.read_bytes() == expected_json.encode("utf-8")
    assert json.loads(json_out.read_text(encoding="utf-8"))["schema"] == SCHEMA
    assert stat.S_IMODE(json_out.stat().st_mode) == 0o600

    # Repeat regeneration over an existing owner-selected target; atomic 0600.
    os.chmod(md_out, 0o644)
    md_out.write_text("OLD", encoding="utf-8")
    rc3, out3, _ = _invoke(
        ["sessions", "export", "s-cli", "--summary", "-o", str(md_out), "--config", cfg]
    )
    assert rc3 == EXIT_OK and out3 == ""
    assert md_out.read_text(encoding="utf-8") == expected_md
    assert stat.S_IMODE(md_out.stat().st_mode) == 0o600
    assert fixture["journal"].read_bytes() == before
    assert {p.name for p in fixture["sdir"].iterdir()} == {"session.jsonl"}
    assert not (fixture["root"] / "SESSION.md").exists()
    assert not (fixture["sdir"] / "SESSION.md").exists()
    # -o was explicit and no temporary files remain.
    assert {p.name for p in fixture["root"].iterdir()} == {
        "config.toml", "home", "ws", "sessions", "summary.md", "summary.json",
    }


def test_cli_summary_errors_exit2_no_output_no_file_and_json_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _no_network(monkeypatch)
    fixture = _fixture(tmp_path, monkeypatch)
    cfg = str(fixture["cfg"])
    journal = fixture["journal"]
    before = journal.read_bytes()
    before_entries = {p.name for p in fixture["sdir"].iterdir()}

    # Missing / invalid session id.
    for sid in ("missing-id", "bad\nid", "../x"):
        rc, out, err = _invoke(["sessions", "export", sid, "--summary", "--config", cfg])
        assert rc == EXIT_USAGE and out == ""
        assert "cli task" not in err and str(fixture["root"]) not in err
        rc_json, out_json, _ = _invoke(
            ["sessions", "export", sid, "--summary", "--json", "--config", cfg]
        )
        assert rc_json == EXIT_USAGE
        payload = json.loads(out_json)
        assert payload["type"] == "error" and payload["exit_code"] == EXIT_USAGE
        assert payload["code"] in ("invalid_session_id", "session_not_found")
        assert "cli task" not in out_json and str(fixture["root"]) not in out_json

    # Unsafe output paths: secret/VCS, source dir, source journal, symlink, hardlink, directory, FIFO.
    victim = fixture["root"] / "victim.txt"
    victim.write_text("VICTIM", encoding="utf-8")
    os.chmod(victim, 0o600)
    link = fixture["root"] / "link.md"
    link.symlink_to(victim)
    hard = fixture["root"] / "hard.md"
    os.link(victim, hard)
    out_dir = _dir(fixture["root"] / "outdir")
    fifo = fixture["root"] / "out.fifo"
    os.mkfifo(fifo, 0o600)
    os.chmod(fifo, 0o600)

    unsafe_targets = [
        fixture["root"] / ".env",
        fixture["root"] / ".git" / "config",
        fixture["sdir"] / "out.md",
        journal,
        fixture["sdir"] / "checkpoint.json",
        link,
        hard,
        out_dir,
        fifo,
    ]
    for target in unsafe_targets:
        rc, out, err = _invoke(
            ["sessions", "export", "s-cli", "--summary", "-o", str(target), "--config", cfg]
        )
        assert rc == EXIT_USAGE and out == ""
        assert str(fixture["root"]) not in err and "cli task" not in err
        if target.is_symlink():
            assert target.is_symlink() and victim.read_text(encoding="utf-8") == "VICTIM"
        if target == hard:
            assert victim.read_text(encoding="utf-8") == "VICTIM"
        if target == fifo:
            assert stat.S_ISFIFO(target.stat().st_mode)
    assert journal.read_bytes() == before
    assert {p.name for p in fixture["sdir"].iterdir()} == before_entries
    assert not (fixture["root"] / ".env").exists()
    assert not (fixture["root"] / ".git").exists()

    # JSON error with -o unsafe: no file, JSON error object only.
    rc_empty, out_empty, _ = _invoke(
        ["sessions", "export", "s-cli", "--summary", "-o", "", "--config", cfg]
    )
    assert rc_empty == EXIT_USAGE and out_empty == ""
    bad_out = fixture["root"] / "bad.md"
    rc, out, _ = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--json", "-o", str(fixture["sdir"] / "x.md"), "--config", cfg]
    )
    assert rc == EXIT_USAGE and not bad_out.exists()
    payload = json.loads(out)
    assert payload["type"] == "error" and payload["exit_code"] == EXIT_USAGE
    assert payload["code"] in ("unsafe_output_path", "unsafe_session_source")
    assert str(fixture["root"]) not in out


def test_cli_summary_errors_private_modes_fifo_changed_and_server_early(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _no_network(monkeypatch)
    fixture = _fixture(tmp_path, monkeypatch)
    cfg = str(fixture["cfg"])
    # Loose mode is refused without repair and without summary/file.
    os.chmod(fixture["journal"], 0o644)
    rc, out, err = _invoke(["sessions", "export", "s-cli", "--summary", "--config", cfg])
    assert rc == EXIT_USAGE and out == "" and "cli task" not in err
    assert stat.S_IMODE(fixture["journal"].stat().st_mode) == 0o644
    os.chmod(fixture["journal"], 0o600)

    # Server-configured profile without --offline: exit 4 before env.owner/socket/source open.
    server_cfg = _server_cfg(fixture, with_owner=True)
    source_opens = {"count": 0}
    original_open = cli.read_session_snapshot.__globals__["_open_private_session_dir"]

    def boom_source(*_args, **_kwargs):
        source_opens["count"] += 1
        raise AssertionError("server summary must not open source")

    monkeypatch.setattr("sqwidix.session_summary._open_private_session_dir", boom_source)
    rc_s, out_s, err_s = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--json", "--config", str(server_cfg)]
    )
    assert rc_s == EXIT_UNAVAILABLE and source_opens["count"] == 0
    payload = json.loads(out_s)
    assert payload["type"] == "error" and payload["code"] == "unavailable"
    assert payload["exit_code"] == EXIT_UNAVAILABLE
    assert "offline" in payload["message"].lower() or "--offline" in payload["message"]
    assert str(fixture["root"]) not in out_s and str(fixture["root"]) not in err_s
    assert "cli task" not in out_s and "cli task" not in err_s

    # Legacy/incomplete [server] without [owner] still returns 4 (no local fallback).
    server_no_owner = _server_cfg(fixture, with_owner=False)
    rc_s2, out_s2, _ = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--config", str(server_no_owner)]
    )
    assert rc_s2 == EXIT_UNAVAILABLE and out_s2 == "" and source_opens["count"] == 0

    # Server summary with -o: no file, same early 4.
    out_path = fixture["root"] / "never.md"
    rc_s3, out_s3, _ = _invoke(
        ["sessions", "export", "s-cli", "--summary", "-o", str(out_path), "--config", str(server_cfg)]
    )
    assert rc_s3 == EXIT_UNAVAILABLE and out_s3 == "" and not out_path.exists()
    assert source_opens["count"] == 0

    # Bad arguments/output still exit 2 before server unavailable (precedence 2 > 4).
    rc_bad, out_bad, _ = _invoke(
        ["sessions", "export", "bad\nid", "--summary", "--config", str(server_cfg)]
    )
    assert rc_bad == EXIT_USAGE and out_bad == "" and source_opens["count"] == 0
    rc_bad_out, out_bad_out, _ = _invoke(
        ["sessions", "export", "s-cli", "--summary", "-o", str(fixture["root"] / ".env"),
         "--config", str(server_cfg)]
    )
    assert rc_bad_out == EXIT_USAGE and out_bad_out == "" and not (fixture["root"] / ".env").exists()
    assert source_opens["count"] == 0

    # --offline enables local read with the same server profile.
    monkeypatch.setattr("sqwidix.session_summary._open_private_session_dir", original_open)
    rc_off, out_off, err_off = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--offline", "--config", str(server_cfg)]
    )
    assert rc_off == EXIT_OK and out_off.startswith("# Session summary `s-cli`") and err_off == ""

    # Missing/invalid explicit config remains exit 2; no owner/socket/source.
    missing_cfg = fixture["root"] / "missing.toml"
    rc_cfg, out_cfg, _ = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--json", "--config", str(missing_cfg)]
    )
    assert rc_cfg == EXIT_USAGE and out_cfg == "" and source_opens["count"] == 0


def test_cli_summary_corrupt_checkpoint_utf8_and_changed_exit_codes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _no_network(monkeypatch)
    clean = _fixture(tmp_path / "clean", monkeypatch, sid="s-clean")
    rc0, out0, err0 = _invoke(["sessions", "export", "s-clean", "--summary", "--json", "--config", str(clean["cfg"])])
    assert rc0 == EXIT_OK and err0 == ""
    assert json.loads(out0)["source"]["staleness"] == "snapshot"

    raw = (
        b'{"kind":"start","task":"degraded","agent":"root"}\n'
        b'{broken RAW_BAD_BODY_MARKER\n'
        b'{"kind":"note","text":"bad\xffbyte"}\n'
        b'{"kind":"report","summary":"still shown","agent":"root","stop_reason":"finish",'
        b'"partial":false,"aborted":false}\n'
    )
    corrupt = _fixture(
        tmp_path / "corrupt",
        monkeypatch,
        sid="s-corrupt",
        journal=raw,
        checkpoint=b"{not-valid-json",
    )
    rc1, out1, err1 = _invoke(
        ["sessions", "export", "s-corrupt", "--summary", "--json", "--config", str(corrupt["cfg"])]
    )
    assert rc1 == EXIT_PARTIAL and err1 == ""
    payload = json.loads(out1)
    assert payload["source"]["journal"]["skipped_lines"] == 1
    assert payload["source"]["journal"]["utf8_replaced_lines"] == 1
    assert payload["source"]["checkpoint"]["status"] == "invalid"
    assert payload["source"]["checkpoint"]["error"] == "invalid_json"
    assert payload["source"]["staleness"] == "snapshot"
    assert "RAW_BAD_BODY_MARKER" not in out1 and "RAW_BAD_BODY_MARKER" not in err1
    out_file = corrupt["root"] / "degraded.md"
    rc1f, out1f, err1f = _invoke(
        ["sessions", "export", "s-corrupt", "--summary", "-o", str(out_file), "--config", str(corrupt["cfg"])]
    )
    assert rc1f == EXIT_PARTIAL and out1f == "" and err1f == ""
    assert out_file.exists() and stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert "checkpoint.json status=invalid" in out_file.read_text(encoding="utf-8")

    # changed during read (same inode append) -> exit 3 overrides partial 1; summary marked stale.
    changed_file = corrupt["journal"]
    cp_file = corrupt["sdir"] / "checkpoint.json"
    real_read = os.read
    done = {"value": False}
    journal_inode = changed_file.stat().st_ino

    def mutating_read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        try:
            ino = os.fstat(fd).st_ino
        except OSError:
            ino = -1
        if ino == journal_inode and chunk and not done["value"]:
            done["value"] = True
            with open(changed_file, "ab") as fh:
                fh.write(b'{"kind":"note","text":"late"}\n')
        return chunk

    monkeypatch.setattr(os, "read", mutating_read)
    rc3, out3, err3 = _invoke(
        ["sessions", "export", "s-corrupt", "--summary", "--json", "--config", str(corrupt["cfg"])]
    )
    monkeypatch.setattr(os, "read", real_read)
    assert done["value"] is True
    assert rc3 == EXIT_CONFLICT and err3 == ""
    payload3 = json.loads(out3)
    assert payload3["source"]["source_changed_during_read"] is True
    assert payload3["source"]["staleness"] == "changed_during_read"
    stale_file = corrupt["root"] / "stale.json"
    done["value"] = False
    monkeypatch.setattr(os, "read", mutating_read)
    rc3f, out3f, err3f = _invoke(
        ["sessions", "export", "s-corrupt", "--summary", "--json", "-o", str(stale_file),
         "--config", str(corrupt["cfg"])]
    )
    monkeypatch.setattr(os, "read", real_read)
    assert rc3f == EXIT_CONFLICT and out3f == "" and err3f == ""
    assert stale_file.exists() and stat.S_IMODE(stale_file.stat().st_mode) == 0o600
    assert json.loads(stale_file.read_text(encoding="utf-8"))["source"]["staleness"] == "changed_during_read"
    assert cp_file.exists()


def test_default_export_review_and_preexisting_session_md_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _no_network(monkeypatch)
    fixture = _fixture(tmp_path, monkeypatch)
    cfg = str(fixture["cfg"])
    session_md = fixture["sdir"] / "SESSION.md"
    session_md.write_text("PREEXISTING_SESSION_MD_MARKER", encoding="utf-8")
    os.chmod(session_md, 0o600)
    workspace_md = fixture["ws"] / "SESSION.md"
    workspace_md.write_text("WORKSPACE_SESSION_MD_MARKER", encoding="utf-8")
    os.chmod(workspace_md, 0o600)
    before_md = session_md.read_bytes()
    before_ws_md = workspace_md.read_bytes()

    # Default export (and its historical ignored --json) stays full Markdown.
    expected = export_session_markdown(fixture["sessions"], "s-cli")
    rc_def, out_def, err_def = _invoke(["sessions", "export", "s-cli", "--config", cfg])
    assert rc_def == EXIT_OK and err_def == "" and out_def == expected
    assert out_def.startswith("# Отчёт сессии `s-cli`")
    assert "PREEXISTING_SESSION_MD_MARKER" not in out_def
    rc_json, out_json, _ = _invoke(["sessions", "export", "s-cli", "--json", "--config", cfg])
    assert rc_json == EXIT_OK and out_json == expected and not out_json.lstrip().startswith("{")

    # review session remains the same local report and creates no summary or SESSION.md.
    rc_rev, out_rev, err_rev = _invoke(["review", "session", "s-cli", "--config", cfg])
    assert rc_rev == EXIT_OK and err_rev == ""
    assert out_rev.startswith("# Отчёт сессии `s-cli`")
    assert "PREEXISTING_SESSION_MD_MARKER" not in out_rev

    # --summary never reads or rewrites pre-existing SESSION.md.
    rc_sum, out_sum, _ = _invoke(["sessions", "export", "s-cli", "--summary", "--config", cfg])
    assert rc_sum == EXIT_OK and out_sum.startswith("# Session summary `s-cli`")
    assert "PREEXISTING_SESSION_MD_MARKER" not in out_sum
    assert "WORKSPACE_SESSION_MD_MARKER" not in out_sum
    assert session_md.read_bytes() == before_md
    assert workspace_md.read_bytes() == before_ws_md
    assert {p.name for p in fixture["sdir"].iterdir()} == {"session.jsonl", "SESSION.md"}
    assert not (fixture["root"] / "SESSION.md").exists()

    # Existing sessions show/list/card parsing still works.
    rc_show, out_show, _ = _invoke(["sessions", "show", "s-cli", "--config", cfg])
    assert rc_show == EXIT_OK and "cli task" in out_show
    rc_card, out_card, _ = _invoke(["sessions", "card", "s-cli", "--json", "--config", cfg])
    assert rc_card == EXIT_USAGE and json.loads(out_card)["code"] == "summary_card_missing"


def test_cli_summary_closed_output_streams_do_not_crash_or_create_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _no_network(monkeypatch)
    fixture = _fixture(tmp_path, monkeypatch)
    cfg = str(fixture["cfg"])

    class ClosedStream(io.StringIO):
        def write(self, *_args, **_kwargs):
            raise ValueError("I/O operation on closed file")

        def flush(self):
            raise ValueError("I/O operation on closed file")

    def boom_owner(_cfg):
        raise AssertionError("summary must not open an owner/provider/client")

    target = fixture["root"] / "closed-target.md"
    err = io.StringIO()
    rc = main(
        ["sessions", "export", "bad\nid", "--summary", "--json", "-o", str(target), "--config", cfg],
        stdout=ClosedStream(),
        stderr=err,
        stdin=io.StringIO(""),
        owner_factory=boom_owner,
    )
    assert rc == EXIT_USAGE and not target.exists()

    err_closed = ClosedStream()
    out = io.StringIO()
    rc2 = main(
        ["sessions", "export", "bad\nid", "--summary", "--config", cfg],
        stdout=out,
        stderr=err_closed,
        stdin=io.StringIO(""),
        owner_factory=boom_owner,
    )
    assert rc2 == EXIT_USAGE and out.getvalue() == ""

    out_closed = ClosedStream()
    err2 = io.StringIO()
    rc3 = main(
        ["sessions", "export", "s-cli", "--summary", "--config", cfg],
        stdout=out_closed,
        stderr=err2,
        stdin=io.StringIO(""),
        owner_factory=boom_owner,
    )
    assert rc3 == EXIT_USAGE
    assert fixture["journal"].read_bytes()
    assert {p.name for p in fixture["sdir"].iterdir()} == {"session.jsonl"}
    assert {p.name for p in fixture["root"].iterdir()} == {"config.toml", "home", "ws", "sessions"}


def test_cli_summary_stale_replaced_source_still_writes_marked_file_outside_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _no_network(monkeypatch)
    fixture = _fixture(tmp_path, monkeypatch)
    cfg = str(fixture["cfg"])
    journal = fixture["journal"]
    real_read = os.read
    replaced = {"done": False}
    inode = journal.stat().st_ino

    def replacing_read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        try:
            ino = os.fstat(fd).st_ino
        except OSError:
            ino = -1
        if ino == inode and chunk and not replaced["done"]:
            replaced["done"] = True
            new_file = fixture["root"] / "replacement.jsonl"
            new_file.write_bytes(journal.read_bytes())
            os.chmod(new_file, 0o600)
            os.replace(new_file, journal)
        return chunk

    monkeypatch.setattr(os, "read", replacing_read)
    out_file = fixture["root"] / "stale-replaced.json"
    rc, out, err = _invoke(
        ["sessions", "export", "s-cli", "--summary", "--json", "-o", str(out_file), "--config", cfg]
    )
    monkeypatch.setattr(os, "read", real_read)
    assert replaced["done"] is True
    assert rc == EXIT_CONFLICT and out == "" and err == ""
    assert out_file.exists() and stat.S_IMODE(out_file.stat().st_mode) == 0o600
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["source"]["staleness"] == "changed_during_read"
    assert payload["source"]["source_changed_during_read"] is True
    # Source path itself was not replaced by our output file and remains private.
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    assert {p.name for p in fixture["sdir"].iterdir()} == {"session.jsonl"}


def test_cli_summary_json_structural_integrity_uri_path_pem_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _no_network(monkeypatch)
    monkeypatch.setattr("sqwidix.session_summary.time.strftime", lambda *_args: "2026-12-29T00:00:00Z")
    cp = json.dumps({
        "version": 3, "goal": "g", "finished": False, "stop_reason": "finish",
        "aborted": False, "abort_effect": "none", "phase": "build", "step": 1,
        "write_seq": 0, "pending_questions": [], "model_route": "main",
    }).encode()

    def run_json(root: Path, sid: str, records: list[dict]) -> tuple[dict, bytes, str]:
        fixture = _fixture(
            root, monkeypatch, sid=sid,
            journal=b"".join(json.dumps(r, ensure_ascii=False).encode("utf-8") + b"\n" for r in records),
            checkpoint=cp,
        )
        cfg = str(fixture["cfg"])
        rc, out, err = _invoke(["sessions", "export", sid, "--summary", "--json", "--config", cfg])
        assert rc == EXIT_OK and err == ""
        parsed = json.loads(out)
        out_file = fixture["root"] / "summary.json"
        rc_file, stdout_file, err_file = _invoke(
            ["sessions", "export", sid, "--summary", "--json", "-o", str(out_file), "--config", cfg]
        )
        assert rc_file == EXIT_OK and stdout_file == "" and err_file == ""
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
        file_bytes = out_file.read_bytes()
        assert file_bytes == out.encode("utf-8")
        parsed_file = json.loads(file_bytes.decode("utf-8"))
        assert parsed_file == parsed
        return parsed, file_bytes, out

    # Exact reviewer URI boundary: fields must remain strings, JSON strict on stdout and -o.
    uri_payload, uri_bytes, _ = run_json(
        tmp_path / "uri",
        "s-uri",
        [
            {"kind": "start", "task": "http://", "agent": "root"},
            {"kind": "report", "summary": "a@b", "agent": "root",
             "stop_reason": "finish", "partial": False, "aborted": False},
        ],
    )
    assert uri_payload["goal"]["alternate"]["value"] == "http://"
    assert uri_payload["goal"]["alternate"]["reason"] is None
    assert uri_payload["state"]["last_report"]["summary"]["value"] == "a@b"
    assert b"http://" in uri_bytes and b"a@b" in uri_bytes
    assert uri_payload["state"]["last_report"]["summary"]["status"] == "present"

    # Split PEM markers and path/URI/cookie-like boundaries must not corrupt JSON.
    # Synthetic markers are assembled at runtime so repository secret scanning does
    # not mistake this test source for real credential material.
    pem_begin = "-----BEGIN " + "PRIVATE KEY-----"
    pem_end = "-----END " + "PRIVATE KEY-----"
    secret_material = "MIIE" + "SECRETKEYMATERIAL"
    split_payload, split_bytes, _ = run_json(
        tmp_path / "split-pem",
        "s-split",
        [
            {"kind": "start", "task": pem_begin, "agent": "root"},
            {"kind": "report", "summary": pem_end + " /private/path a@b",
             "agent": "root", "stop_reason": "finish", "partial": False, "aborted": False},
        ],
    )
    assert split_payload["goal"]["alternate"]["value"] == pem_begin
    assert split_payload["state"]["last_report"]["summary"]["value"].startswith(pem_end)
    assert pem_begin.encode() in split_bytes
    assert pem_end.encode() in split_bytes

    # Complete secrets inside individual fields are strictly redacted before JSON
    # encoding; no post-serialization regex touches JSON structure.
    uri_note = (
        "http://user:" + "supersecret" + "@example.invalid/path "
        + "Coo" + "kie: " + "sessionid=" + "SECRETCOOKIE"
    )
    secret_payload, secret_bytes, secret_text = run_json(
        tmp_path / "redacted-fields",
        "s-secret",
        [
            {"kind": "start",
             "task": pem_begin + "\n" + secret_material + "\n" + pem_end,
             "agent": "root"},
            {"kind": "step", "agent": "root", "step": 1, "action": "read", "note": uri_note},
            {"kind": "report", "summary": "done", "agent": "root",
             "stop_reason": "finish", "partial": False, "aborted": False},
        ],
    )
    for leaked in (secret_material, "supersecret", "SECRETCOOKIE"):
        assert leaked not in secret_text and leaked.encode() not in secret_bytes
    assert "[секрет вырезан]" in secret_text
    redacted_url = "http://" + "[секрет вырезан]" + "@example.invalid/path"
    assert redacted_url in secret_text
    assert secret_payload["state"]["last_step"]["status"] == "present"
    note_value = secret_payload["state"]["last_step"]["value"]["note"]
    assert isinstance(note_value, str)
    assert "[секрет вырезан]" in note_value
    assert isinstance(secret_payload["goal"]["alternate"]["value"], str)
    assert secret_payload["goal"]["alternate"]["value"] is not None


def test_cli_summary_server_early_unavailable_survives_closed_streams_and_creates_no_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _no_network(monkeypatch)
    fixture = _fixture(tmp_path, monkeypatch)
    server_cfg = _server_cfg(fixture, with_owner=True)
    before_entries = {p.name for p in fixture["root"].iterdir()}
    source_opens = {"count": 0}
    original_open = cli.read_session_snapshot.__globals__["_open_private_session_dir"]

    def boom_source(*_args, **_kwargs):
        source_opens["count"] += 1
        raise AssertionError("server summary must not open source")

    monkeypatch.setattr("sqwidix.session_summary._open_private_session_dir", boom_source)

    class ClosedStream(io.StringIO):
        def write(self, *_args, **_kwargs):
            raise ValueError("I/O operation on closed file")

        def flush(self):
            raise ValueError("I/O operation on closed file")

    def boom_owner(_cfg):
        raise AssertionError("server summary must not open owner client")

    cases = [
        (io.StringIO(), ClosedStream(), []),
        (ClosedStream(), io.StringIO(), ["--json"]),
        (io.StringIO(), ClosedStream(), ["--json"]),
        (ClosedStream(), ClosedStream(), []),
        (ClosedStream(), ClosedStream(), ["--json"]),
    ]
    for out, err, extra in cases:
        argv = ["sessions", "export", "s-cli", "--summary", "--config", str(server_cfg)] + extra
        rc = main(argv, stdout=out, stderr=err, stdin=io.StringIO(""), owner_factory=boom_owner)
        assert rc == EXIT_UNAVAILABLE
        if extra and isinstance(out, io.StringIO) and not isinstance(out, ClosedStream):
            payload = json.loads(out.getvalue())
            assert payload["type"] == "error" and payload["code"] == "unavailable"
            assert payload["exit_code"] == EXIT_UNAVAILABLE
        if not extra and isinstance(err, io.StringIO) and not isinstance(err, ClosedStream):
            assert "недоступно" in err.getvalue()

    # Open streams keep the exact existing unavailable behavior.
    open_out, open_err = io.StringIO(), io.StringIO()
    rc_open = main(
        ["sessions", "export", "s-cli", "--summary", "--json", "--config", str(server_cfg)],
        stdout=open_out,
        stderr=open_err,
        stdin=io.StringIO(""),
        owner_factory=boom_owner,
    )
    assert rc_open == EXIT_UNAVAILABLE
    assert "недоступно" in open_err.getvalue()
    assert json.loads(open_out.getvalue())["code"] == "unavailable"

    # Rejected server -o must not create target, parents, or any other files.
    nested = fixture["root"] / "never-parent" / "deep" / "summary.md"
    rc_nested = main(
        ["sessions", "export", "s-cli", "--summary", "-o", str(nested), "--config", str(server_cfg)],
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        stdin=io.StringIO(""),
        owner_factory=boom_owner,
    )
    assert rc_nested == EXIT_UNAVAILABLE and not nested.exists()
    assert not (fixture["root"] / "never-parent").exists()
    assert source_opens["count"] == 0
    assert {p.name for p in fixture["root"].iterdir()} == before_entries
    assert {p.name for p in fixture["sdir"].iterdir()} == {"session.jsonl"}
    monkeypatch.setattr("sqwidix.session_summary._open_private_session_dir", original_open)


def test_cli_summary_malformed_typed_fields_public_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _no_network(monkeypatch)
    records = [
        {"kind": "start", "task": "typed cli goal", "agent": "root"},
        {"kind": "step", "agent": 123, "step": "bad", "action": {"x": 1}, "note": ["bad"]},
        {"kind": "report", "agent": "root", "summary": 123, "stop_reason": 456,
         "partial": "yes", "aborted": "no"},
        {"kind": "model_fallback", "requested_model": 123,
         "model_fallback": {"actual_model": ["bad"], "reason": 5}},
    ]
    fixture = _fixture(
        tmp_path, monkeypatch, sid="s-typed-cli",
        journal=b"".join(json.dumps(r, ensure_ascii=False).encode("utf-8") + b"\n" for r in records),
    )
    rc, out, err = _invoke(
        ["sessions", "export", "s-typed-cli", "--summary", "--json", "--config", str(fixture["cfg"])]
    )
    assert rc == EXIT_OK and err == ""
    payload = json.loads(out)
    assert payload["state"]["last_report"]["status"] == "present"
    assert payload["state"]["last_report"]["finish_type"] == "unknown"
    for key in ("summary", "stop_reason", "partial", "aborted"):
        assert payload["state"]["last_report"][key]["status"] == "invalid"
        assert payload["state"]["last_report"][key]["value"] is None
    assert payload["state"]["last_step"]["status"] == "invalid"
    assert payload["state"]["last_step"]["value"] is None
    assert payload["model"]["status"] == "invalid"
    assert payload["model"]["observed"]["status"] == "invalid"
    assert payload["model"]["observed"]["value"] is None
    md_rc, md_out, md_err = _invoke(
        ["sessions", "export", "s-typed-cli", "--summary", "--config", str(fixture["cfg"])]
    )
    assert md_rc == EXIT_OK and md_err == ""
    assert "finish_type=unknown" in md_out
    assert "last step: invalid" in md_out
    assert "model: invalid" in md_out
