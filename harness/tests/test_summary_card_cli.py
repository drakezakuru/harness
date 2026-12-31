"""S133-11 / I1-CARD-CLI: tests for `sqwidix sessions card <session_id> [--json|--html]`."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeBridge, FakeModel, act, make_deps
from sqwidix.cli import EXIT_UNAVAILABLE, EXIT_USAGE, main
from sqwidix.summary_cards import MAX_CARD_BYTES, SUMMARY_CARD_FILENAME, card_from_finish, card_to_json


class _HTMLInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        self.attrs.extend((k.lower(), v) for k, v in attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        self.attrs.extend((k.lower(), v) for k, v in attrs)


def _write_local_cfg(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    cfg = tmp_path / "local.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\n',
        encoding="utf-8",
    )
    return cfg


def _write_server_owner_cfg(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(b"card-cli-test-key").digest()).decode("ascii").rstrip("=")
    cfg = tmp_path / "server.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\n'
        f'[server]\nowner_id = "owner-1"\nserver_id = "srv-1"\nhost = "203.0.113.10"\n'
        f'port = 2222\nuser = "worker"\nworkspace = "/srv/project"\n'
        f'fingerprint = "{fp}"\nkey_ref = "local-key"\n'
        f'[owner]\napi_base = "https://owner.invalid"\n',
        encoding="utf-8",
    )
    return cfg


def _write_card(sessions_dir: Path, sid: str, card: dict[str, Any]) -> Path:
    sdir = sessions_dir / sid
    sdir.mkdir(parents=True, exist_ok=True)
    card_path = sdir / SUMMARY_CARD_FILENAME
    card_path.write_text(card_to_json(card), encoding="utf-8")
    return card_path


def test_sessions_card_missing_returns_nonzero_and_code(tmp_path: Path, capsys) -> None:
    cfg = _write_local_cfg(tmp_path)
    (tmp_path / "sessions" / "sess-no-card").mkdir(parents=True)

    rc = main(["sessions", "card", "sess-no-card", "--config", str(cfg)])
    captured = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "summary_card_missing" in captured.err
    assert captured.out == ""

    rc_json = main(["sessions", "card", "missing-session", "--json", "--config", str(cfg)])
    captured_json = capsys.readouterr()
    assert rc_json == EXIT_USAGE
    assert "summary_card_missing" in captured_json.err
    payload = json.loads(captured_json.out)
    assert payload["type"] == "error"
    assert payload["code"] == "summary_card_missing"


def test_sessions_card_json_default_and_flag_roundtrip(tmp_path: Path, capsys) -> None:
    cfg = _write_local_cfg(tmp_path)
    card = card_from_finish(
        {
            "summary": "Implemented CLI card reader",
            "limitations": ["No live web preview"],
            "assumptions": ["Local sessions only"],
            "report": {
                "changes": ["cli.py", "cli_parser.py"],
                "evidence": ["pytest ok"],
                "kpis": [{"label": "files", "value": 2}],
                "table": {"columns": ["File", "Action"], "rows": [["cli.py", "edited"]]},
            },
        },
        {"steps": 3, "usd": 0.01},
        "sess-ok",
        seconds=4.5,
        generated_at="2026-12-13T10:00:00Z",
    )
    _write_card(tmp_path / "sessions", "sess-ok", card)

    assert main(["sessions", "card", "sess-ok", "--config", str(cfg)]) == 0
    default_out = capsys.readouterr().out
    assert json.loads(default_out) == card

    assert main(["sessions", "card", "sess-ok", "--json", "--config", str(cfg)]) == 0
    json_out = capsys.readouterr().out
    assert len(json_out.splitlines()) == 1
    assert json.loads(json_out) == card


def test_sessions_card_keeps_host_facts_separate_from_model_claims(tmp_path, capsys):
    cfg = _write_local_cfg(tmp_path)
    model = FakeModel([act("write", path="calc.py", content="price = 90\n"),
                       act("read", path="missing.py"),
                       act("finish", summary="Review needed", partial=True, limitations="test_calc failed",
                           report={"changes": ["not-written.py"], "evidence": ["claimed success"]})])
    deps, _ = make_deps(model, FakeBridge())
    assert main(["run", "--approval", "ultra", "check price", "--config", str(cfg)], deps) == 1
    capsys.readouterr()
    sid, = (tmp_path / "sessions").iterdir()
    args = ["sessions", "card", sid.name, "--config", str(cfg)]
    assert main([*args, "--json"]) == 0
    card = json.loads(capsys.readouterr().out)
    assert card["status"] == "partial" and card["session"] == sid.name
    assert [r["action"] for r in card["actions"]] == ["write", "read"]
    assert [r["status"] for r in card["actions"]] == ["ok", "ran_failed"]
    assert card["not_checked"] and "claimed success" not in str(card["not_checked"])
    assert card["diff"] and "calc.py" in card["diff"][0] and "not-written.py" not in str(card["diff"])
    assert main([*args, "--html"]) == 0
    html = capsys.readouterr().out
    assert "<summary>File changes</summary>" in html and "Not checked" in html
    assert "read: ran_failed" in html and "test_calc failed" in html


def test_sessions_card_end_to_end_after_run(tmp_path: Path, capsys) -> None:
    cfg = _write_local_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="run completed cleanly")]), FakeBridge())
    assert main(["run", "--mode", "ultra", "ship card", "--config", str(cfg)], deps) == 0
    capsys.readouterr()

    sid = next((tmp_path / "sessions").iterdir()).name
    assert main(["sessions", "card", sid, "--json", "--config", str(cfg)]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["version"] == 1
    assert parsed["session"] == sid
    assert parsed["summary"] == "run completed cleanly"


def test_sessions_card_html_escapes_xss_and_forbids_scripts(tmp_path: Path, capsys) -> None:
    cfg = _write_local_cfg(tmp_path)
    xss_script = "<script>alert('xss')</script>"
    xss_img = '<img src=x onerror="alert(1)">'
    xss_href = '<a href="javascript:alert(2)">click</a>'
    card = card_from_finish(
        {
            "summary": f"Done {xss_script}",
            "limitations": [xss_img],
            "assumptions": [xss_href],
            "report": {
                "changes": [f"chg {xss_script}"],
                "evidence": [f"evd {xss_img}"],
                "kpis": [{"label": "evil<script>", "value": xss_href}],
                "table": {
                    "columns": [xss_script, "Col2"],
                    "rows": [[xss_img, xss_href]],
                },
            },
        },
        {"steps": 1, "usd": 0.0},
        "sess-xss",
        seconds=1.0,
        generated_at="2026-12-13T10:00:00Z",
    )
    _write_card(tmp_path / "sessions", "sess-xss", card)

    assert main(["sessions", "card", "sess-xss", "--html", "--config", str(cfg)]) == 0
    html_out = capsys.readouterr().out

    lower = html_out.lower()
    assert "<script" not in lower
    assert "<iframe" not in lower
    assert "<img" not in lower
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in html_out
    assert "onerror=&quot;alert(1)&quot;" in html_out
    assert "javascript:alert(2)" in html_out  # escaped text inside table/list, never in href attribute

    inspector = _HTMLInspector()
    inspector.feed(html_out)
    inspector.close()
    assert "script" not in inspector.tags
    assert "iframe" not in inspector.tags
    assert "a" not in inspector.tags
    assert not any(k.startswith("on") for k, _ in inspector.attrs)


@pytest.mark.parametrize("bad_sid", ["../etc", "a/b", "a\\b", "..", ".", ""])
def test_sessions_card_rejects_path_traversal(tmp_path: Path, capsys, bad_sid: str) -> None:
    cfg = _write_local_cfg(tmp_path)
    outside = tmp_path / "etc"
    outside.mkdir(exist_ok=True)
    (outside / SUMMARY_CARD_FILENAME).write_text(
        json.dumps({"version": 1, "summary": "OUTSIDE_SECRET_PAYLOAD"}),
        encoding="utf-8",
    )

    rc = main(["sessions", "card", bad_sid, "--config", str(cfg)])
    captured = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "OUTSIDE_SECRET_PAYLOAD" not in captured.out
    assert "OUTSIDE_SECRET_PAYLOAD" not in captured.err


def test_sessions_card_rejects_symlinked_dir_and_file(tmp_path: Path, capsys) -> None:
    cfg = _write_local_cfg(tmp_path)
    sessions = tmp_path / "sessions"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / SUMMARY_CARD_FILENAME
    outside_file.write_text(
        json.dumps({"version": 1, "summary": "LEAKED_FROM_OUTSIDE"}),
        encoding="utf-8",
    )

    # 1. Symlinked session directory
    (sessions / "sym-dir").symlink_to(outside_dir, target_is_directory=True)
    rc_dir = main(["sessions", "card", "sym-dir", "--config", str(cfg)])
    cap_dir = capsys.readouterr()
    assert rc_dir == EXIT_USAGE
    assert "LEAKED_FROM_OUTSIDE" not in cap_dir.out
    assert "LEAKED_FROM_OUTSIDE" not in cap_dir.err

    # 2. Real session directory with symlinked summary-card.json
    real_sess = sessions / "sym-file"
    real_sess.mkdir()
    (real_sess / SUMMARY_CARD_FILENAME).symlink_to(outside_file)
    rc_file = main(["sessions", "card", "sym-file", "--config", str(cfg)])
    cap_file = capsys.readouterr()
    assert rc_file == EXIT_USAGE
    assert "LEAKED_FROM_OUTSIDE" not in cap_file.out
    assert "LEAKED_FROM_OUTSIDE" not in cap_file.err


@pytest.mark.parametrize("secret_sid", ["secrets", "id_rsa", "foo.session"])
def test_sessions_card_rejects_secret_session_ids(tmp_path: Path, capsys, secret_sid: str) -> None:
    cfg = _write_local_cfg(tmp_path)
    _write_card(
        tmp_path / "sessions",
        secret_sid,
        {"version": 1, "summary": "SECRET_FILE_CONTENT"},
    )

    rc = main(["sessions", "card", secret_sid, "--config", str(cfg)])
    captured = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "SECRET_FILE_CONTENT" not in captured.out
    assert "SECRET_FILE_CONTENT" not in captured.err


def test_sessions_card_rejects_invalid_and_oversized_json_without_leaking(tmp_path: Path, capsys) -> None:
    cfg = _write_local_cfg(tmp_path)
    sessions = tmp_path / "sessions"

    # Malformed JSON
    s_bad = sessions / "bad-json"
    s_bad.mkdir(parents=True)
    (s_bad / SUMMARY_CARD_FILENAME).write_text("{not-valid-json SECRET_MARKER", encoding="utf-8")
    rc = main(["sessions", "card", "bad-json", "--config", str(cfg)])
    cap = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "SECRET_MARKER" not in cap.out and "SECRET_MARKER" not in cap.err

    # Wrong schema / missing version
    s_ver = sessions / "bad-ver"
    s_ver.mkdir(parents=True)
    (s_ver / SUMMARY_CARD_FILENAME).write_text(json.dumps({"version": 99, "summary": "NOPE_MARKER"}), encoding="utf-8")
    rc = main(["sessions", "card", "bad-ver", "--config", str(cfg)])
    cap = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "NOPE_MARKER" not in cap.out and "NOPE_MARKER" not in cap.err

    # Non-dict JSON
    s_list = sessions / "bad-list"
    s_list.mkdir(parents=True)
    (s_list / SUMMARY_CARD_FILENAME).write_text('["LIST_MARKER"]', encoding="utf-8")
    rc = main(["sessions", "card", "bad-list", "--config", str(cfg)])
    cap = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "LIST_MARKER" not in cap.out and "LIST_MARKER" not in cap.err

    # Oversized (> MAX_CARD_BYTES)
    s_big = sessions / "too-big"
    s_big.mkdir(parents=True)
    big_payload = json.dumps({"version": 1, "summary": "A" * (MAX_CARD_BYTES + 100)})
    (s_big / SUMMARY_CARD_FILENAME).write_text(big_payload, encoding="utf-8")
    rc = main(["sessions", "card", "too-big", "--config", str(cfg)])
    cap = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "AAAA" not in cap.out and "AAAA" not in cap.err


def test_sessions_card_json_and_html_mutually_exclusive(tmp_path: Path, capsys) -> None:
    cfg = _write_local_cfg(tmp_path)
    _write_card(tmp_path / "sessions", "sess-1", {"version": 1, "summary": "ok"})

    rc = main(["sessions", "card", "sess-1", "--json", "--html", "--config", str(cfg)])
    captured = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert captured.out == ""
    assert captured.err.strip() != ""


def test_sessions_card_server_mode_unavailable_and_offline_works(tmp_path: Path, capsys) -> None:
    cfg = _write_server_owner_cfg(tmp_path)
    card = card_from_finish({"summary": "offline card"}, {"steps": 1, "usd": 0.0}, "sess-srv")
    _write_card(tmp_path / "sessions", "sess-srv", card)

    rc = main(["sessions", "card", "sess-srv", "--config", str(cfg)], client=object())
    captured = capsys.readouterr()
    assert rc == EXIT_UNAVAILABLE
    assert "недоступно:" in captured.err

    rc_json = main(["sessions", "card", "sess-srv", "--json", "--config", str(cfg)], client=object())
    captured_json = capsys.readouterr()
    assert rc_json == EXIT_UNAVAILABLE
    err_obj = json.loads(captured_json.out)
    assert err_obj["code"] == "unavailable"
    assert err_obj["exit_code"] == EXIT_UNAVAILABLE

    rc_off = main(["sessions", "card", "sess-srv", "--offline", "--json", "--config", str(cfg)])
    assert rc_off == 0
    assert json.loads(capsys.readouterr().out) == card


# --- W5: truthful session help, contextual errors and pre-owner server guards -----------------------


def _private_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    root = tmp_path / "private-root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    home = root / "home"
    home.mkdir(mode=0o700)
    os.chmod(home, 0o700)
    for var in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(home))
    ws = root / "ws"
    ws.mkdir(mode=0o700)
    os.chmod(ws, 0o700)
    sessions = root / "sessions"
    sessions.mkdir(mode=0o700)
    os.chmod(sessions, 0o700)
    return {"root": root, "home": home, "ws": ws, "sessions": sessions}


def _private_local_config(root: Path, ws: Path, sessions: Path) -> Path:
    cfg = root / "local.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{sessions}"\n',
        encoding="utf-8",
    )
    os.chmod(cfg, 0o600)
    return cfg


def _private_server_config(root: Path, ws: Path, sessions: Path) -> Path:
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(b"w5-guard-key").digest()).decode("ascii").rstrip("=")
    cfg = root / "server.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{sessions}"\n'
        f'[server]\nowner_id = "owner-1"\nserver_id = "srv-1"\nhost = "example.invalid"\n'
        f'port = 2222\nuser = "worker"\nworkspace = "/srv/project"\n'
        f'fingerprint = "{fp}"\nkey_ref = "local-key"\n'
        f'[owner]\napi_base = "https://owner.invalid"\n',
        encoding="utf-8",
    )
    os.chmod(cfg, 0o600)
    return cfg


def _snapshot(root: Path) -> dict[str, bytes | None]:
    entries: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            entries[path.relative_to(root).as_posix()] = b"<symlink>"
        elif path.is_file():
            entries[path.relative_to(root).as_posix()] = path.read_bytes()
        elif path.is_dir():
            entries[path.relative_to(root).as_posix()] = None
    return entries


def _run(argv: list[str], **kwargs: Any):
    out, err = io.StringIO(), io.StringIO()
    rc = main(argv, stdout=out, stderr=err, stdin=io.StringIO(""), **kwargs)
    return rc, out.getvalue(), err.getvalue()


def test_sessions_subcommand_help_lists_every_registered_description(capsys) -> None:
    import argparse

    from sqwidix.cli_parser import _build_parser

    parser = _build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    sessions_parser = sub.choices["sessions"]
    sess_sub = next(a for a in sessions_parser._actions if isinstance(a, argparse._SubParsersAction))
    registered = set(sess_sub.choices)
    expected = {
        "list", "show", "export", "card", "resume", "fork", "archive", "unarchive",
        "status", "events", "steer", "pause", "unpause", "cancel", "rewind", "restore",
    }
    assert registered == expected
    helps = {a.dest: a.help for a in sess_sub._choices_actions}
    assert set(helps) == expected
    assert all(isinstance(text, str) and text.strip() for text in helps.values())

    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["sessions", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for name in expected:
        assert name in out
    assert "Список сессий" in out
    assert "Карточка итога" in out
    assert "Недоступно" in out


def test_sessions_export_help_truthful_summary_formats_and_stale_exit3(capsys) -> None:
    from sqwidix.cli_parser import _build_parser

    parser = _build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["sessions", "export", "--help"])
    export_help = " ".join(capsys.readouterr().out.split())
    assert "--summary" in export_help
    assert "JSON" in export_help and "Markdown" in export_help
    assert "--summary --json" in export_help
    assert "exit 3" in export_help and "staleness=changed_during_read" in export_help
    assert "игнорируется" in export_help and "полным Markdown" in export_help
    assert "--offline" in export_help

    with pytest.raises(SystemExit):
        parser.parse_args(["sessions", "show", "--help"])
    show_help = " ".join(capsys.readouterr().out.split())
    assert "локально флаг игнорируется" in show_help
    assert "JSON-вид задачи с деревом" in show_help


def test_sessions_show_local_json_stays_ignored_and_errors_are_contextual(tmp_path: Path, monkeypatch) -> None:
    paths = _private_root(tmp_path, monkeypatch)
    sid = "s-ok"
    sdir = paths["sessions"] / sid
    sdir.mkdir(mode=0o700)
    raw = (
        b'{"kind":"start","task":"private task","agent":"root"}\n'
        b'{"kind":"agent_started","agent":"root","goal":"inspect"}\n'
        b'{"kind":"report","summary":"done cleanly","agent":"root"}\n'
    )
    (sdir / "session.jsonl").write_bytes(raw)
    os.chmod(sdir / "session.jsonl", 0o600)
    cfg = _private_local_config(paths["root"], paths["ws"], paths["sessions"])

    rc, out, err = _run(["sessions", "show", sid, "--json", "--config", str(cfg)])
    assert rc == 0 and err == ""
    assert "---" in out and "отчёт (unknown): done cleanly" in out
    # Historical ignored local --json stays human text output (not new raw JSON).
    assert "{" not in out and '"kind"' not in out

    rc, out, err = _run(["sessions", "show", "missing-session", "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert err == "ошибка сессии: сессия не найдена (session_not_found)\n"

    bad = "bad\nid"
    rc, out, err = _run(["sessions", "show", bad, "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert err == "ошибка сессии: недопустимый id сессии (invalid_session_id)\n"
    assert bad not in err

    rc, out, err = _run(["sessions", "export", "missing-session", "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert err.startswith("ошибка экспорта: сессия не найдена (session_not_found)")

    rc, out, err = _run(["sessions", "rewind", "missing-session", "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert err == "ошибка: сессия не найдена (session_not_found)\n"
    rc, out, err = _run(["sessions", "rewind", bad, "--list", "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert err == "ошибка: недопустимый id сессии (invalid_session_id)\n"
    assert bad not in err

    rc, out, err = _run(["sessions", "resume", bad, "--offline", "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert err == "недопустимое имя сессии\n"
    assert bad not in err


def test_sessions_card_error_human_mappings_preserve_codes(tmp_path: Path, monkeypatch, capsys) -> None:
    paths = _private_root(tmp_path, monkeypatch)
    (paths["sessions"] / "sess-empty").mkdir(mode=0o700)
    cfg = _private_local_config(paths["root"], paths["ws"], paths["sessions"])

    rc = main(["sessions", "card", "sess-empty", "--json", "--config", str(cfg)])
    captured = capsys.readouterr()
    assert rc == EXIT_USAGE
    assert "карточка итога не найдена" in captured.err
    assert "summary_card_missing" in captured.err
    payload = json.loads(captured.out)
    assert payload["type"] == "error"
    assert payload["code"] == "summary_card_missing"
    assert payload["exit_code"] == EXIT_USAGE
    assert payload["message"] == "карточка итога не найдена"

    bad = "bad\nid"
    rc, out, err = _run(["sessions", "card", bad, "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert "invalid_session_id" in err and "недопустимый идентификатор сессии" in err
    assert bad not in err

    outside = paths["root"] / "outside-card"
    outside.mkdir(mode=0o700)
    (outside / SUMMARY_CARD_FILENAME).write_text(json.dumps({"version": 1, "summary": "HIDDEN_OUTSIDE"}), encoding="utf-8")
    (paths["sessions"] / "sym-card").symlink_to(outside, target_is_directory=True)
    rc, out, err = _run(["sessions", "card", "sym-card", "--config", str(cfg)])
    assert rc == EXIT_USAGE and out == ""
    assert "summary_card_invalid_path" in err and "небезопасный путь карточки итога" in err
    assert "HIDDEN_OUTSIDE" not in err


def test_sessions_server_unsupported_and_malformed_ids_never_reach_owner(tmp_path: Path, monkeypatch) -> None:
    import socket

    from sqwidix import cli as cli_module
    import sqwidix.session_export_guard as export_guard
    import sqwidix.session_summary as session_summary
    import sqwidix.tui.chat_sessions as chat_sessions

    paths = _private_root(tmp_path, monkeypatch)
    cfg = _private_server_config(paths["root"], paths["ws"], paths["sessions"])
    owner_calls: list[object] = []

    def boom_owner(config, *_args, **_kwargs):
        owner_calls.append(config)
        raise AssertionError("owner_factory must not run before pure guards")

    def boom_socket(*_args, **_kwargs):
        raise AssertionError("no socket before pure guards")

    def boom_source(*_args, **_kwargs):
        raise AssertionError("session source must not be opened before pure guards")

    monkeypatch.setattr(socket, "socket", boom_socket)
    monkeypatch.setattr(socket, "create_connection", boom_socket)
    monkeypatch.setattr(cli_module, "open_owner_client", boom_owner)
    for module, name in (
        (export_guard, "_open_private_session_dir"),
        (export_guard, "read_session_journal"),
        (export_guard, "read_session_journal_legacy"),
        (session_summary, "read_session_snapshot"),
        (chat_sessions, "read_session_records"),
        (chat_sessions, "read_session_records_with_skips"),
        (chat_sessions, "list_sessions"),
        (chat_sessions, "export_session_markdown"),
        (cli_module, "read_session_journal"),
        (cli_module, "read_session_records"),
        (cli_module, "list_sessions"),
        (cli_module, "export_session_markdown"),
        (cli_module, "read_session_snapshot"),
    ):
        monkeypatch.setattr(module, name, boom_source)
    before = _snapshot(paths["root"])

    valid = "00000000-0000-0000-0000-000000000103"
    unsupported = [
        ("archive", f"{valid}", "archive: у серверного контракта нет такой операции (не имитируется)"),
        ("unarchive", f"{valid}", "unarchive: у серверного контракта нет такой операции (не имитируется)"),
        ("rewind", valid, "sessions rewind/restore работает с локальными чекпоинтами и write-journal; используйте --offline"),
        ("restore", valid, "sessions rewind/restore работает с локальными чекпоинтами и write-journal; используйте --offline"),
        ("card", valid, "sessions card работает с локальными сессиями; используйте --offline"),
    ]
    for name, session_id, what in unsupported:
        expected_err = f"недоступно: {what}\n"
        rc, out, err = _run(
            ["sessions", name, session_id, "--config", str(cfg)], owner_factory=boom_owner
        )
        assert rc == EXIT_UNAVAILABLE and out == "" and err == expected_err
        rc, out, err = _run(
            ["sessions", name, session_id, "--json", "--config", str(cfg)], owner_factory=boom_owner
        )
        assert rc == EXIT_UNAVAILABLE and err == expected_err
        payload = json.loads(out)
        assert payload["type"] == "error" and payload["code"] == "unavailable"
        assert payload["exit_code"] == EXIT_UNAVAILABLE
        assert payload["message"] == f"unavailable: {what}"

    bad = "bad\nid"
    invalid_uuid_msg = "ошибка: серверная сессия — это UUID задачи (локальные: --offline)\n"
    malformed = [
        ["sessions", "show", bad],
        ["sessions", "status", bad],
        ["sessions", "export", bad],
        ["sessions", "events", bad],
        ["sessions", "steer", bad, "text"],
        ["sessions", "pause", bad, "--reason", "owner pause"],
        ["sessions", "unpause", bad],
        ["sessions", "cancel", bad],
        ["sessions", "resume", bad],
        ["sessions", "fork", bad],
    ]
    for argv in malformed:
        rc, out, err = _run([*argv, "--config", str(cfg)], owner_factory=boom_owner)
        assert rc == EXIT_USAGE and out == "" and err == invalid_uuid_msg, (argv, rc, err)
        assert bad not in err
    for argv in (["sessions", "resume", "--config", str(cfg)], ["sessions", "fork", "--config", str(cfg)]):
        rc, out, err = _run(argv, owner_factory=boom_owner)
        assert rc == EXIT_USAGE and out == ""
        assert err == "ошибка: нет серверных сессий (--last) или не указан id\n"

    # Unsupported-command responses keep their existing precedence over malformed ids.
    for name, _uuid, what in unsupported:
        rc, out, err = _run(["sessions", name, bad, "--config", str(cfg)], owner_factory=boom_owner)
        assert rc == EXIT_UNAVAILABLE and err == f"недоступно: {what}\n"
        assert bad not in err

    assert owner_calls == []
    assert _snapshot(paths["root"]) == before


def test_sessions_server_show_valid_uuid_still_reaches_owner_and_json(tmp_path: Path, monkeypatch) -> None:
    paths = _private_root(tmp_path, monkeypatch)
    cfg = _private_server_config(paths["root"], paths["ws"], paths["sessions"])
    valid = "00000000-0000-0000-0000-000000000103"

    class _FakeOwner:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def get_task(self, sid: str) -> dict[str, Any]:
            self.calls.append(("get_task", sid))
            return {
                "task_id": sid, "state": "running", "role": "coder", "revision": 2,
                "result_outcome": None, "goal_preview": "goal", "updated_at": None,
                "parent_task_id": None, "harness_v1": {"workspace_revision": "rev"},
            }

        def task_control(self, sid: str) -> dict[str, Any]:
            self.calls.append(("task_control", sid))
            return {"logical": {"state": "running"}, "physical": {"state": "running"}}

        def task_tree(self, sid: str) -> dict[str, Any]:
            self.calls.append(("task_tree", sid))
            return {"total": 1, "total_cost_usd": 0.0, "tree": {"children": []}}

    fake = _FakeOwner()
    used = []

    def factory(config):
        used.append(config)
        return fake

    rc, out, err = _run(["sessions", "show", valid, "--json", "--config", str(cfg)], owner_factory=factory)
    assert rc == 0 and err == ""
    assert len(used) == 1
    assert fake.calls == [("get_task", valid), ("task_control", valid), ("task_tree", valid)]
    payload = json.loads(out)
    assert payload["type"] == "session.status" and payload["task_id"] == valid
    assert payload["tree"]["total"] == 1 and payload["logical"]["state"] == "running"


def test_format_step_line_unknown_report_stop_reason_and_agent_fields_keep_redaction() -> None:
    from sqwidix.tui import format_step_line

    missing = format_step_line({"kind": "report", "agent": "root", "summary": "done"})
    assert "отчёт (unknown): done" in missing
    assert "(finish)" not in missing
    for bad_stop in (None, 7, "", "   "):
        line = format_step_line({"kind": "report", "stop_reason": bad_stop, "summary": "x", "partial": True})
        assert "отчёт (unknown) [partial]: x" in line
    assert "отчёт (finish) [partial]: ok" in format_step_line(
        {"kind": "report", "stop_reason": "finish", "partial": True, "summary": "ok"}
    )
    assert "отчёт (finish): ok" in format_step_line(
        {"kind": "report", "stop_reason": "finish", "summary": "ok"}
    )

    agent = format_step_line({"kind": "agent_started", "agent": "root", "goal": "g"})
    assert "role=unknown, depth=unknown" in agent and "None" not in agent
    assert "role=coder, depth=2" in format_step_line(
        {"kind": "agent_started", "role": "coder", "depth": 2, "goal": "g"}
    )
    bad_agent = format_step_line({"kind": "agent_started", "role": None, "depth": True, "goal": "g"})
    assert "role=unknown, depth=unknown" in bad_agent and "None" not in bad_agent

    redacted = format_step_line(
        {"kind": "report", "summary": "Authorization: Basic dXNlcjpzZWNyZXQ="}
    )
    assert "отчёт (unknown):" in redacted and "[секрет вырезан]" in redacted
    assert "dXNlcjpzZWNyZXQ=" not in redacted
    assert "(finish)" not in redacted


def test_format_step_line_invalid_json_records_not_confused_with_report(tmp_path: Path, monkeypatch) -> None:
    from sqwidix.tui import format_step_line
    from sqwidix.tui.chat_sessions import read_session_records_with_skips

    paths = _private_root(tmp_path, monkeypatch)
    sid = "s-corrupt"
    sdir = paths["sessions"] / sid
    sdir.mkdir(mode=0o700)
    raw = (
        b'{"kind":"start","task":"t","agent":"root"}\n'
        b'{broken json\n'
        b'{"kind":"report","summary":"done","agent":"root"}\n'
    )
    (sdir / "session.jsonl").write_bytes(raw)
    os.chmod(sdir / "session.jsonl", 0o600)
    records, skipped = read_session_records_with_skips(paths["sessions"], sid)
    assert skipped == 1 and len(records) == 2
    assert "отчёт (unknown): done" in format_step_line(records[-1])
    assert "(finish)" not in format_step_line(records[-1])


def _synthetic_credentials() -> tuple[str, str]:
    return "Authorization: Basic " + "dXNlcjpzZWNyZXQ=", "dXNlcjpzZWNyZXQ="


def test_format_step_line_unknown_kind_never_dumps_raw_record() -> None:
    from sqwidix.tui import format_step_line

    token, marker = _synthetic_credentials()
    canary = "RAW_SOURCE_CANARY"
    record = {
        "kind": "legacy_extension",
        "agent": "root",
        "note": token,
        "source": canary,
        "payload": {"nested": token, "raw": canary},
    }
    line = format_step_line(record)
    assert marker not in line and canary not in line and token not in line
    assert "legacy_extension" not in line and "nested" not in line and '"kind"' not in line
    assert not line.lstrip().startswith("{")
    assert "неизвестная запись" in line
    assert len(line) <= 200

    huge = format_step_line({"kind": "legacy_extension", "agent": "root", "note": canary + "A" * 10000})
    assert canary not in huge and "A" * 200 not in huge
    assert len(huge) <= 200

    # Unknown explicit kind never falls into the legacy action branch, even with an action key.
    with_action = format_step_line(
        {"kind": "legacy_extension", "agent": "root", "action": token, "note": canary, "step": token}
    )
    assert marker not in with_action and canary not in with_action
    assert "неизвестная запись" in with_action

    # The shared prefix also stays redacted/bounded for hostile record agent values.
    hostile_agent = format_step_line({"kind": "legacy_extension", "agent": token, "note": canary})
    assert marker not in hostile_agent and canary not in hostile_agent
    assert len(hostile_agent) <= 220

    # Allowlisted historical note kind stays bounded/redacted without raw JSON dump.
    note = format_step_line({"kind": "note", "text": "sep \u2028 and \u2029 kept"})
    assert "sep \u2028 and \u2029 kept" in note and not note.lstrip().startswith("{")
    redacted_note = format_step_line({"kind": "note", "text": token})
    assert marker not in redacted_note and "[секрет вырезан]" in redacted_note
    assert len(format_step_line({"kind": "note", "text": "N" * 5000})) < 340

    # Legacy action branch also rejects non-action-shaped values/step tokens.
    bad_legacy = format_step_line({"agent": "root", "step": canary, "action": canary, "note": canary})
    assert canary not in bad_legacy and "неизвестная запись" in bad_legacy
    bad_action = format_step_line({"kind": "step", "action": token, "note": "ok"})
    assert marker not in bad_action and "неизвестная запись" in bad_action

    # Normal known action-bearing records keep their existing valid display.
    step = format_step_line({"kind": "step", "action": "write", "note": "ok", "path": "src/x.py"})
    assert "write" in step and "JEV" in step
    legacy = format_step_line({"agent": "root", "step": 1, "action": "read", "note": "ok", "label": "да"})
    assert "шаг 1" in legacy and "read" in legacy and "[JEV: allow]" in legacy


def test_format_step_line_role_stop_reason_redacted_scrubbed_and_depth_validated() -> None:
    from sqwidix.tui import format_step_line

    token, marker = _synthetic_credentials()
    role_line = format_step_line({"kind": "agent_started", "role": token, "depth": 2, "goal": "g"})
    assert marker not in role_line and "[секрет вырезан]" in role_line
    assert "depth=2" in role_line and "\n" not in role_line

    stop_line = format_step_line({"kind": "report", "stop_reason": token, "summary": "ok"})
    assert marker not in stop_line and "[секрет вырезан]" in stop_line
    assert "(finish)" not in stop_line and "\n" not in stop_line

    multiline = format_step_line(
        {"kind": "report", "stop_reason": "finish\nnext\x1b[31m", "summary": "ok"}
    )
    assert "\n" not in multiline and "\x1b" not in multiline and "отчёт (finish" in multiline

    long_role = format_step_line({"kind": "agent_started", "role": "r" * 500, "depth": 0, "goal": "g"})
    assert "r" * 100 not in long_role and len(long_role) < 300

    for bad_depth in (-1, -5, True, False, None, "2", 2.5, 100000):
        line = format_step_line({"kind": "agent_started", "role": "coder", "depth": bad_depth, "goal": "g"})
        assert "role=coder, depth=unknown" in line, (bad_depth, line)
        assert "depth=-1" not in line
    for good_depth in (0, 1, 2, 1000):
        line = format_step_line({"kind": "agent_started", "role": "coder", "depth": good_depth, "goal": "g"})
        assert f"role=coder, depth={good_depth}" in line


def test_sessions_show_and_export_unknown_record_remains_bounded_without_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    paths = _private_root(tmp_path, monkeypatch)
    token, marker = _synthetic_credentials()
    canary = "RAW_SOURCE_CANARY"
    sid = "s-legacy"
    sdir = paths["sessions"] / sid
    sdir.mkdir(mode=0o700)
    raw = (
        b'{"kind":"start","task":"private task","agent":"root"}\n'
        + json.dumps({
            "kind": "legacy_extension", "agent": "root", "note": token,
            "source": canary, "blob": canary * 20,
        }).encode() + b'\n'
        + b'{"kind":"report","summary":"done cleanly","agent":"root","stop_reason":"finish","steps":2,"usd":0.0}\n'
    )
    journal = sdir / "session.jsonl"
    journal.write_bytes(raw)
    os.chmod(journal, 0o600)
    before_digest = hashlib.sha256(journal.read_bytes()).hexdigest()
    cfg = _private_local_config(paths["root"], paths["ws"], paths["sessions"])

    rc, out, err = _run(["sessions", "show", sid, "--config", str(cfg)])
    assert rc == 0 and err == ""
    assert marker not in out and canary not in out and "legacy_extension" not in out
    assert "{\"kind\"" not in out and "неизвестная запись" in out
    assert "отчёт (finish): done cleanly" in out

    rc_json, out_json, err_json = _run(["sessions", "show", sid, "--json", "--config", str(cfg)])
    assert rc_json == 0 and err_json == ""
    assert out_json == out and not out_json.lstrip().startswith("{")
    assert marker not in out_json and canary not in out_json

    rc_exp, out_exp, err_exp = _run(["sessions", "export", sid, "--config", str(cfg)])
    assert rc_exp == 0 and err_exp == ""
    assert marker not in out_exp and canary not in out_exp
    assert not out_exp.lstrip().startswith("{") and "неизвестная запись" in out_exp
    assert "- отчёт (finish): done cleanly" in out_exp
    assert hashlib.sha256(journal.read_bytes()).hexdigest() == before_digest

    rc_sum, out_sum, err_sum = _run(["sessions", "export", sid, "--summary", "--json", "--config", str(cfg)])
    assert rc_sum == 0 and err_sum == ""
    assert marker not in out_sum and canary not in out_sum
    json.loads(out_sum)


def test_sessions_server_fork_without_prompt_is_usage_error_before_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    from sqwidix import cli as cli_module

    paths = _private_root(tmp_path, monkeypatch)
    cfg = _private_server_config(paths["root"], paths["ws"], paths["sessions"])
    valid = "00000000-0000-0000-0000-000000000103"
    owner_calls: list[object] = []

    def boom_owner(*_args, **_kwargs):
        owner_calls.append(True)
        raise AssertionError("owner_factory must not run for missing fork prompt")

    def boom_socket(*_args, **_kwargs):
        raise AssertionError("no socket before pure guards")

    monkeypatch.setattr(cli_module, "open_owner_client", boom_owner)
    monkeypatch.setattr(socket, "socket", boom_socket)
    monkeypatch.setattr(socket, "create_connection", boom_socket)
    before = _snapshot(paths["root"])
    error_text = "ошибка: fork требует цель новой задачи (prompt)\n"

    rc, out, err = _run(["sessions", "fork", valid, "--config", str(cfg)], owner_factory=boom_owner)
    assert rc == EXIT_USAGE and out == "" and err == error_text
    rc, out, err = _run(["sessions", "fork", valid, "--json", "--config", str(cfg)], owner_factory=boom_owner)
    assert rc == EXIT_USAGE and out == "" and err == error_text

    bad = "bad\nid"
    rc, out, err = _run(["sessions", "fork", bad, "--config", str(cfg)], owner_factory=boom_owner)
    assert rc == EXIT_USAGE and out == ""
    assert err == "ошибка: серверная сессия — это UUID задачи (локальные: --offline)\n"
    assert bad not in err
    rc, out, err = _run(["sessions", "fork", "--config", str(cfg)], owner_factory=boom_owner)
    assert rc == EXIT_USAGE and out == ""
    assert err == "ошибка: нет серверных сессий (--last) или не указан id\n"

    assert owner_calls == []
    assert _snapshot(paths["root"]) == before


def test_sessions_server_fork_with_prompt_still_reaches_fake_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _private_root(tmp_path, monkeypatch)
    cfg = _private_server_config(paths["root"], paths["ws"], paths["sessions"])
    valid = "00000000-0000-0000-0000-000000000103"
    created_uuid = "00000000-0000-0000-0000-000000000202"

    class _FakeOwner:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def get_task(self, sid: str) -> dict[str, Any]:
            self.calls.append(("get_task", sid))
            return {
                "task_id": sid,
                "harness_v1": {
                    "server_id": "srv-1", "chat_session_id": "chat-1", "workspace_revision": "rev-1",
                },
            }

        def create_task(self, command_id: str, prompt: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("create_task", (command_id, prompt, kwargs)))
            return {"task_id": created_uuid}

    fake = _FakeOwner()
    used: list[object] = []

    def factory(config):
        used.append(config)
        return fake

    rc, out, err = _run(
        ["sessions", "fork", valid, "новая цель", "--config", str(cfg)], owner_factory=factory
    )
    assert rc == 0, err
    assert len(used) == 1 and fake.calls[0] == ("get_task", valid)
    command_id, prompt, kwargs = fake.calls[1][1]
    assert prompt == "новая цель"
    assert kwargs == {"node_id": "srv-1", "chat_session_id": "chat-1", "workspace_revision": "rev-1"}
    assert out.strip() == created_uuid
    assert "command_id=" in err and "fork: новая задача" in err
    assert (paths["sessions"] / "server-tasks" / f"{created_uuid}.json").is_file()


# --- W5 CLI end-to-end privacy/legacy/fork evidence (request 577c4e30) ----------------------------


def test_cli_show_show_json_chat_repl_and_export_bound_malicious_tree_and_unknown_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conftest import FakeBridge, FakeModel, make_config, make_deps
    from sqwidix.tui import chat_repl

    paths = _private_root(tmp_path, monkeypatch)
    token, marker = _synthetic_credentials()
    import socket

    def boom_socket(*_args, **_kwargs):
        raise AssertionError("local CLI privacy evidence must not open a socket")

    monkeypatch.setattr(socket, "socket", boom_socket)
    monkeypatch.setattr(socket, "create_connection", boom_socket)
    raw_agent_canary = "RAW_AGENT_CANARY_" + "A" * 300
    known_agent_canary = "RAW_KNOWN_AGENT_CANARY_" + "K" * 120
    short_bad_agent = "attacker-agent"
    role_canary = "RAW_ROLE_CANARY_" + "R" * 500
    stop_canary = "RAW_STOP_CANARY_" + "S" * 500
    event_canary = "RAW_UNKNOWN_EVENT_CANARY_" + "E" * 300
    sid = "s-malicious"
    sdir = paths["sessions"] / sid
    sdir.mkdir(mode=0o700)
    records = [
        {"kind": "start", "task": "private task", "agent": "root"},
        {"kind": "agent_started", "agent": "root", "role": "lead", "depth": 0, "goal": "root goal"},
        {"kind": "agent_started", "agent": "root.1", "role": "coder", "depth": 1, "goal": "child goal"},
        {
            "kind": "report", "agent": "root.1", "summary": "child done",
            "stop_reason": "finish", "steps": 2, "usd": 0.0,
        },
        {"kind": "agent_started", "agent": "root.1.1", "role": "researcher", "depth": 2, "goal": "nested goal"},
        {
            "kind": "report", "agent": "root.1.1", "summary": "nested done",
            "stop_reason": "finish", "steps": 1, "usd": 0.0,
        },
        {
            "kind": "agent_started", "agent": "root.2",
            "role": f"role {token} {role_canary}", "depth": 1, "goal": "bounded fields test",
        },
        {
            "kind": "report", "agent": "root.2", "summary": "bounded report test",
            "stop_reason": f"stop {token} {stop_canary}", "steps": 1, "usd": 0.0,
        },
        {
            "kind": "legacy_extension",
            "agent": raw_agent_canary,
            "path": "src/valid_but_attacker.py",
            "action": "write",
            "note": token,
            "event": {"type": "unknown.event", "raw": event_canary},
            "payload": {"nested": event_canary},
        },
        {"kind": "note", "agent": known_agent_canary, "text": "still safe"},
        {"kind": "note", "agent": short_bad_agent, "text": "still safe too"},
        {"kind": "report", "agent": "root", "summary": "root done", "stop_reason": "finish", "steps": 5, "usd": 0.0},
    ]
    journal = sdir / "session.jsonl"
    journal.write_bytes(b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in records))
    os.chmod(journal, 0o600)
    before_digest = hashlib.sha256(journal.read_bytes()).hexdigest()
    cfg = _private_local_config(paths["root"], paths["ws"], paths["sessions"])

    def assert_safe(text: str) -> None:
        assert marker not in text and token not in text
        for canary in (
            raw_agent_canary, known_agent_canary, role_canary, stop_canary, event_canary,
        ):
            assert canary not in text
        assert "RAW_AGENT_CANARY" not in text and "RAW_KNOWN_AGENT_CANARY" not in text
        assert "RAW_UNKNOWN_EVENT_CANARY" not in text and short_bad_agent not in text
        for tail in ("A" * 80, "K" * 80, "R" * 80, "S" * 80, "E" * 80):
            assert tail not in text
        assert '"kind"' not in text and '{"kind"' not in text
        assert max(len(line) for line in text.splitlines()) < 400

    def assert_valid_children(text: str) -> None:
        assert "root.1" in text and "root.1.1" in text and "root.2" in text
        assert "coder" in text and "researcher" in text and "finish" in text

    rc, out, err = _run(["sessions", "show", sid, "--config", str(cfg)])
    assert rc == 0 and err == ""
    assert_safe(out)
    assert_valid_children(out)
    assert "неизвестная запись" in out
    assert "src/valid_but_attacker.py" not in out
    assert "bounded fields test" in out

    rc_json, out_json, err_json = _run(["sessions", "show", sid, "--json", "--config", str(cfg)])
    assert rc_json == 0 and err_json == ""
    assert out_json == out and not out_json.lstrip().startswith("{")
    assert_safe(out_json)
    assert_valid_children(out_json)

    rc_agent, out_agent, err_agent = _run(
        ["sessions", "show", sid, "--agent", "root.1", "--config", str(cfg)]
    )
    assert rc_agent == 0 and err_agent == ""
    assert "[root.1]" in out_agent and "role=coder, depth=1" in out_agent
    assert_safe(out_agent)

    cfg_obj = make_config(
        tmp_path, workspace={"root": str(paths["ws"])}, session={"dir": str(paths["sessions"])}
    )
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    commands = iter([f"/agents {sid}", "/exit"])
    chat_lines: list[str] = []
    rc_chat = chat_repl.run_chat_repl(
        cfg_obj,
        deps,
        input_fn=lambda _: next(commands),
        out_fn=chat_lines.append,
        approval_mode="ultra",
        blocking_turn=True,
        interactive=False,
    )
    assert rc_chat == 0
    chat_text = "\n".join(chat_lines)
    assert_safe(chat_text)
    assert_valid_children(chat_text)

    rc_exp, out_exp, err_exp = _run(["sessions", "export", sid, "--config", str(cfg)])
    assert rc_exp == 0 and err_exp == ""
    assert_safe(out_exp)
    assert_valid_children(out_exp)
    assert "неизвестная запись" in out_exp and "- отчёт (finish): root done" in out_exp
    assert hashlib.sha256(journal.read_bytes()).hexdigest() == before_digest

    rc_sum, out_sum, err_sum = _run(
        ["sessions", "export", sid, "--summary", "--json", "--config", str(cfg)]
    )
    assert rc_sum == 0 and err_sum == ""
    assert marker not in out_sum and token not in out_sum
    for canary in (raw_agent_canary, known_agent_canary, role_canary, stop_canary, event_canary):
        assert canary not in out_sum
    json.loads(out_sum)


def test_cli_show_and_export_keep_bounded_redacted_legacy_step_done_and_empty_kind_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _private_root(tmp_path, monkeypatch)
    token, marker = _synthetic_credentials()
    long_note = "L" * 800
    sid = "s-legacy-actions"
    sdir = paths["sessions"] / sid
    sdir.mkdir(mode=0o700)
    records = [
        {"kind": "start", "task": "legacy actions", "agent": "root"},
        {
            "kind": "step_done", "agent": "root", "step": 1, "action": "write",
            "note": f"wrote {token} {long_note}", "label": "да", "path": "src/x.py",
        },
        {
            "agent": "root", "step": 2, "action": "read",
            "note": f"read {token} {long_note}", "label": "да",
        },
        {
            "kind": "legacy_extension", "agent": "root", "step": 3, "action": "write",
            "note": "unknown action must not render", "path": "src/y.py",
        },
        {"kind": "report", "agent": "root", "summary": "legacy done", "stop_reason": "finish", "steps": 3, "usd": 0.0},
    ]
    journal = sdir / "session.jsonl"
    journal.write_bytes(b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in records))
    os.chmod(journal, 0o600)
    cfg = _private_local_config(paths["root"], paths["ws"], paths["sessions"])

    rc, out, err = _run(["sessions", "show", sid, "--config", str(cfg)])
    assert rc == 0 and err == ""
    assert marker not in out and token not in out and long_note not in out
    assert '{"kind"' not in out
    lines = out.splitlines()
    step1 = next(line for line in lines if "шаг 1" in line)
    step2 = next(line for line in lines if "шаг 2" in line)
    unknown = next(line for line in lines if "неизвестная запись" in line)
    assert "write" in step1 and "[JEV: allow]" in step1 and "[секрет вырезан]" in step1
    assert "read" in step2 and "[JEV: allow]" in step2 and "[секрет вырезан]" in step2
    assert len(step1) <= 360 and len(step2) <= 360
    assert "write" not in unknown and "unknown action must not render" not in unknown
    assert not unknown.lstrip().startswith("{")

    rc_exp, out_exp, err_exp = _run(["sessions", "export", sid, "--config", str(cfg)])
    assert rc_exp == 0 and err_exp == ""
    assert marker not in out_exp and token not in out_exp and long_note not in out_exp
    assert "- шаг 1" in out_exp and "write" in out_exp and "[JEV: allow]" in out_exp
    assert "- шаг 2" in out_exp and "read" in out_exp
    assert "- неизвестная запись" in out_exp
    assert "- отчёт (finish): legacy done" in out_exp


def test_sessions_server_fork_last_missing_or_empty_prompt_is_usage_error_before_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    from sqwidix import cli as cli_module

    paths = _private_root(tmp_path, monkeypatch)
    cfg = _private_server_config(paths["root"], paths["ws"], paths["sessions"])
    valid = "00000000-0000-0000-0000-000000000103"
    owner_calls: list[object] = []

    def boom_owner(*_args, **_kwargs):
        owner_calls.append(True)
        raise AssertionError("owner_factory must not run for missing/empty fork --last prompt")

    def boom_socket(*_args, **_kwargs):
        raise AssertionError("no socket before pure guards")

    monkeypatch.setattr(cli_module, "open_owner_client", boom_owner)
    monkeypatch.setattr(socket, "socket", boom_socket)
    monkeypatch.setattr(socket, "create_connection", boom_socket)
    before = _snapshot(paths["root"])
    error_text = "ошибка: fork требует цель новой задачи (prompt)\n"

    cases = [
        ["sessions", "fork", "--last", "--config", str(cfg)],
        ["sessions", "fork", "--last", "--json", "--config", str(cfg)],
        ["sessions", "fork", "--last", "", "--config", str(cfg)],
        ["sessions", "fork", "--last", "", "--json", "--config", str(cfg)],
    ]
    for argv in cases:
        rc, out, err = _run(argv, owner_factory=boom_owner)
        assert rc == EXIT_USAGE and out == "" and err == error_text, (argv, rc, out, err)

    bad = "bad\nid"
    rc, out, err = _run(["sessions", "fork", bad, "--config", str(cfg)], owner_factory=boom_owner)
    assert rc == EXIT_USAGE and out == ""
    assert err == "ошибка: серверная сессия — это UUID задачи (локальные: --offline)\n"
    assert bad not in err

    rc, out, err = _run(["sessions", "fork", valid, "--config", str(cfg)], owner_factory=boom_owner)
    assert rc == EXIT_USAGE and out == "" and err == error_text

    assert owner_calls == []
    assert _snapshot(paths["root"]) == before


def test_sessions_server_fork_last_with_prompt_still_reaches_fake_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _private_root(tmp_path, monkeypatch)
    cfg = _private_server_config(paths["root"], paths["ws"], paths["sessions"])
    source_uuid = "00000000-0000-0000-0000-000000000103"
    created_uuid = "00000000-0000-0000-0000-000000000202"

    class _FakeOwner:
        def __init__(self) -> None:
            self.calls: list[tuple[str, Any]] = []

        def list_tasks(self, limit: int = 100) -> dict[str, Any]:
            self.calls.append(("list_tasks", limit))
            return {
                "items": [{
                    "task_id": source_uuid, "parent_task_id": None, "state": "running",
                    "harness_v1": {"workspace_revision": "rev-1"},
                }],
            }

        def get_task(self, sid: str) -> dict[str, Any]:
            self.calls.append(("get_task", sid))
            return {
                "task_id": sid,
                "harness_v1": {
                    "server_id": "srv-1", "chat_session_id": "chat-1", "workspace_revision": "rev-1",
                },
            }

        def create_task(self, command_id: str, prompt: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(("create_task", (command_id, prompt, kwargs)))
            return {"task_id": created_uuid}

    fake = _FakeOwner()
    used: list[object] = []

    def factory(config):
        used.append(config)
        return fake

    rc, out, err = _run(
        ["sessions", "fork", "--last", "новая цель", "--config", str(cfg)], owner_factory=factory
    )
    assert rc == 0, err
    assert len(used) == 1
    assert fake.calls[0] == ("list_tasks", 100)
    assert fake.calls[1] == ("get_task", source_uuid)
    command_id, prompt, kwargs = fake.calls[2][1]
    assert prompt == "новая цель"
    assert kwargs == {"node_id": "srv-1", "chat_session_id": "chat-1", "workspace_revision": "rev-1"}
    assert out.strip() == created_uuid
    assert "command_id=" in err and "fork: новая задача" in err
    assert (paths["sessions"] / "server-tasks" / f"{created_uuid}.json").is_file()
