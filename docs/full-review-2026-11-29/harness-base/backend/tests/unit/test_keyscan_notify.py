"""Почтальон keyscan: дедуп по .notified (все обработанные, не только ушедшие), маска в тексте, без сырого ключа.

Модуль грузится по пути (researchers/ — не пакет), прод-файлы (/opt/keyscan, /etc) не трогаются:
пути подменены на tmp_path, отправка — на журнал вызовов.
"""

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]  # файл в tests/unit/ — на уровень глубже
SPEC = importlib.util.spec_from_file_location("keyscan_notify", ROOT / "researchers" / "scanners" / "keyscan" / "keyscan-notify.py")
notify = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = notify
SPEC.loader.exec_module(notify)


def finding(valid, sha, provider="groq", masked="gsk_12…3456", source="github: https://github.com/o/r/blob/HEAD/.env"):
    return {"ts": "2026-10-18T02:12:00Z", "provider": provider, "masked": masked, "sha256": sha, "valid": valid, "source": source}


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def test_select_new_returns_only_notifiable_and_marks_everything_processed(tmp_path):
    findings, notified = tmp_path / "findings.jsonl", tmp_path / ".notified"
    write_jsonl(findings, [finding("live", "a" * 64), finding("dead", "b" * 64), finding("unknown", "c" * 64), finding("no-funds", "d" * 64)])
    notified.write_text("a" * 64 + "\n", encoding="utf-8")  # уже уходило раньше
    rows, processed = notify.select_new(str(findings), str(notified))
    # legacy-запись без `|` — бэклог: уходит один раз, с пометкой
    assert [(r["sha256"], bool(r.get("_notify_legacy"))) for r in rows] == [("a" * 64, True), ("d" * 64, False)]
    # отметка хранит вердикт `sha|valid`, и отмечаются все прочитанные
    assert sorted(processed) == sorted(f"{sha}|{verdict}" for sha, verdict in
                                       (("a" * 64, "live"), ("b" * 64, "dead"), ("c" * 64, "unknown"), ("d" * 64, "no-funds")))


def test_message_names_each_key_by_mask_and_points_to_the_bot_section():
    text = notify.build_text([finding("live", "a" * 64), finding("no-funds", "d" * 64, provider="xai", masked="xai-12…wxyz")])
    assert "живых 1" in text
    assert "✅ groq gsk_12…3456 — o/r" in text
    assert "💰 xai xai-12…wxyz — o/r" in text
    assert "🗝 Сканер" in text and "/keys" in text
    assert "a" * 64 not in text  # отпечаток не уходит даже в TG владельца


def test_main_sends_once_and_records_all_processed(tmp_path, monkeypatch, capsys):
    findings, notified = tmp_path / "findings.jsonl", tmp_path / ".notified"
    write_jsonl(findings, [finding("live", "a" * 64), finding("dead", "b" * 64)])
    monkeypatch.setattr(notify, "FINDINGS", str(findings))
    monkeypatch.setattr(notify, "NOTIFIED", str(notified))
    monkeypatch.setattr(notify, "env", lambda name: "/dev/null" if name.endswith("TOKEN_FILE") else "9001")
    sent = []
    monkeypatch.setattr(notify, "send", lambda token, owner, text: sent.append(text))

    notify.main()
    assert len(sent) == 1 and "✅ groq" in sent[0]
    assert sorted(notified.read_text().split()) == sorted([f"{'a' * 64}|live", f"{'b' * 64}|dead"])  # и мёртвое отмечено

    notify.main()  # повторный прогон: отправки нет, дублей в .notified нет
    assert len(sent) == 1 and "новых нет" in capsys.readouterr().out


def test_main_without_new_still_records_dead_so_they_are_not_rescanned(tmp_path, monkeypatch, capsys):
    findings, notified = tmp_path / "findings.jsonl", tmp_path / ".notified"
    write_jsonl(findings, [finding("dead", "b" * 64)])
    monkeypatch.setattr(notify, "FINDINGS", str(findings))
    monkeypatch.setattr(notify, "NOTIFIED", str(notified))
    monkeypatch.setattr(notify, "env", lambda name: "/dev/null" if name.endswith("TOKEN_FILE") else "9001")
    monkeypatch.setattr(notify, "send", lambda *a: (_ for _ in ()).throw(AssertionError("не должно отправлять")))
    notify.main()
    assert "новых нет" in capsys.readouterr().out
    assert notified.read_text().split() == [f"{'b' * 64}|dead"]
