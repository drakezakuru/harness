"""D10 local `review session` output-boundary and source-safety tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
from pathlib import Path

import pytest

from sqwidix.cli import EXIT_OK, EXIT_UNAVAILABLE, EXIT_USAGE, main


def _dir(path: Path) -> Path:
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)
    return path


def _fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    raw: bytes | None = None,
    checkpoint: bytes | None = None,
    marker: bytes | None = None,
) -> dict[str, Path]:
    root = _dir(tmp_path / "review-private")
    home = _dir(root / "home")
    for var in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(home))
    ws = _dir(root / "ws")
    sessions = _dir(root / "sessions")
    sdir = _dir(sessions / "s-review")
    journal = sdir / "session.jsonl"
    if raw is None:
        raw = (
            b'{"kind":"start","task":"review task","agent":"root"}\n'
            b'{"kind":"report","summary":"review done","agent":"root","stop_reason":"finish","steps":1,"usd":0.0}\n'
        )
    journal.write_bytes(raw)
    os.chmod(journal, 0o600)
    if checkpoint is not None:
        cp = sdir / "checkpoint.json"
        cp.write_bytes(checkpoint)
        os.chmod(cp, 0o600)
    if marker is not None:
        mk = sdir / ".cancelled"
        mk.write_bytes(marker)
        os.chmod(mk, 0o600)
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


def _invoke(argv: list[str], *, fail_owner: bool = False) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()

    def owner_factory(_cfg):
        raise AssertionError("review session must not open an owner/provider client")

    kwargs = {"owner_factory": owner_factory} if fail_owner else {}
    rc = main(argv, stdout=out, stderr=err, stdin=io.StringIO(""), **kwargs)
    return rc, out.getvalue(), err.getvalue()


def test_review_default_stdout_redacts_and_creates_no_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    synth_key = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    protected_text = "Authorization: Bearer " + synth_key
    raw = (
        json.dumps({"kind": "start", "task": "review goal " + protected_text, "agent": "root"}).encode() + b"\n"
        + json.dumps({
            "kind": "report", "summary": "summary " + protected_text,
            "agent": "root", "stop_reason": "finish",
        }).encode() + b"\n"
    )
    fixture = _fixture(tmp_path, monkeypatch, raw=raw)
    before = fixture["journal"].read_bytes()
    entries_before = {p.name for p in fixture["sdir"].iterdir()}

    rc, out, err = _invoke(["review", "session", "s-review", "--config", str(fixture["cfg"])], fail_owner=True)
    assert rc == EXIT_OK and err == ""
    assert out.startswith("# Отчёт сессии `s-review`")
    assert "review goal" in out
    assert "[секрет вырезан]" in out
    assert synth_key not in out
    assert synonym_safe(out)
    assert fixture["journal"].read_bytes() == before
    assert stat.S_IMODE(fixture["journal"].stat().st_mode) == 0o600
    assert {p.name for p in fixture["sdir"].iterdir()} == entries_before
    assert "SESSION.md" not in {p.name for p in fixture["sdir"].iterdir()}
    assert not (fixture["root"] / "SESSION.md").exists()


def synonym_safe(text: str) -> bool:
    return "Authorization" not in text or "[секрет вырезан]" in text


def test_review_output_new_and_existing_are_atomic_private_0600(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _fixture(tmp_path, monkeypatch)
    cfg = fixture["cfg"]
    rc_default, expected, _ = _invoke(["review", "session", "s-review", "--config", str(cfg)])
    assert rc_default == EXIT_OK
    before = fixture["journal"].read_bytes()

    new_out = fixture["root"] / "review-report.md"
    rc, out, err = _invoke(["review", "session", "s-review", "-o", str(new_out), "--config", str(cfg)], fail_owner=True)
    assert rc == EXIT_OK and err == ""
    assert "отчёт сохранён" in out
    assert new_out.read_text(encoding="utf-8") == expected
    assert stat.S_IMODE(new_out.stat().st_mode) == 0o600
    assert fixture["journal"].read_bytes() == before
    assert {p.name for p in fixture["root"].iterdir()} == {"config.toml", "home", "review-report.md", "sessions", "ws"}

    existing = fixture["root"] / "existing.md"
    existing.write_text("OLD REVIEW FILE", encoding="utf-8")
    os.chmod(existing, 0o644)
    rc2, out2, _err2 = _invoke(["review", "session", "s-review", "-o", str(existing), "--config", str(cfg)])
    assert rc2 == EXIT_OK and "отчёт сохранён" in out2
    assert existing.read_text(encoding="utf-8") == expected
    assert stat.S_IMODE(existing.stat().st_mode) == 0o600
    assert {p.name for p in fixture["root"].iterdir()} == {"config.toml", "existing.md", "home", "review-report.md", "sessions", "ws"}


def test_review_json_output_payload_and_file_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _fixture(
        tmp_path,
        monkeypatch,
        checkpoint=json.dumps({"finished": True, "steps": 3, "usd": 0.1}).encode(),
        marker=json.dumps({"version": 1, "reason": "owner stop"}).encode(),
    )
    out_file = fixture["root"] / "json-review.md"
    rc, out, err = _invoke(
        ["review", "session", "s-review", "--json", "-o", str(out_file), "--config", str(fixture["cfg"])]
    )
    assert rc == EXIT_OK and err == ""
    payload = json.loads(out)
    assert payload["type"] == "review" and payload["session_id"] == "s-review"
    assert payload["state"]["cancelled"] is True and payload["state"]["cancel_reason"] == "owner stop"
    assert payload["state"]["skipped_lines"] == 0
    assert payload["output"] == str(out_file)
    assert payload["report"] == out_file.read_text(encoding="utf-8")
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600


def test_review_rejects_secret_vcs_symlink_hardlink_and_directory_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fixture = _fixture(tmp_path, monkeypatch)
    root, cfg = fixture["root"], fixture["cfg"]
    before = hashlib.sha256(fixture["journal"].read_bytes()).hexdigest()

    for rel in (".env", ".git/config", "harness.toml", "id_rsa", "cert.pem"):
        target = root / rel
        rc, out, err = _invoke(
            ["review", "session", "s-review", "-o", str(target), "--config", str(cfg), "--json"]
        )
        assert rc == EXIT_USAGE and not target.exists()
        payload = json.loads(out)
        assert payload["type"] == "error" and payload["exit_code"] == EXIT_USAGE
        assert str(root) not in out and str(root) not in err
    assert not (root / ".git").exists()

    victim = root / "victim.txt"
    victim.write_text("VICTIM_REVIEW_UNCHANGED", encoding="utf-8")
    os.chmod(victim, 0o600)
    symlink_target = root / "review-link.md"
    symlink_target.symlink_to(victim)
    rc, out, err = _invoke(
        ["review", "session", "s-review", "-o", str(symlink_target), "--config", str(cfg), "--json"]
    )
    assert rc == EXIT_USAGE and victim.read_text(encoding="utf-8") == "VICTIM_REVIEW_UNCHANGED"
    assert json.loads(out)["exit_code"] == EXIT_USAGE

    dangling = root / "dangling.md"
    dangling.symlink_to(root / "absent-target")
    rc, _out, _err = _invoke(
        ["review", "session", "s-review", "-o", str(dangling), "--config", str(cfg)]
    )
    assert rc == EXIT_USAGE and dangling.is_symlink() and not (root / "absent-target").exists()

    real_parent = _dir(root / "real-review-parent")
    link_parent = root / "link-review-parent"
    link_parent.symlink_to(real_parent, target_is_directory=True)
    rc, _out, _err = _invoke(
        ["review", "session", "s-review", "-o", str(link_parent / "out.md"), "--config", str(cfg)]
    )
    assert rc == EXIT_USAGE and not (real_parent / "out.md").exists()

    hardlink_target = root / "hardlink.md"
    os.link(victim, hardlink_target)
    rc, _out, _err = _invoke(
        ["review", "session", "s-review", "-o", str(hardlink_target), "--config", str(cfg)]
    )
    assert rc == EXIT_USAGE and victim.read_text(encoding="utf-8") == "VICTIM_REVIEW_UNCHANGED"
    assert hardlink_target.stat().st_ino == victim.stat().st_ino

    out_dir = _dir(root / "review-outdir")
    rc, out, err = _invoke(
        ["review", "session", "s-review", "-o", str(out_dir), "--config", str(cfg), "--json"]
    )
    # Existing public `test_project_errors_are_machine_readable` expects the legacy
    # OSError classification (EXIT_UNAVAILABLE=4) for a directory target; the guard
    # still refuses before any source reading/writing or traceback.
    assert rc == EXIT_UNAVAILABLE and out_dir.is_dir()
    payload = json.loads(out)
    assert payload["type"] == "error" and payload["exit_code"] == EXIT_UNAVAILABLE
    assert "Traceback" not in err and str(root) not in err

    fifo = root / "review.fifo"
    os.mkfifo(fifo, 0o600)
    os.chmod(fifo, 0o600)
    rc, _out, _err = _invoke(
        ["review", "session", "s-review", "-o", str(fifo), "--config", str(cfg)]
    )
    assert rc == EXIT_USAGE and stat.S_ISFIFO(fifo.stat().st_mode)

    assert hashlib.sha256(fixture["journal"].read_bytes()).hexdigest() == before
    assert {p.name for p in fixture["sdir"].iterdir()} == {"session.jsonl"}


def test_review_rejects_source_clobber_checkpoint_overlap_and_inside_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    checkpoint = json.dumps({"finished": True, "steps": 2, "usd": 0.0}).encode()
    fixture = _fixture(tmp_path, monkeypatch, checkpoint=checkpoint)
    sdir, journal = fixture["sdir"], fixture["journal"]
    before_journal = journal.read_bytes()
    before_checkpoint = (sdir / "checkpoint.json").read_bytes()

    for target in (journal, sdir / "checkpoint.json", sdir / "extra.md", sdir / "sub" / "out.md"):
        rc, out, err = _invoke(
            ["review", "session", "s-review", "-o", str(target), "--config", str(fixture["cfg"]), "--json"]
        )
        assert rc == EXIT_USAGE and out
        payload = json.loads(out)
        assert payload["type"] == "error" and payload["exit_code"] == EXIT_USAGE
        assert str(fixture["root"]) not in err and "review task" not in err
    assert journal.read_bytes() == before_journal
    assert (sdir / "checkpoint.json").read_bytes() == before_checkpoint
    assert {p.name for p in sdir.iterdir()} == {"session.jsonl", "checkpoint.json"}


def test_review_rejects_loose_or_unsafe_sources_without_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _fixture(tmp_path, monkeypatch)
    sdir, journal = fixture["sdir"], fixture["journal"]
    review_out = fixture["root"] / "never.md"

    os.chmod(sdir, 0o755)
    rc, out, err = _invoke(
        ["review", "session", "s-review", "-o", str(review_out), "--config", str(fixture["cfg"])]
    )
    assert rc == EXIT_USAGE and out == "" and not review_out.exists()
    assert stat.S_IMODE(sdir.stat().st_mode) == 0o755
    os.chmod(sdir, 0o700)

    os.chmod(journal, 0o644)
    rc2, out2, _err2 = _invoke(
        ["review", "session", "s-review", "-o", str(review_out), "--config", str(fixture["cfg"])]
    )
    assert rc2 == EXIT_USAGE and out2 == "" and not review_out.exists()
    assert stat.S_IMODE(journal.stat().st_mode) == 0o644
    os.chmod(journal, 0o600)

    checkpoint = sdir / "checkpoint.json"
    checkpoint.write_text('{"finished":true}', encoding="utf-8")
    os.chmod(checkpoint, 0o644)
    rc3, out3, _err3 = _invoke(
        ["review", "session", "s-review", "-o", str(review_out), "--config", str(fixture["cfg"])]
    )
    assert rc3 == EXIT_USAGE and out3 == "" and not review_out.exists()
    assert stat.S_IMODE(checkpoint.stat().st_mode) == 0o644
    checkpoint.unlink()

    outside = fixture["root"] / "outside-checkpoint.json"
    outside.write_text('{"finished":true}', encoding="utf-8")
    os.chmod(outside, 0o600)
    checkpoint.symlink_to(outside)
    rc4, out4, _err4 = _invoke(
        ["review", "session", "s-review", "-o", str(review_out), "--config", str(fixture["cfg"])]
    )
    assert rc4 == EXIT_USAGE and out4 == "" and not review_out.exists()
    checkpoint.unlink()

    marker = sdir / ".cancelled"
    marker.symlink_to(outside)
    rc5, out5, _err5 = _invoke(
        ["review", "session", "s-review", "-o", str(review_out), "--config", str(fixture["cfg"])]
    )
    assert rc5 == EXIT_USAGE and out5 == "" and not review_out.exists()
    marker.unlink()
    assert {p.name for p in fixture["root"].iterdir()} == {"config.toml", "home", "outside-checkpoint.json", "sessions", "ws"}


def test_review_invalid_id_unknown_session_and_no_auto_file_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _fixture(tmp_path, monkeypatch, raw=b'{"kind":"start","task":"NEWLINE_REVIEW_MARKER"}\n')
    rc, out, err = _invoke(["review", "session", "ok\n", "--config", str(fixture["cfg"]), "--json"])
    assert rc == EXIT_USAGE and "NEWLINE_REVIEW_MARKER" not in out and "NEWLINE_REVIEW_MARKER" not in err
    assert "ok\n" not in err

    rc2, out2, err2 = _invoke(["review", "session", "nope", "--config", str(fixture["cfg"]), "--json"])
    assert rc2 == EXIT_USAGE and "не найдена" in err2
    payload2 = json.loads(out2)
    assert payload2["type"] == "error" and payload2["exit_code"] == EXIT_USAGE
    assert str(fixture["root"]) not in err2

    rc3, out3, err3 = _invoke(["review", "session", "s-review", "--config", str(fixture["cfg"]), "--json"], fail_owner=True)
    assert rc3 == EXIT_OK and err3 == ""
    payload3 = json.loads(out3)
    assert payload3["type"] == "review" and payload3["session_id"] == "s-review"
    assert str(fixture["root"]) not in out3


def test_review_default_newest_private_session_and_no_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _fixture(tmp_path, monkeypatch)
    later = _dir(fixture["sessions"] / "s-zzz")
    (later / "session.jsonl").write_bytes(b'{"kind":"start","task":"newest private task"}\n')
    os.chmod(later / "session.jsonl", 0o600)
    rc, out, err = _invoke(["review", "--config", str(fixture["cfg"]), "--json"])
    assert rc == EXIT_OK and err == ""
    payload = json.loads(out)
    assert payload["session_id"] == "s-zzz"
    assert payload["state"]["goal"] == "newest private task"

    empty = _dir(fixture["root"] / "empty-sessions")
    cfg2 = fixture["root"] / "empty.toml"
    cfg2.write_text(
        f'[workspace]\nroot = "{fixture["ws"]}"\n[session]\ndir = "{empty}"\n',
        encoding="utf-8",
    )
    os.chmod(cfg2, 0o600)
    rc2, out2, err2 = _invoke(["review", "--config", str(cfg2), "--json"])
    assert rc2 == EXIT_USAGE and "нет сессий для отчёта" in err2
    assert json.loads(out2)["message"] == "no_sessions"
    assert str(fixture["root"]) not in err2
