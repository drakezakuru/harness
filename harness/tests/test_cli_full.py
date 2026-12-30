"""Tests for Stage B: full `harness` CLI (`run`, `chat`, `sync`, `sessions`, `server`, `doctor`)
and TUI formatters (file references, JEV badges, agent trees, slash commands)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, FakeWeb, act, make_deps
from sqwidix import cli
from sqwidix.cli import main
from sqwidix.tui import format_file_ref, format_jev_badge


def _make_known_hosts(host: str, raw_key: bytes) -> tuple[str, str]:
    b64 = base64.b64encode(raw_key).decode("ascii")
    fp = base64.b64encode(hashlib.sha256(raw_key).digest()).decode("ascii").rstrip("=")
    return f"{host} ssh-ed25519 {b64}", f"SHA256:{fp}"


KNOWN_LINE, FP = _make_known_hosts("example.invalid", b"cli-test-ed25519-key-blob-0001")


def write_local_cfg(tmp_path: Path, *, jev: str | None = None) -> str:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    sessions = tmp_path / "sessions"
    cfg_path = tmp_path / "local.toml"
    extra = f'[jev]\nmode = "{jev}"\n' if jev else ""
    cfg_path.write_text(
        f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\n{extra}',
        encoding="utf-8",
    )
    return str(cfg_path)


def write_server_cfg(tmp_path: Path) -> tuple[str, Path, Path]:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    sessions = tmp_path / "sessions"
    key_file = tmp_path / "id_ed25519"
    key_file.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\ntest\n-----END OPENSSH PRIVATE KEY-----\n")
    os.chmod(key_file, 0o600)
    kh_file = tmp_path / "known_hosts"
    kh_file.write_text(KNOWN_LINE + "\n", encoding="utf-8")

    cfg_path = tmp_path / "server.toml"
    cfg_path.write_text(
        f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sessions}"\n'
        f'[server]\nowner_id = "owner-1"\nserver_id = "srv-1"\nhost = "example.invalid"\n'
        f'port = 2222\nuser = "worker"\nworkspace = "/srv/project"\n'
        f'fingerprint = "{FP}"\nkey_ref = "local-key"\n',
        encoding="utf-8",
    )
    return str(cfg_path), key_file, kh_file


def test_formatters_file_ref_and_jev_badges():
    assert format_file_ref("./src/main.py", 42) == "src/main.py:42"
    assert format_file_ref("src/main.py") == "src/main.py"
    assert format_jev_badge({"label": "да"}) == "[JEV: allow]"
    assert format_jev_badge({"label": "почти-нет", "streak": 2}) == "[JEV: almost-no (2/3)]"
    assert format_jev_badge({"label": "нет", "allowed": False}) == "[JEV: block]"


def test_cli_sessions_list_show_and_export(tmp_path: Path, capsys):
    cfg = write_local_cfg(tmp_path)

    def script(messages):
        if "ролью lead" not in messages[0]["content"]:
            return act("finish", summary="child ok")
        count = sum(m["role"] == "assistant" for m in messages)
        return [
            act("spawn", role="researcher", goal="inspect docs"),
            act("wait_children"),
            act("finish", summary="root finished"),
        ][count]

    deps, _ = make_deps(FakeModel(script), FakeBridge(), web=FakeWeb())
    assert main(["run", "--mode", "ultra", "build feature", "--config", cfg], deps) == 0
    capsys.readouterr()

    assert main(["sessions", "list", "--config", cfg]) == 0
    out = capsys.readouterr().out
    assert "build feature" in out and "агентов=2" in out

    sid = next((tmp_path / "sessions").iterdir()).name
    assert main(["sessions", "show", sid, "--config", cfg]) == 0
    show_out = capsys.readouterr().out
    assert "root.1 [researcher]" in show_out
    assert "root finished" in show_out

    assert main(["sessions", "show", sid, "--agent", "root.1", "--config", cfg]) == 0
    child_out = capsys.readouterr().out
    assert "child ok" in child_out

    export_file = tmp_path / "report.md"
    assert main(["sessions", "export", sid, "-o", str(export_file), "--config", cfg]) == 0
    assert export_file.is_file()
    assert f"# Отчёт сессии `{sid}`" in export_file.read_text(encoding="utf-8")


def test_cli_sync_preview_upload_download_diff_and_apply(tmp_path: Path, capsys):
    cfg, key_file, kh_file = write_server_cfg(tmp_path)
    work = tmp_path / "work"
    (work / "hello.py").write_text("print('v1')\n")
    (work / "conflict.py").write_text("base\n")

    # 1. Offline preview
    assert main(["sync", "preview", "--config", cfg, "--staging-id", "s1"]) == 0
    assert "+ hello.py" in capsys.readouterr().out

    # 2. Live dry-run preview
    def fake_preview_runner(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, stdout=">f+++++++++ hello.py\n", stderr="")

    assert (
        main(
            [
                "sync",
                "preview",
                "--live",
                "--config",
                cfg,
                "--staging-id",
                "s1",
                "--key-file",
                str(key_file),
                "--known-hosts",
                str(kh_file),
            ],
            runner=fake_preview_runner,
        )
        == 0
    )
    assert "добавлено=1" in capsys.readouterr().out

    # 3. Upload staging
    assert (
        main(
            [
                "sync",
                "upload",
                "--config",
                cfg,
                "--staging-id",
                "s1",
                "--key-file",
                str(key_file),
                "--known-hosts",
                str(kh_file),
            ],
            runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )
        == 0
    )
    assert "ревизия=rev-s1-" in capsys.readouterr().out

    # Modify conflict.py locally after upload
    (work / "conflict.py").write_text("local edit\n")

    # 4. Download staging
    def fake_dl_runner(argv, **kw):
        target = Path(argv[-1].rstrip("/"))
        (target / "hello.py").write_text("print('v2 from server')\n")
        (target / "conflict.py").write_text("server edit\n")
        (target / "added.py").write_text("new\n")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    assert (
        main(
            [
                "sync",
                "download",
                "--config",
                cfg,
                "--staging-id",
                "s1",
                "--key-file",
                str(key_file),
                "--known-hosts",
                str(kh_file),
            ],
            runner=fake_dl_runner,
        )
        == 0
    )
    assert "скачано файлов=3" in capsys.readouterr().out

    # 5. Diff
    assert main(["sync", "diff", "--config", cfg, "--staging-id", "s1"]) == 0
    diff_out = capsys.readouterr().out
    assert "новых=1, изменено=1, конфликтов=1" in diff_out
    assert "[CONFLICT] conflict.py" in diff_out

    # 6. Apply
    assert main(["sync", "apply", "--config", cfg, "--staging-id", "s1"]) == 0
    apply_out = capsys.readouterr().out
    assert "применено=2, сохранено конфликтных копий=1" in apply_out
    assert (work / "hello.py").read_text() == "print('v2 from server')\n"
    assert (work / "conflict.py").read_text() == "local edit\n"
    assert (work / "conflict.py.conflict-s1").read_text() == "server edit\n"


def test_cli_server_status_worker_check_and_clean(tmp_path: Path, capsys):
    cfg, _, _ = write_server_cfg(tmp_path)
    assert main(["server", "status", "--config", cfg, "--offline"]) == 0
    assert "srv-1" in capsys.readouterr().out

    assert main(["server", "worker", "restart", "--config", cfg, "--offline"]) == 0
    assert "действие=restart -> статус=running" in capsys.readouterr().out

    assert main(["server", "check", "pytest", "--config", cfg, "--offline"]) == 0
    assert "пресет проверки pytest на srv-1: queued" in capsys.readouterr().out

    assert main(["server", "clean", "--keep", "2", "--config", cfg, "--offline"]) == 0
    assert "очистка staging на srv-1: оставлено=2" in capsys.readouterr().out


def test_cli_doctor_passes_and_catches_bad_known_hosts(tmp_path: Path, capsys):
    cfg, key_file, kh_file = write_server_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    assert (
        main(
            [
                "doctor",
                "--config",
                cfg,
                "--key-file",
                str(key_file),
                "--known-hosts",
                str(kh_file),
            ],
            deps,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "[OK] server.ssh_key" in out
    assert "[OK] server.known_hosts" in out

    # Corrupt known_hosts fingerprint -> doctor exits 1
    bad_line, _ = _make_known_hosts("example.invalid", b"wrong-key-blob-9999")
    kh_file.write_text(bad_line + "\n", encoding="utf-8")
    assert (
        main(
            [
                "doctor",
                "--config",
                cfg,
                "--key-file",
                str(key_file),
                "--known-hosts",
                str(kh_file),
            ],
            deps,
        )
        == 1
    )
    assert "[FAIL] server.known_hosts" in capsys.readouterr().out


def test_cli_chat_interactive_slash_commands_and_task(tmp_path: Path, capsys):
    cfg = write_local_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="interactive done")]), FakeBridge())

    commands = iter(
        [
            "/help",
            "/mode always",
            "сделай тестовую задачу",
            "/status",
            "/agents",
            "/steer root.1 проверь граничный случай",
            "/preset pytest",
            "/clear",
            "/exit",
        ]
    )

    rc = main(["chat", "--blocking-turn", "--config", cfg], deps, input_fn=lambda _prompt: next(commands))
    assert rc == 0
    out = capsys.readouterr().out
    assert "Доступные слэш-команды:" in out
    assert "режим подтверждения: always" in out
    assert "итог: interactive done" in out
    assert "• root [lead] — reported (finish)" in out
    assert "steer отправлен агенту root.1: проверь граничный случай" in out
    assert "пресет pytest на сервере local: queued" in out
    assert "контекст чата очищен." in out


def test_chat_offline_with_server_profile_runs_the_local_turn(tmp_path: Path, capsys):
    """`[server]` + explicit `--offline` is the documented local test mode, not a refusal and not a silent fallback."""
    cfg, _, _ = write_server_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="offline done")]), FakeBridge())
    commands = iter(["локальная задача", "/exit"])

    rc = main(["chat", "--offline", "--blocking-turn", "--config", cfg], deps, input_fn=lambda _prompt: next(commands))

    assert rc == 0
    captured = capsys.readouterr()
    assert "итог: offline done" in captured.out
    # W045-02: the default careful approval mode no longer implies an intake interview.
    assert "intake-вопрос" not in captured.out and "spec одобрена" not in captured.out
    assert "локальный offline-режим" in captured.err
    assert "раздел [server] не используется" in captured.out


def test_doctor_local_mode_checks_model_and_jev_without_injected_deps(tmp_path: Path, capsys, monkeypatch):
    """The real CLI path (no `deps=` injection) still performs the LOCAL model/JEV checks."""
    # Мост включён явно: с 0.1.4.0 JEV по умолчанию off (решение владельца 2026-12-11).
    cfg = write_local_cfg(tmp_path, jev="on")

    class Model:
        def __init__(self, _cfg, **_kwargs):
            pass

        def check(self):
            return True

    class Bridge:
        def __init__(self, *_args, **_kwargs):
            pass

        def reachable(self):
            return False

    monkeypatch.setattr(cli, "HttpModel", Model)
    monkeypatch.setattr(cli, "HttpJevBridge", Bridge)

    rc = main(["doctor", "--json", "--config", cfg])

    checks = json.loads(capsys.readouterr().out)["checks"]
    assert rc == 1
    assert checks["model"]["status"] == "ok"
    assert checks["jev"]["status"] == "fail"


def test_json_final_item_and_text_report_warn_that_jev_is_off(tmp_path: Path, capsys):
    """S133-15: the owner-chosen JEV-off mode is stated in the final item and text report."""
    cfg = write_local_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="jev off done")]), FakeBridge())

    assert main(["run", "--json", "task", "--config", cfg], deps) == 0
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    item = next(e["item"] for e in events if e.get("type") == "item.completed" and e["item"]["id"] == "final")
    assert item["warnings"] == ["JEV выключен (решение владельца): опасные действия без второго мнения"]

    deps, _ = make_deps(FakeModel([act("finish", summary="jev off done")]), FakeBridge())
    assert main(["run", "task", "--config", cfg], deps) == 0
    assert "JEV выключен (решение владельца): опасные действия без второго мнения" in capsys.readouterr().out


def test_acp_docs_row_pins_the_actual_wire_permission_method(capsys):
    """Docs and production CLI help must name ACP v1 `session/request_permission` with `toolCallId`."""
    import re

    from sqwidix import cli

    root = Path(__file__).resolve().parents[2]
    doc = (root / "docs" / "harness" / "РАСШИРЕНИЯ.md").read_text(encoding="utf-8")
    rows = [line for line in doc.splitlines() if line.startswith("| `acp` |")]
    assert len(rows) == 1, "в РАСШИРЕНИЯ.md должна быть ровно одна строка CLI-команды `acp`"
    row = rows[0]
    assert "ACP v1" in row
    assert "session/request_permission" in row
    assert "toolCallId" in row
    assert "requestPermission" not in row

    source = (root / "harness" / "src" / "harness" / "acp.py").read_text(encoding="utf-8")
    assert "ACP_PROTOCOL_VERSION = 1" in source
    assert '"session/requestPermission"' not in source
    assert re.search(
        r'"method":\s*"session/request_permission".*?"toolCall":\s*\{[^}]*"toolCallId":\s*call_id',
        source,
        re.DOTALL,
    ), "acp.py должен отправлять session/request_permission с toolCall.toolCallId"

    top_help = cli._build_parser().format_help()
    parser_acp_rows = [
        line for line in top_help.splitlines() if line.strip().startswith("acp ")
    ]
    assert len(parser_acp_rows) == 1, "в справке верхнего уровня должна быть одна строка команды `acp`"
    assert "ACP v1" in parser_acp_rows[0]
    assert "session/request_permission" in parser_acp_rows[0]
    assert "toolCallId" in parser_acp_rows[0]
    assert "requestPermission" not in parser_acp_rows[0]

    with pytest.raises(SystemExit) as top_exit:
        cli.main(["--help"])
    assert top_exit.value.code == 0
    top_output = capsys.readouterr().out
    top_acp_rows = [
        line for line in top_output.splitlines() if line.strip().startswith("acp ")
    ]
    assert len(top_acp_rows) == 1, "sqwidix --help должен показывать одну строку команды `acp`"
    assert "ACP v1" in top_acp_rows[0]
    assert "session/request_permission" in top_acp_rows[0]
    assert "toolCallId" in top_acp_rows[0]
    assert "requestPermission" not in top_output

    with pytest.raises(SystemExit) as acp_exit:
        cli.main(["acp", "--help"])
    assert acp_exit.value.code == 0
    acp_output = capsys.readouterr().out
    assert "ACP v1" in acp_output
    assert "session/request_permission" in acp_output
    assert "toolCallId" in acp_output
    assert "requestPermission" not in acp_output
