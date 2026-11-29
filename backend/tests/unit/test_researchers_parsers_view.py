"""Чтение all-finds.jsonl: новые первыми, битые строки пропускаются, секреты вычищаются."""

import json
from pathlib import Path

from dontdo.guards.secrets import redact_text
from swarmdeck.services import researchers_parsers_view


def row(found_at, source_type="discord", title="Free credits", excerpt="no secret here",
        credentials=False, url="https://example.test/post", what_free="10$ credits", **extra):
    return {
        "id": f"id-{found_at}",
        "source_type": source_type,
        "source_id": "srv",
        "url": url,
        "title": title,
        "what_free": what_free,
        "gate": "none",
        "value_guess": "medium",
        "excerpt": excerpt,
        "credentials_in_post": credentials,
        "found_at": found_at,
        "collector": f"{source_type}/collect.py",
        **extra,
    }


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def mail_what_free(separator=":", censor_password="pass123"):
    """Пара собирается на лету: в репозитории не должно быть литеральных пар."""
    return f"{'user'}@mail.ru{separator}{censor_password} (mail.ru) · spotify.com"


def test_missing_file_is_not_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(tmp_path / "нет.jsonl"))
    payload = researchers_parsers_view.query()
    assert payload == {
        "configured": False, "total": 0, "items": [],
        "path": None, "mtime": None, "age_s": None,
    }


def test_env_path_is_authoritative(tmp_path, monkeypatch):
    """Явный env не подменяется файлом из каталога кода."""
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(tmp_path / "нет.jsonl"))
    assert researchers_parsers_view.findings_path() is None


def test_stable_path_comes_right_after_env(monkeypatch):
    monkeypatch.delenv("SWARMDECK_PARSERS_FINDS", raising=False)
    candidates = researchers_parsers_view._candidates()
    assert candidates[0] == Path("/var/lib/swarmdeck/parsers/all-finds.jsonl")
    assert all("sources/parsers/out" in str(item) or "parsers/out" in str(item)
               for item in candidates[1:])


