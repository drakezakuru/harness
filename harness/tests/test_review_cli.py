"""CLI-подключение review §6: start → feedback × 2 → integrate, идемпотентность и изоляция клиентов."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

from sqwidix.cli import main

CODE = 'def fmt(name):\n    return "Hello, " + name  # old-style\n'


def cli(state_dir: Path, *args: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main([*args, "--state-dir", str(state_dir)], stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def write_json(path: Path, payload: object) -> str:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def code_file(tmp_path: Path) -> str:
    path = tmp_path / "candidate.py"
    path.write_text(CODE, encoding="utf-8")
    return str(path)


def test_cli_two_client_flow_integrates_feedback(tmp_path: Path):
    state_dir = tmp_path / "review"
    src = code_file(tmp_path)
    f1 = write_json(tmp_path / "f1.json", [
        {"target": "old-style", "verdict": "dislike", "replacement": "f-string"},
        {"target": "def fmt", "verdict": "like"},
    ])
    f2 = write_json(tmp_path / "f2.json", [
        {"target": "old-style", "verdict": "dislike", "replacement": "f-string"},
        {"target": "return", "verdict": "like"},
    ])

    assert cli(state_dir, "review", "start", "r-1", "--code-file", src)[0] == 0
    assert cli(state_dir, "review", "feedback", "r-1", "--client", "client-1", "--items-file", f1)[0] == 0
    assert cli(state_dir, "review", "feedback", "r-1", "--client", "client-2", "--items-file", f2)[0] == 0

    result = tmp_path / "result.py"
    rc, out, err = cli(state_dir, "review", "integrate", "r-1", "--output", str(result), "--json")
    assert rc == 0, err
    payload = json.loads(out)
    assert payload["status"] == "integrated" and payload["revision"] == 1
    assert len(payload["integration"]["applied"]) == 1
    assert payload["integration"]["applied"][0]["agreed"] is True
    assert "f-string" in result.read_text(encoding="utf-8")
    assert "old-style" not in result.read_text(encoding="utf-8")

    rc, out, err = cli(state_dir, "review", "show", "r-1", "--json")
    assert rc == 0 and json.loads(out)["status"] == "integrated"
    assert len((state_dir / "review.jsonl").read_text(encoding="utf-8").splitlines()) == 4


def test_cli_repeat_commands_do_not_add_events(tmp_path: Path):
    state_dir = tmp_path / "review"
    src = code_file(tmp_path)
    f1 = write_json(tmp_path / "f1.json", [{"target": "old-style", "verdict": "dislike", "replacement": "f-string"}])
    f2 = write_json(tmp_path / "f2.json", [{"target": "old-style", "verdict": "dislike", "replacement": "f-string"}])
    commands = [
        ("start", "r-1", "--code-file", src),
        ("start", "r-1", "--code-file", src),
        ("feedback", "r-1", "--client", "client-1", "--items-file", f1, "--key", "k1"),
        ("feedback", "r-1", "--client", "client-1", "--items-file", f1, "--key", "k1"),
        ("feedback", "r-1", "--client", "client-2", "--items-file", f2),
        ("integrate", "r-1"),
        ("integrate", "r-1"),
    ]
    for command in commands:
        rc, _, err = cli(state_dir, "review", *command)
        assert rc == 0, err
    lines = (state_dir / "review.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert [json.loads(line)["kind"] for line in lines] == ["start", "feedback", "feedback", "integrate"]


def test_cli_client_view_never_leaks_other_client_before_integration(tmp_path: Path):
    state_dir = tmp_path / "review"
    src = code_file(tmp_path)
    f1 = write_json(tmp_path / "f1.json", [{"target": "old-style", "verdict": "like"}])
    cli(state_dir, "review", "start", "r-1", "--code-file", src)
    cli(state_dir, "review", "feedback", "r-1", "--client", "client-1", "--items-file", f1)

    rc, out, err = cli(state_dir, "review", "show", "r-1", "--client", "client-2", "--json")
    assert rc == 0, err
    assert "client-1" not in json.loads(out)["feedbacks"]
    rc, out, err = cli(state_dir, "review", "show", "r-1", "--client", "client-1", "--json")
    assert rc == 0 and "client-1" in json.loads(out)["feedbacks"]


def test_cli_integrate_requires_both_feedbacks_fails_loudly(tmp_path: Path):
    state_dir = tmp_path / "review"
    src = code_file(tmp_path)
    cli(state_dir, "review", "start", "r-1", "--code-file", src)
    rc, _out, err = cli(state_dir, "review", "integrate", "r-1")
    assert rc != 0
    assert "client-1" in err and "client-2" in err
    assert len((state_dir / "review.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_cli_bad_items_shape_fails_without_state_change(tmp_path: Path):
    state_dir = tmp_path / "review"
    src = code_file(tmp_path)
    bad = write_json(tmp_path / "bad.json", {"items": "не список"})
    cli(state_dir, "review", "start", "r-1", "--code-file", src)
    rc, _, err = cli(state_dir, "review", "feedback", "r-1", "--client", "client-2", "--items-file", bad)
    assert rc != 0 and "список" in err
    assert len((state_dir / "review.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_cli_missing_items_does_not_consume_client_slot(tmp_path: Path):
    state_dir = tmp_path / "review"
    assert cli(state_dir, "review", "start", "r-1", "--code-file", code_file(tmp_path))[0] == 0
    wrong = write_json(tmp_path / "wrong.json", {"item": []})
    args = ("review", "feedback", "r-1", "--client", "client-1", "--items-file")
    rc, out, err = cli(state_dir, *args, wrong, "--json")
    assert rc != 0 and "список items" in err
    assert json.loads(out)["code"] == "ReviewError"
    right = write_json(tmp_path / "right.json", {"items": [{"target": "return", "verdict": "like"}]})
    assert cli(state_dir, *args, right)[0] == 0
    assert len((state_dir / "review.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_cli_repeat_export_does_not_rewrite_unchanged_file(tmp_path: Path):
    state_dir = tmp_path / "review"
    src = code_file(tmp_path)
    old = '"Hello, " + name  # old-style'
    new = 'f"Hello, {name}"'
    feedback = write_json(tmp_path / "feedback.json", [{"target": old, "verdict": "dislike", "replacement": new}])
    assert cli(state_dir, "review", "start", "r-1", "--code-file", src)[0] == 0
    for client in ("client-1", "client-2"):
        assert cli(state_dir, "review", "feedback", "r-1", "--client", client, "--items-file", feedback)[0] == 0

    result = tmp_path / "result.py"
    args = ("review", "integrate", "r-1", "--output", str(result), "--json")
    rc, first, err = cli(state_dir, *args)
    assert rc == 0, err
    assert result.read_bytes() == CODE.replace(old, new).encode()
    os.utime(result, ns=(1_000_000_000, 1_000_000_000))
    stamp = result.stat().st_mtime_ns
    rc, second, err = cli(state_dir, *args)
    assert rc == 0, err
    assert result.stat().st_mtime_ns == stamp
    assert json.loads(first) == json.loads(second)
    assert len((state_dir / "review.jsonl").read_text(encoding="utf-8").splitlines()) == 4
