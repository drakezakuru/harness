"""Room 1 evidence: every cited claim in SPEC.md resolves to the analysed source copy."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "rooms" / "researcher" / "source"
SPEC_R1 = ROOT / "rooms" / "researcher" / "SPEC.md"
SPEC_R2 = ROOT / "rooms" / "implementer" / "SPEC.md"

# (area, file, 1-based line, required substring on that line)
CITATIONS = [
    ("ARCH", "agent/provider_registry.py", 50, "self._generation = 0"),
    ("ARCH", "agent/provider_registry.py", 134, "def restore_registration("),
    ("ARCH", "gateway/platform_registry.py", 396, "def create_adapter("),
    ("ARCH", "gateway/platform_registry.py", 409, "if not deps_ok and entry.ensure_deps_fn is not None:"),
    ("ARCH", "gateway/control_socket.py", 34, "_MAX_REQUEST_BYTES = 64 * 1024"),
    ("ARCH", "gateway/control_socket.py", 201, "def handle_request_line("),
    ("SESSION", "agent/subagent_lifecycle.py", 36, "class SubagentState(str, enum.Enum):"),
    ("SESSION", "agent/subagent_lifecycle.py", 393, "def _capability("),
    ("SESSION", "agent/subagent_lifecycle.py", 165, "def bind_subagent_parent("),
    ("SESSION", "gateway/lifecycle_ledger.py", 39, "def get_lifecycle_sentinel_path("),
    ("SESSION", "gateway/lifecycle_ledger.py", 266, "def record_startup("),
    ("STREAM", "gateway/stream_consumer.py", 46, "_DONE = object()"),
    ("STREAM", "gateway/stream_consumer.py", 330, "def delivered_final_matches("),
    ("STREAM", "gateway/stream_consumer.py", 527, "def on_delta("),
    ("STREAM", "gateway/stream_consumer.py", 729, "def _should_edit("),
    ("SKILLS", "agent/skill_bundles.py", 38, "def _max_mtime("),
    ("SKILLS", "agent/skill_bundles.py", 82, "def scan_bundles("),
    ("SKILLS", "agent/skill_bundles.py", 125, "def build_bundle_invocation_message("),
    ("TOOLS", "tools/daemon_pool.py", 23, "class DaemonThreadPoolExecutor(ThreadPoolExecutor):"),
    ("TOOLS", "tools/daemon_pool.py", 32, "ctx = copy_context()"),
    ("ORCH", "agent/subagent_lifecycle.py", 219, "_REQUEST_REJECTIONS"),
    ("ORCH", "agent/subagent_lifecycle.py", 245, "def launch("),
    ("POLICY", "gateway/hosted_room_execution_policy.py", 21, "def _policy_digest("),
    ("POLICY", "gateway/hosted_room_execution_policy.py", 41, "def from_mapping("),
    ("POLICY", "gateway/hosted_room_execution_policy.py", 116, "def bind_room_execution_policy("),
    ("DELIVERY", "gateway/delivery_ledger.py", 41, "RECOVERED_MARKER ="),
    ("DELIVERY", "gateway/delivery_ledger.py", 264, "def compute_obligation_id("),
    ("DELIVERY", "gateway/delivery_ledger.py", 151, "def retry_not_before("),
    ("DELIVERY", "gateway/delivery_ledger.py", 368, "def sweep_recoverable("),
    ("DELIVERY", "gateway/authz_mixin.py", 614, "def _is_user_authorized("),
    ("DELIVERY", "gateway/profile_routing.py", 70, "def specificity("),
    ("DELIVERY", "gateway/readiness.py", 97, "def collect_runtime_readiness("),
]

AREAS = {"ARCH", "SESSION", "STREAM", "SKILLS", "TOOLS", "ORCH", "POLICY", "DELIVERY"}


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_source_copy_matches_manifest() -> None:
    manifest = json.loads((ROOT / "rooms" / "researcher" / "source-manifest.json").read_text())
    assert set(manifest["files"]) == {str(p.relative_to(SRC)) for p in SRC.rglob("*") if p.is_file()}
    for rel, digest in manifest["files"].items():
        assert _sha(SRC / rel) == digest, rel


def test_spec_is_hash_pinned_between_rooms() -> None:
    manifest = json.loads((ROOT / "rooms" / "implementer" / "inputs-manifest.json").read_text())
    assert list(manifest["inputs"]) == ["SPEC.md"]
    assert _sha(SPEC_R1) == _sha(SPEC_R2) == manifest["inputs"]["SPEC.md"]


def test_every_area_is_cited() -> None:
    assert {area for area, *_ in CITATIONS} == AREAS
    assert len(CITATIONS) >= 32


def test_citations_resolve_to_exact_lines() -> None:
    checked = 0
    for area, rel, line, needle in CITATIONS:
        text = (SRC / rel).read_text(encoding="utf-8").splitlines()
        assert 1 <= line <= len(text), (area, rel, line)
        actual = text[line - 1]
        assert needle in actual, f"{rel}:{line}: expected {needle!r}, got {actual!r}"
        checked += 1
    assert checked == len(CITATIONS)


def test_spec_contains_all_acceptance_scenarios() -> None:
    spec = SPEC_R1.read_text(encoding="utf-8")
    for number in range(1, 17):
        assert f"AC-{number:02d}" in spec
    for citation in CITATIONS:
        assert citation[1] in spec, citation[1]