def test_newest_first_and_broken_lines_skipped(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    target.write_text(
        json.dumps(row("2026-11-01T00:00:00Z")) + "\n"
        + "{битая строка\n"
        + "null\n"
        + json.dumps(row("2026-11-02T00:00:00Z", source_type="telegram")) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    payload = researchers_parsers_view.query()
    assert payload["configured"] is True
    assert [item["source_type"] for item in payload["items"]] == ["telegram", "discord"]


def test_sorted_by_found_at_not_by_file_order(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    write_jsonl(target, [
        row("2026-11-02T00:00:00Z", title="Middle"),
        row("2026-11-03T00:00:00Z", title="Newest"),
        row("2026-11-01T00:00:00Z", title="Oldest"),
    ])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    payload = researchers_parsers_view.query()
    assert [item["title"] for item in payload["items"]] == ["Newest", "Middle", "Oldest"]


def test_quality_first_then_time_and_catalog_last(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    write_jsonl(target, [
        row("2026-11-05T00:00:00Z", source_type="mail", title="Low mail", value_guess="low"),
        row("2026-11-04T00:00:00Z", source_type="rss", title="Medium RSS", value_guess="medium"),
        row("2026-11-03T00:00:00Z", source_type="freetier", title="High catalog", value_guess="high"),
        row("2026-11-02T00:00:00Z", source_type="telegram", title="High TG newer", value_guess="high"),
        row("2026-11-01T00:00:00Z", source_type="telegram", title="High TG older", value_guess="high"),
    ])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    titles = [item["title"] for item in researchers_parsers_view.query()["items"]]
    assert titles == ["High TG newer", "High TG older", "High catalog", "Medium RSS", "Low mail"]


def test_excerpt_is_redacted_and_flag_survives(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    # Образцы собираются на лету: в репозитории не должно быть литеральных ключей.
    key = "sk-" + "abcdefghijklmnopqrstuvwx"
    token = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
    write_jsonl(target, [row(
        "2026-11-02T00:00:00Z",
        excerpt=f"key {key} and {token}",
        credentials=True,
    )])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    payload = researchers_parsers_view.query()
    item = payload["items"][0]
    assert key not in json.dumps(item)
    assert "ghp_" not in item["excerpt"]
    assert item["credentials_in_post"] is True


def test_title_and_what_free_are_redacted_too(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    secret = "sk-" + "abcdefghijklmnopqrstuv"
    write_jsonl(target, [row("2026-11-02T00:00:00Z", title=f"token {secret}",
                             what_free=f"free {secret}")])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    item = researchers_parsers_view.query()["items"][0]
    dumped = json.dumps(item)
    assert secret not in dumped
    assert item["title"].startswith("token ")
    assert item["what_free"].startswith("free ")


def test_mail_what_free_is_masked(tmp_path, monkeypatch):
    """Полная пара почты в API не уходит: `lo***@gmail.com:•••`."""
    target = tmp_path / "all-finds.jsonl"
    pair = mail_what_free()
    write_jsonl(target, [row("2026-11-02T00:00:00Z", source_type="mail",
                             title="us***@mail.ru — SMTP live", what_free=pair,
                             excerpt=pair, smtp="live", credentials=True)])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    payload = researchers_parsers_view.query()
    item = payload["items"][0]
    dumped = json.dumps(payload, ensure_ascii=False)
    assert "pass123" not in dumped
    assert "user@mail.ru" not in dumped
    assert item["what_free"].startswith("us***@mail.ru:•••")
    assert "(mail.ru)" in item["what_free"]  # остальное содержимое не теряется
    assert item["smtp"] == "live"


def test_mail_what_free_masked_for_space_separator(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    pair = mail_what_free(separator=" ")
    write_jsonl(target, [row("2026-11-02T00:00:00Z", source_type="mail", what_free=pair)])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    item = researchers_parsers_view.query()["items"][0]
    assert "pass123" not in json.dumps(item)
    assert item["what_free"].startswith("us***@mail.ru:•••")


def test_mail_excerpt_pair_is_redacted(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    pair = mail_what_free()
    write_jsonl(target, [row("2026-11-02T00:00:00Z", source_type="mail", excerpt=f"{pair} | snippet")])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    item = researchers_parsers_view.query()["items"][0]
    assert "pass123" not in json.dumps(item)


def test_public_fields_include_smtp_imap(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    write_jsonl(target, [
        row("2026-11-01T00:00:00Z", source_type="mail", smtp="live", imap="ok"),
        row("2026-11-02T00:00:00Z", source_type="discord"),
    ])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    items = researchers_parsers_view.query()["items"]
    assert items[0]["smtp"] == "" and items[0]["imap"] == ""
    assert items[1]["smtp"] == "live" and items[1]["imap"] == "ok"


def test_filters_and_pagination(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    write_jsonl(target, [
        row("2026-11-01T00:00:00Z", source_type="discord", title="One"),
        row("2026-11-02T00:00:00Z", source_type="telegram", title="Two"),
        row("2026-11-03T00:00:00Z", source_type="telegram", title="Three"),
    ])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    page = researchers_parsers_view.query(limit=1, offset=1, source="telegram")
    assert page["total"] == 2
    assert [item["title"] for item in page["items"]] == ["Two"]
    search = researchers_parsers_view.query(q="three")
    assert [item["title"] for item in search["items"]] == ["Three"]


def test_gate_value_guess_and_credentials_filters(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    write_jsonl(target, [
        row("2026-11-01T00:00:00Z", title="Card", gate="card", value_guess="high"),
        row("2026-11-02T00:00:00Z", title="Mail", source_type="mail", gate="none",
            value_guess="low", credentials=True),
        row("2026-11-03T00:00:00Z", title="Phone", gate="phone", value_guess="high"),
    ])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    assert [i["title"] for i in researchers_parsers_view.query(gate="card")["items"]] == ["Card"]
    assert [i["title"] for i in researchers_parsers_view.query(value_guess="high")["items"]] == \
        ["Phone", "Card"]
    credentials = researchers_parsers_view.query(only_credentials=True)
    assert credentials["total"] == 1
    assert [i["title"] for i in credentials["items"]] == ["Mail"]
    assert researchers_parsers_view.query(gate="card", value_guess="low")["total"] == 0


def test_query_and_summary_report_path_mtime_age(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    write_jsonl(target, [row("2026-11-01T00:00:00Z")])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    payload = researchers_parsers_view.query()
    assert payload["path"] == str(target)
    assert payload["mtime"].endswith("Z")
    assert payload["age_s"] >= 0
    summary = researchers_parsers_view.summary()
    assert summary["path"] == str(target)
    assert summary["mtime"] == payload["mtime"]
    assert summary["age_s"] >= 0


def test_summary_counts_sources(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    write_jsonl(target, [
        row("2026-11-01T00:00:00Z", source_type="discord"),
        row("2026-11-02T00:00:00Z", source_type="telegram", credentials=True),
        row("2026-11-03T00:00:00Z", source_type="telegram"),
    ])
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    summary = researchers_parsers_view.summary()
    assert summary["total"] == 3
    assert summary["by_source"] == {"discord": 1, "telegram": 2}
    assert summary["credentials_in_post"] == 1


def test_redact_text_cuts_email_password_pair():
    pair = mail_what_free()
    cleaned, kinds = redact_text(f"найдено {pair} конец")
    assert "pass123" not in cleaned
    assert "user@mail.ru" not in cleaned
    assert kinds
    assert redact_text("10$ credits, без секретов") == ("10$ credits, без секретов", [])