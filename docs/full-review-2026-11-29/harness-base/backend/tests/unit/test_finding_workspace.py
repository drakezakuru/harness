"""Папка находки: идемпотентная запись, отсутствие секретов, чтение индекса."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from swarmdeck.services import finding_workspace


def _offer() -> dict:
    return {
        "finding_id": "11111111-1111-1111-1111-111111111111",
        "revision": 1,
        "status": "new",
        "verification_status": "confirmed_terms",
        "terms": {
            "service_name": "Token Harbor",
            "canonical_url": "https://tokenharbor.ai/",
            "description": "Бесплатный тариф",
            "card_requirement": "none",
            "amounts": [{"amount": "100", "unit": "USD", "period": "month"}],
            "expires_at": None,
            "signup_required": True,
        },
        "assessment": {"worth_score": 70, "effort_score": 2},
        "offer_identity_id": "22222222-2222-2222-2222-222222222222",
        "offer_revision_id": "33333333-3333-3333-3333-333333333333",
        "change_summary": None,
    }


def _evidence() -> list[dict]:
    return [
        {
            "evidence_id": "44444444-4444-4444-4444-444444444444",
            "url": "https://tokenharbor.ai/pricing",
            "source_kind": "primary",
            "observation_status": "observed",
            "classification": "terms",
            "observed_at": "2026-10-19T00:00:00+00:00",
            "quote": "Free plan: 100 USD credits",
            "quote_locator": "main > pricing",
            "interpretation": "условия подтверждены",
            "credentials_redacted": False,
        }
    ]


def _attempts() -> list[dict]:
    return [
        {
            "claim_id": "55555555-5555-5555-5555-555555555555",
            "state": "failed",
            "route": "auto",
            "reasons": [],
            "task_id": "66666666-6666-6666-6666-666666666666",
            "proxy_id": None,
            "consumable_id": None,
            "note": "resource_wait",
            "created_at": "2026-10-19T00:01:00+00:00",
            "updated_at": "2026-10-19T00:02:00+00:00",
        }
    ]


def _waits() -> list[dict]:
    return [
        {
            "wait_id": "77777777-7777-7777-7777-777777777777",
            "task_id": "66666666-6666-6666-6666-666666666666",
            "reason": "owner",
            "question": "Браузер занят",
            "choices": [],
            "answer": None,
            "satisfied": False,
            "created_at": "2026-10-19T00:03:00+00:00",
            "satisfied_at": None,
        }
    ]


def test_disabled_without_directories(monkeypatch) -> None:
    monkeypatch.delenv("SWARMDECK_FINDINGS_DIR", raising=False)
    monkeypatch.delenv("SWARMDECK_ARTIFACT_DIR", raising=False)
    finding_id = uuid.uuid4()
    assert finding_workspace.workspace_root() is None
    assert finding_workspace.write_finding(finding_id, offer=_offer()) is None
    index = finding_workspace.read_index(finding_id)
    assert index["enabled"] is False


def test_writes_folder_and_documents(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARMDECK_FINDINGS_DIR", str(tmp_path))
    finding_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    folder = finding_workspace.write_finding(
        finding_id, offer=_offer(), evidence=_evidence(), attempts=_attempts(), waits=_waits()
    )
    assert folder == tmp_path / str(finding_id)
    for name in ("README.md", "offer.md", "offer.json", "attempts/claim.json", "waits.json"):
        assert (folder / name).is_file(), name
    assert list((folder / "evidence").glob("*.md"))
    readme = (folder / "README.md").read_text(encoding="utf-8")
    assert "Token Harbor" in readme
    assert "resource_wait" in readme
    # права закрытые
    assert oct(os.stat(folder).st_mode & 0o777) == "0o700"
    assert oct(os.stat(folder / "offer.md").st_mode & 0o777) == "0o600"


def test_second_write_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARMDECK_FINDINGS_DIR", str(tmp_path))
    finding_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    folder = finding_workspace.write_finding(finding_id, offer=_offer())
    assert folder is not None
    stamp = (folder / "offer.md").stat().st_mtime_ns
    finding_workspace.write_finding(finding_id, offer=_offer())
    assert (folder / "offer.md").stat().st_mtime_ns == stamp
    assert (folder / ".sync.json").is_file()


def test_changed_offer_rewrites(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARMDECK_FINDINGS_DIR", str(tmp_path))
    finding_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    folder = finding_workspace.write_finding(finding_id, offer=_offer())
    first = (folder / "offer.md").stat().st_mtime_ns
    changed = _offer()
    changed["terms"]["description"] = "Новое описание"
    finding_workspace.write_finding(finding_id, offer=changed)
    assert "Новое описание" in (folder / "offer.md").read_text(encoding="utf-8")
    assert (folder / "offer.md").stat().st_mtime_ns >= first


def test_index_lists_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARMDECK_FINDINGS_DIR", str(tmp_path))
    finding_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    finding_workspace.write_finding(finding_id, offer=_offer(), evidence=_evidence())
    index = finding_workspace.read_index(finding_id)
    assert index["enabled"] is True
    paths = {item["path"] for item in index["files"]}
    assert {"README.md", "offer.md", "offer.json", "attempts/claim.json", "waits.json"} <= paths
    assert "offer.md" in index["documents"]
    assert ".sync.json" not in paths


def test_stale_evidence_removed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARMDECK_FINDINGS_DIR", str(tmp_path))
    finding_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    finding_workspace.write_finding(finding_id, offer=_offer(), evidence=_evidence())
    folder = finding_workspace.finding_dir(finding_id)
    assert folder is not None
    assert len(list((folder / "evidence").iterdir())) == 1
    finding_workspace.write_finding(finding_id, offer=_offer(), evidence=[])
    assert list((folder / "evidence").iterdir()) == []
