"""S133-11 / I1-CARD-CLI: tests for `sqwidix sessions card <session_id> [--json|--html]`."""

from __future__ import annotations

import base64
import hashlib
import json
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
