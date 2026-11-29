"""Input isolation for room 2: only the hash-pinned SPEC.md is an input."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMPLEMENTER = ROOT / "rooms" / "implementer"
SRC = ROOT / "src" / "hermesrooms"
TESTS = ROOT / "tests"

FORBIDDEN = [
    "roy-base",
    "licensed/hermes",
    "rooms/researcher/source",
    "provider_registry.py",
    "subagent_lifecycle.py",
    "skill_bundles.py",
    "daemon_pool.py",
    "authz_mixin.py",
    "control_socket.py",
    "delivery_ledger.py",
    "platform_registry.py",
    "profile_routing.py",
    "hosted_room_execution_policy.py",
    "stream_consumer.py",
    "lifecycle_ledger.py",
]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_implementer_inputs_are_spec_only() -> None:
    manifest = json.loads((IMPLEMENTER / "inputs-manifest.json").read_text())
    files = {str(path.relative_to(IMPLEMENTER)) for path in IMPLEMENTER.rglob("*") if path.is_file()}
    assert files == {"SPEC.md", "inputs-manifest.json"}
    assert list(manifest["inputs"]) == ["SPEC.md"]
    assert _sha(IMPLEMENTER / "SPEC.md") == manifest["inputs"]["SPEC.md"]


def test_spec_hash_matches_room1() -> None:
    assert _sha(IMPLEMENTER / "SPEC.md") == _sha(ROOT / "rooms" / "researcher" / "SPEC.md")


def test_implementation_and_tests_have_no_source_paths() -> None:
    files = sorted(
        path for path in (*SRC.rglob("*.py"), *TESTS.glob("test_*.py"))
        if path.is_file() and path.name not in {
            "test_room1_spec_verification.py",
            "test_room2_isolation.py",
        }
    )
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        for token in FORBIDDEN:
            assert token not in text, f"{path.name} contains forbidden source reference {token!r}"


def test_roles_declare_both_rooms() -> None:
    researcher = (ROOT / "roles" / "research" / "researcher.md").read_text(encoding="utf-8")
    implementer = (ROOT / "roles" / "implement" / "implementer.md").read_text(encoding="utf-8")
    assert "rooms/researcher/source/" in researcher
    assert "только" in implementer.lower()
    assert "SPEC.md" in implementer
    assert "изоляция" in implementer.lower()
