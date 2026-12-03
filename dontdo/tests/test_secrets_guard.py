"""B1/B2/B6/B7: guard секретов. Образцы собираются на лету — репозиторий не содержит их буквально."""

import json
import subprocess
from pathlib import Path

import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import (
    REDACTED,
    assert_no_secrets,
    find_in_text,
    redact_text,
    scan_json,
    scan_lines,
)
from dontdo.tests.repository_secret_fixtures import validate_fixture_attestations

REPO = Path(__file__).resolve().parents[2]

SAMPLES = {
    "llm_key": "sk-" + "a1B2" * 8,
    "aws_key": "AKIA" + "ABCDEFGH" * 2,
    "github_token": "ghp_" + "x9Y8" * 10,
    "slack_token": "xoxb-" + "1234567890-abcdef",
    "telegram_bot_token": "123456789:" + "A" * 35,
    "private_key": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "bearer": "Bearer " + "q" * 30,
    "jwt": "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12,
    "assigned_secret": "password = " + "p" * 20,
}


@pytest.mark.parametrize("kind", sorted(SAMPLES))
def test_every_pattern_detects_its_synthetic_sample_and_redacts_it(kind):
    sample = SAMPLES[kind]
    assert kind in find_in_text(f"тут {sample} конец")
    cleaned, kinds = redact_text(f"тут {sample} конец")
    assert kind in kinds and REDACTED in cleaned and sample not in cleaned


def test_ordinary_identifiers_are_not_flagged():
    clean = [
        "sha256:" + "a" * 64,
        "123e4567-e89b-42d3-a456-426614174000",
        "token_hash",
        "Курсор опаковый: " + "Zm9v" * 20,
        "AKIA в тексте без хвоста",
    ]
    for text in clean:
        assert find_in_text(text) == [], text


def test_scan_json_finds_values_and_sensitive_keys_without_echoing_them():
    payload = {"ok": 1, "items": [{"note": SAMPLES["llm_key"]}], "password": "hunter2hunter2", "nested": {"cookie": "a=b"}}
    found = {(f.kind, f.path) for f in scan_json(payload)}
    assert ("llm_key", "$.items[0].note") in found
    assert ("sensitive_key", "$.password") in found
    assert ("sensitive_key", "$.nested.cookie") in found
    assert scan_json({"password": REDACTED, "token_hash": "sha256:" + "a" * 64}) == []


def test_assert_no_secrets_raises_guard_violation_with_rule_and_code():
    with pytest.raises(GuardViolation) as caught:
        assert_no_secrets({"payload": {"k": SAMPLES["github_token"]}}, rule="B7")
    assert caught.value.rule == "B7" and caught.value.code == "validation_error"
    assert SAMPLES["github_token"] not in str(caught.value)
    assert_no_secrets({"payload": {"k": "обычный текст"}})


def test_scan_lines_reports_line_numbers():
    assert scan_lines(["ok", f"x {SAMPLES['aws_key']}", "ok"]) == [(2, "aws_key")]


def _tracked_and_new_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=REPO, capture_output=True, check=True,
        ).stdout.decode().split("\0")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("не git-репозиторий")
    return [REPO / p for p in out if p]


def test_repository_files_contain_no_secrets():
    """B1: ни в отслеживаемых, ни в новых неигнорируемых файлах нет распознаваемых секретов."""
    findings_by_path = {}
    scanned_paths = set()
    # корпус публичных пресетов (researchers/ramzes/jailbreaks) — скачанный сторонний
    # контент с примерами-плейсхолдерами, не наш код; секретов владельца там быть не может
    corpus = REPO / "researchers" / "ramzes" / "jailbreaks"
    for path in _tracked_and_new_files():
        if not path.is_file():
            continue
        # Симлинк не содержит байтов: его цель уже сканируется под каноническим
        # путём, а манифест аттестации симлинки не принимает (см. _safe_regular_file).
        if path.is_symlink():
            continue
        if corpus in path.parents:
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        relative_path = path.relative_to(REPO).as_posix()
        scanned_paths.add(relative_path)
        hits = scan_lines(lines)
        if hits:
            findings_by_path[relative_path] = hits

    validate_fixture_attestations(
        REPO,
        REPO / "dontdo" / "tests" / "fixtures" / "repository-secret-fixtures.json",
        findings_by_path,
        scanned_paths,
        allow_absent_paths=True,
    )


def test_json_roundtrip_of_redacted_payload_is_clean():
    cleaned, _ = redact_text(json.dumps({"a": SAMPLES["llm_key"]}))
    assert find_in_text(cleaned) == []


def _b64(text: str) -> str:
    import base64

    return base64.b64encode(text.encode()).decode()


@pytest.mark.parametrize(
    "mask",
    [
        lambda s: "".join(c + "\u200b" for c in s),
        lambda s: s.replace("-", "%2D").replace("_", "%5F").replace("sk", "%73%6B"),
        lambda s: "".join(f"%{b:02X}" for b in s.encode()),
        lambda s: _b64(s),
        lambda s: _b64(s).replace("+", "-").replace("/", "_").rstrip("="),
    ],
)
def test_masked_secret_is_found_and_redacted(mask):
    sample = SAMPLES["llm_key"]
    masked = f"ключ: {mask(sample)} конец"
    assert find_in_text(masked) != []
    cleaned, kinds = redact_text(masked)
    assert kinds and REDACTED in cleaned
    assert sample not in cleaned and mask(sample) not in cleaned
    assert find_in_text(cleaned) == []


def test_unmasking_leaves_ordinary_text_alone():
    ordinary = "100%25 надёжно, цена 50% off \u200b и %zz, " + _b64("обычный текст без секретов, просто длинный")
    assert find_in_text(ordinary) == []
    assert redact_text(ordinary) == (ordinary, [])


def test_access_and_refresh_tokens_in_plain_text_and_urls_are_found():
    from dontdo.guards.secrets import find_in_text, redact_text

    for text in (
        "https://x.example/cb?access_token=abcdefghijkl" + "mnop1234",
        "refresh_token=abcdefghijkl" + "mnop1234",
        "x_api_key: abcdefghijkl" + "mnop1234",
    ):
        assert find_in_text(text), text
        assert "abcdefghijklmnop" not in redact_text(text)[0]
    assert not find_in_text("tokenizer=abcdefghijklmnop1234 and author=abcdefghijklmnop1234")
