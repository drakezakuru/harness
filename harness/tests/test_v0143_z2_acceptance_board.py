"""Unit tests for Wave 1 Zone Z2-ACCEPTANCE-BOARD (Sqwidix 0.1.4.3).

Covers:
1. H08-S07-07: Structured `evidenceRefs` (`EvidenceRef`) verification fail-closed in `AcceptanceBoard`.
2. H08-S07-08: Defect-fingerprint stagnation in `AcceptanceBoard` & `zone_run`; Ed25519 package
   signature verification hook in `plugin_package` & immutable `CapabilityCeiling` in `plugin_capabilities`.
3. H08-S08-03: Post-review diff relevance check (`evaluate_review_impact` / `review_impact`).
4. H08-S10-14: `EvidenceSpan` (±3 tolerance), `StagnationDetector4`, A20 `Watchdog`, `IdempotentRetryOnce`.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from sqwidix.acceptance import (
    AcceptanceBoard,
    AcceptanceError,
    Criterion,
    EvidenceRef,
    EvidenceSpan,
    IdempotentRetryOnce,
    StagnationDetector4,
    Watchdog,
    evaluate_review_impact,
    review_impact,
    verify_evidence_ref,
)
from sqwidix.plugin_capabilities import CapabilityCeiling, CapabilityError
from sqwidix.plugin_package import (
    PluginPackageError,
    install_plugin_package,
    parse_plugin_package,
    update_plugin_package,
    verify_ed25519_signature,
)
from sqwidix.plugins import harness_version
from sqwidix.zone_plan import Zone, ZonePlan, Wave
from sqwidix.zone_run import ZoneRunner, ZoneState, compute_zone_defect_fingerprint


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    (root / "app.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_plugin_tar(manifest: dict, files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.USTAR_FORMAT) as tar:
        raw = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
        info = tarfile.TarInfo("plugin.json")
        info.size = len(raw)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(raw))
        for rel, content in files.items():
            finfo = tarfile.TarInfo(rel)
            finfo.size = len(content)
            finfo.mode = 0o644
            tar.addfile(finfo, io.BytesIO(content))
    return buf.getvalue()


def _manifest(**overrides) -> dict:
    data = {
        "name": "z2.signed",
        "version": "1.0.0",
        "description": "Signed test plugin",
        "engines": {"sqwidix": f">={harness_version()}"},
        "capabilities": ["fs.write"],
        "components": {"skills": ["skills/demo/SKILL.md"]},
    }
    data.update(overrides)
    return data


# =============================================================================
# 1. H08-S07-07: Structured evidenceRefs verification (fail-closed)
# =============================================================================


class TestEvidenceRefs:
    def test_file_commit_check_text_refs_verify_and_fail_closed(self, tmp_path: Path) -> None:
        head_sha = _make_git_repo(tmp_path)
        file_bytes = (tmp_path / "app.py").read_bytes()
        file_ref = EvidenceRef(kind="file", ref="app.py", fingerprint=_sha256(file_bytes))
        assert verify_evidence_ref(file_ref, workspace=tmp_path).ok

        # Stale / mismatched file digest fails closed
        stale_file_ref = EvidenceRef(kind="file", ref="app.py", fingerprint="0" * 64)
        res = verify_evidence_ref(stale_file_ref, workspace=tmp_path)
        assert not res.ok
        assert res.reason == "file_fingerprint_mismatch"

        # Path traversal fails closed
        bad_path_ref = EvidenceRef(kind="file", ref="../etc/passwd", fingerprint="a" * 64)
        assert not verify_evidence_ref(bad_path_ref, workspace=tmp_path).ok

        # Commit ref: valid & mismatched
        commit_ref = EvidenceRef(kind="commit", ref=head_sha, fingerprint=head_sha[:12])
        assert verify_evidence_ref(commit_ref, workspace=tmp_path).ok
        bad_commit = EvidenceRef(kind="commit", ref="deadbeef" * 5)
        assert verify_evidence_ref(bad_commit, workspace=tmp_path).reason == "commit_missing"

        # Check receipt ref: valid & mismatched
        receipt_digest = _sha256(b"pytest: 10 passed")
        check_ref = EvidenceRef(kind="check", ref="pytest", fingerprint=receipt_digest)
        assert verify_evidence_ref(check_ref, check_receipts={"pytest": receipt_digest}).ok
        assert not verify_evidence_ref(check_ref, check_receipts={"pytest": "1" * 64}).ok
        assert not verify_evidence_ref(check_ref, check_receipts={}).ok

        # Text snippet ref: valid & mismatched
        snippet = "exact verified output"
        text_ref = EvidenceRef(kind="text", ref="obs-1", fingerprint=_sha256(snippet.encode()), excerpt=snippet)
        assert verify_evidence_ref(text_ref).ok
        bad_text_ref = EvidenceRef(kind="text", ref="obs-1", fingerprint="f" * 64, excerpt=snippet)
        assert not verify_evidence_ref(bad_text_ref).ok

    def test_board_rejects_stale_refs_and_rechecks_on_finish_gate(self, tmp_path: Path) -> None:
        _make_git_repo(tmp_path)
        file_digest = _sha256((tmp_path / "app.py").read_bytes())
        board = AcceptanceBoard([
            Criterion("c1", "tool:edit", kind="tool_result"),
            Criterion("c2", "check:pytest", kind="check"),
        ])

        # Stale ref prevents closing c1
        stale = EvidenceRef(kind="file", ref="app.py", fingerprint="0" * 64)
        assert not board.record_tool_result("c1", ok=True, evidence_refs=[stale], workspace=tmp_path)
        assert board.get("c1").status == "open"

        # Valid ref closes c1 and c2
        good_file = EvidenceRef(kind="file", ref="app.py", fingerprint=file_digest)
        receipt = _sha256(b"ok")
        good_check = EvidenceRef(kind="check", ref="pytest", fingerprint=receipt)
        assert board.record_tool_result("c1", ok=True, evidence_refs=[good_file], workspace=tmp_path)
        assert board.record_check("c2", passed=True, check_id="pytest", evidence_refs=[good_check], check_receipts={"pytest": receipt})
        assert board.finish_gate(workspace=tmp_path, check_receipts={"pytest": receipt}).allowed

        # Round-trip serialization preserves evidenceRefs
        restored = AcceptanceBoard.from_dict(board.to_dict())
        assert len(restored.get("c1").evidence_refs) == 1
        assert restored.get("c1").evidence_refs[0].fingerprint == file_digest

        # Mutate workspace file after closing -> finish_gate fails closed and reopens c1
        (tmp_path / "app.py").write_text("mutated!\n", encoding="utf-8")
        gate = restored.finish_gate(workspace=tmp_path, check_receipts={"pytest": receipt})
        assert not gate.allowed
        assert gate.blocker_ids == ("c1",)

        # attach_evidence_refs strict mode raises AcceptanceError
        with pytest.raises(AcceptanceError) as exc_info:
            restored.attach_evidence_refs("c1", [good_file], workspace=tmp_path, strict=True)
        assert exc_info.value.code == "evidence_ref_invalid"


# =============================================================================
# 2. H08-S07-08: Stagnation by defect SHA-256 + Ed25519 signature + CapabilityCeiling
# =============================================================================


class TestStagnationAndPlugins:
    def test_acceptance_board_defect_fingerprint_stagnation(self) -> None:
        events: list[tuple[str, dict]] = []
        board = AcceptanceBoard(
            [Criterion("c1", "check:unit", kind="check")],
            emit=lambda name, payload: events.append((name, dict(payload))),
            max_stagnant_cycles=2,
        )
        fp1 = board.review_fingerprint()
        assert len(fp1) == 64
        assert board.reviewFingerprint == fp1

        # Repeated identical reviewer rejections increment stagnant_cycles
        report = {"role": "reviewer", "verdict": "fail", "findings": ["missing edge case"]}
        board.apply_reviewer(report)
        assert board.stagnant_cycles == 0
        assert board.stagnantCycles == 0
        board.apply_reviewer(report)
        assert board.stagnant_cycles == 1
        board.apply_reviewer(report)
        assert board.stagnant_cycles == 2
        assert board.is_stagnant
        assert any(name == "acceptance.stagnant" for name, _ in events)

        # Checkpoint preserves stagnation counters
        restored = AcceptanceBoard.from_dict(board.to_dict())
        assert restored.stagnant_cycles == 2
        assert restored.last_review_fingerprint == board.last_review_fingerprint

        # Different findings reset stagnation streak
        board.apply_reviewer({"role": "reviewer", "verdict": "fail", "findings": ["new defect"]})
        assert board.stagnant_cycles == 0

    def test_zone_run_stagnation_tracking(self, tmp_path: Path) -> None:
        fp_a = compute_zone_defect_fingerprint(["S1/1"], ["b1"])
        fp_b = compute_zone_defect_fingerprint(["S1/1"], ["b1"])
        fp_c = compute_zone_defect_fingerprint(["S1/2"], ["b1"])
        assert fp_a == fp_b and len(fp_a) == 64
        assert fp_a != fp_c
        assert compute_zone_defect_fingerprint([], []) == ""

        events: list[tuple[str, dict]] = []
        zone = Zone(
            id="z1",
            title="Z1",
            wave=0,
            items=("I1",),
            files=("a.py",),
            role="coder",
            depends=(),
            checks=(),
            acceptance=(),
        )
        plan = ZonePlan(
            plan_sha256="a" * 64,
            parallel=2,
            zones=(zone,),
            waves=(Wave(index=0, batches=(("z1",),)),),
            items=(),
            ownership={"a.py": "z1"},
        )
        runner = ZoneRunner(
            manager=object(),  # type: ignore[arg-type]
            repo=tmp_path,
            plan=plan,
            zones_dir=tmp_path / "zones",
            observer=lambda name, payload: events.append((name, payload)),
            max_stagnant_cycles=2,
        )
        state = ZoneState(zone=zone)
        r1 = runner.record_zone_review_cycle(state, ["S1/1"], ["b1"])
        assert r1["stagnant_cycles"] == 0 and not r1["stagnated"]
        r2 = runner.record_zone_review_cycle(state, ["S1/1"], ["b1"])
        assert r2["stagnant_cycles"] == 1 and not r2["stagnated"]
        r3 = runner.record_zone_review_cycle(state, ["S1/1"], ["b1"])
        assert r3["stagnantCycles"] == 2 and r3["stagnated"]
        assert state.reviewFingerprint == fp_a
        assert state.to_dict()["stagnantCycles"] == 2
        assert any(name == "plan.zone.stagnant" for name, _ in events)

    def test_capability_ceiling_immutable_and_enforced(self, tmp_path: Path) -> None:
        ceiling = CapabilityCeiling(allowed=("fs.write",), plugin_id="z2.signed")
        assert ceiling.check(["fs.write"]) == ("fs.write",)
        assert ceiling.exceeded(["fs.write", "network.egress"]) == ("network.egress",)

        with pytest.raises(CapabilityError) as exc_info:
            ceiling.check(["fs.write", "network.egress"])
        assert exc_info.value.code == "capability_ceiling_exceeded"

        # Narrowing works; widening fails closed
        narrowed = ceiling.narrow(())
        assert narrowed.allowed == ()
        with pytest.raises(CapabilityError):
            narrowed.narrow(("fs.write",))

        # Round-trip
        assert CapabilityCeiling.from_dict(ceiling.to_dict()) == ceiling

        # Package install / update enforces ceiling
        v1_tar = _make_plugin_tar(_manifest(version="1.0.0", capabilities=["fs.write"]), {"skills/demo/SKILL.md": b"# v1\n"})
        install_plugin_package(
            v1_tar,
            expected_sha256=_sha256(v1_tar),
            workspace=tmp_path,
            consent=["fs.write"],
            capability_ceiling=ceiling,
        )
        v2_tar = _make_plugin_tar(
            _manifest(version="1.1.0", capabilities=["fs.write", "network.egress"]),
            {"skills/demo/SKILL.md": b"# v2\n"},
        )
        with pytest.raises(CapabilityError) as upd_exc:
            update_plugin_package(
                v2_tar,
                expected_sha256=_sha256(v2_tar),
                workspace=tmp_path,
                consent=["fs.write", "network.egress"],
                capability_ceiling=ceiling,
            )
        assert upd_exc.value.code == "capability_ceiling_exceeded"

    def test_ed25519_signature_hook_and_fail_closed(self, tmp_path: Path) -> None:
        archive = _make_plugin_tar(_manifest(), {"skills/demo/SKILL.md": b"# demo\n"})
        digest = _sha256(archive)

        # require_signature=True without signature fails closed
        with pytest.raises(PluginPackageError) as exc_req:
            parse_plugin_package(archive, expected_sha256=digest, require_signature=True)
        assert exc_req.value.code == "plugin_signature_required"

        # Custom pure-stdlib verifier: valid & invalid & raising
        good_sig = hashlib.sha256(b"pub:" + archive).digest()

        def verifier(payload: bytes, sig: bytes, pk: bytes) -> bool:
            return sig == hashlib.sha256(pk + b":" + payload).digest()

        pkg = parse_plugin_package(
            archive,
            expected_sha256=digest,
            signature=good_sig,
            public_key=b"pub",
            require_signature=True,
            signature_verifier=verifier,
        )
        assert pkg.id == "z2.signed"

        with pytest.raises(PluginPackageError) as exc_bad:
            parse_plugin_package(
                archive,
                expected_sha256=digest,
                signature=b"wrong-sig",
                public_key=b"pub",
                require_signature=True,
                signature_verifier=verifier,
            )
        assert exc_bad.value.code == "plugin_signature_invalid"

        # Verifier raising exception fails closed
        res_err = verify_ed25519_signature(
            archive,
            b"sig",
            b"pk",
            verifier=lambda *_: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert not res_err.ok
        assert "verifier_error" in res_err.reason

        # Real openssl Ed25519 round-trip if openssl is available on host
        if shutil.which("openssl"):
            priv = tmp_path / "ed25519.key"
            pub = tmp_path / "ed25519.pub"
            msg = tmp_path / "pkg.tar.gz"
            sig = tmp_path / "pkg.sig"
            msg.write_bytes(archive)
            gen = subprocess.run(
                ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(priv)],
                capture_output=True,
                check=False,
            )
            if gen.returncode == 0:
                subprocess.run(["openssl", "pkey", "-in", str(priv), "-pubout", "-out", str(pub)], check=True)
                subprocess.run(
                    ["openssl", "pkeyutl", "-sign", "-inkey", str(priv), "-rawin", "-in", str(msg), "-out", str(sig)],
                    check=True,
                )
                ok_res = verify_ed25519_signature(archive, sig.read_bytes(), pub.read_bytes())
                assert ok_res.ok and ok_res.backend == "openssl"
                bad_res = verify_ed25519_signature(archive + b"x", sig.read_bytes(), pub.read_bytes())
                assert not bad_res.ok


# =============================================================================
# 3. H08-S08-03: Post-review diff relevance check
# =============================================================================


class TestPostReviewDiffImpact:
    def test_preserves_approval_for_unrelated_and_reopens_for_task_or_test(self) -> None:
        board = AcceptanceBoard([
            Criterion("c_code", "tool:edit", kind="tool_result"),
            Criterion("c_test", "check:pytest", kind="check"),
            Criterion("c_manual", "manual:owner", kind="manual"),
        ])
        board.record_tool_result("c_code", ok=True)
        board.record_check("c_test", passed=True, check_id="pytest")
        board.confirm_manual("c_manual", evidence="approved")
        assert board.can_finish

        # Clearly unrelated edits (docs / outside task & test files) preserve approval
        impact_docs = board.apply_post_review_diff(
            ["docs/guide.md", "README.md", "other/unrelated.py"],
            task_files=["src/app.py"],
            test_files=["tests/test_app.py"],
        )
        assert not impact_docs.reopen_required
        assert impact_docs.affected_files == ()
        assert len(impact_docs.unrelated_files) == 3
        assert board.revision == 0
        assert board.can_finish

        # Task file edit reopens affected non-manual criteria and bumps revision
        impact_code = review_impact(
            ["src/app.py", "docs/notes.md"],
            task_files=["src/app.py"],
            test_files=["tests/test_app.py"],
            board=board,
            criterion_files={"c_code": ["src/app.py"], "c_test": ["tests/test_app.py"]},
        )
        assert impact_code.reopen_required
        assert impact_code.affected_files == ("src/app.py",)
        assert impact_code.unrelated_files == ("docs/notes.md",)
        assert impact_code.reopened_criteria == ("c_code",)
        assert board.revision == 1
        assert board.get("c_code").status == "open"
        assert board.get("c_test").status == "met"
        assert board.get("c_manual").status == "met"

        # Empty scope fail-closed: code change reopens, pure doc change does not
        assert not evaluate_review_impact(["docs/changelog.md"]).reopen_required
        assert evaluate_review_impact(["src/new_module.py"]).reopen_required


# =============================================================================
# 4. H08-S10-14: EvidenceSpan, StagnationDetector4, Watchdog, IdempotentRetryOnce
# =============================================================================


class TestH08S1014Helpers:
    def test_evidence_span_tolerance_window_and_fail_closed(self, tmp_path: Path) -> None:
        sample = "\n".join(f"line {i}: value_{i}" for i in range(1, 21)) + "\n"
        (tmp_path / "mod.py").write_text(sample, encoding="utf-8")

        # Exact match
        span_exact = EvidenceSpan.parse("mod.py:10-10", "line 10: value_10")
        res_exact = span_exact.verify(tmp_path)
        assert res_exact.ok and res_exact.matched_start == 10

        # Shifted by +3 lines (within ±3 tolerance)
        span_shifted = EvidenceSpan.parse("mod.py:7-7", "line 10: value_10")
        res_shifted = span_shifted.verify(tmp_path)
        assert res_shifted.ok and res_shifted.matched_start == 10

        # Shifted by +4 lines (outside ±3 tolerance) -> fails closed
        span_too_far = EvidenceSpan.parse("mod.py:6-6", "line 10: value_10")
        assert not span_too_far.verify(tmp_path).ok

        # Multi-line quote within tolerance
        multi = EvidenceSpan.parse("mod.py:11-12", "line 12: value_12\nline 13: value_13")
        res_multi = multi.verify(tmp_path)
        assert res_multi.ok and res_multi.matched_start == 12 and res_multi.matched_end == 13

        # Empty quote & missing file fail closed
        assert not EvidenceSpan("mod.py", 1, 2, "   ").verify(tmp_path).ok
        assert not EvidenceSpan("missing.py", 1, 2, "line 1").verify(tmp_path).ok

    def test_stagnation_detector_4_patterns(self) -> None:
        # 1. Identical defect fingerprint
        d1 = StagnationDetector4(fingerprint_threshold=2)
        assert not d1.record_cycle(defect_fingerprint="fp1", open_count=1, met_count=0).stagnated
        rep1 = d1.record_cycle(defect_fingerprint="fp1", open_count=1, met_count=0)
        assert rep1.stagnated and "identical_defect_fingerprint" in rep1.patterns

        # 2. Oscillating reopen/close
        d2 = StagnationDetector4(fingerprint_threshold=5, zero_progress_threshold=10)
        d2.record_cycle(defect_fingerprint="a", open_count=1, met_count=0, criterion_statuses={"c1": "open"})
        d2.record_cycle(defect_fingerprint="b", open_count=0, met_count=1, criterion_statuses={"c1": "met"})
        d2.record_cycle(defect_fingerprint="a", open_count=1, met_count=0, criterion_statuses={"c1": "open"})
        rep2 = d2.record_cycle(defect_fingerprint="b", open_count=0, met_count=1, criterion_statuses={"c1": "met"})
        assert rep2.stagnated and "oscillating_reopen_close" in rep2.patterns

        # 3. Zero-progress cycles
        d3 = StagnationDetector4(fingerprint_threshold=10, zero_progress_threshold=3)
        d3.record_cycle(defect_fingerprint="f1", open_count=2, met_count=1)
        d3.record_cycle(defect_fingerprint="f2", open_count=2, met_count=1)
        d3.record_cycle(defect_fingerprint="f3", open_count=2, met_count=1)
        rep3 = d3.record_cycle(defect_fingerprint="f4", open_count=2, met_count=1)
        assert rep3.stagnated and "zero_progress_cycles" in rep3.patterns

        # 4. Repeated identical check failure
        d4 = StagnationDetector4(fingerprint_threshold=10, zero_progress_threshold=10, check_failure_threshold=2)
        assert not d4.record_cycle(failed_checks={"pytest": "err_hash_1"}).stagnated
        rep4 = d4.record_cycle(failed_checks={"pytest": "err_hash_1"})
        assert rep4.stagnated and "repeated_identical_check_failure" in rep4.patterns

    def test_watchdog_anchored_to_created_at_never_resets_on_pause_resume(self) -> None:
        now = [1000.0]
        wd = Watchdog(60.0, clock=lambda: now[0])
        assert wd.created_at == 1000.0
        assert not wd.expired

        now[0] = 1020.0
        wd.pause()
        assert wd.paused and wd.pause_count == 1
        now[0] = 1055.0
        wd.resume()
        assert not wd.paused
        # Anchor did NOT reset on pause/resume
        assert wd.created_at == 1000.0
        assert wd.elapsed_seconds() == pytest.approx(55.0)
        assert wd.remaining_seconds() == pytest.approx(5.0)

        # Serialization/restore preserves original created_at
        restored = Watchdog.from_dict(wd.to_dict(), clock=lambda: now[0])
        assert restored.created_at == 1000.0
        now[0] = 1061.0
        assert restored.expired
        with pytest.raises(AcceptanceError) as exc_info:
            restored.check()
        assert exc_info.value.code == "watchdog_expired"

    def test_idempotent_retry_once_b30(self) -> None:
        helper = IdempotentRetryOnce()

        # Non-retryable outcome refused immediately
        d0 = helper.request_retry("k1", "validation_error")
        assert not d0.allowed and d0.reason == "outcome_not_retryable"

        # Exactly 1 retry allowed for unknown_timeout; 2nd retry refused (B30)
        d1 = helper.request_retry("k1", "unknown_timeout")
        assert d1.allowed and d1.attempt == 1
        d2 = helper.request_retry("k1", "unknown_timeout")
        assert not d2.allowed and d2.reason == "retry_limit_exceeded"

        # unknown_no_handle also gets exactly 1 retry on its own key
        d3 = helper.request_retry("k2", "unknown_no_handle")
        assert d3.allowed and d3.attempt == 1
        assert not helper.request_retry("k2", "unknown_no_handle").allowed

        # execute() retries once and succeeds
        attempts = [0]

        def flaky() -> str:
            attempts[0] += 1
            if attempts[0] == 1:
                raise AcceptanceError("unknown_timeout", "timed out")
            return "recovered"

        assert helper.execute("k3", flaky) == "recovered"
        assert attempts[0] == 2

        # execute() refuses 2nd retry when both attempts fail
        def always_timeout() -> str:
            raise AcceptanceError("unknown_no_handle", "no handle")

        with pytest.raises(AcceptanceError) as exc_info:
            helper.execute("k4", always_timeout)
        assert exc_info.value.code == "unknown_no_handle"
        assert helper.retries_used("k4") == 1

        # Round-trip preserves used retry keys
        restored = IdempotentRetryOnce.from_dict(helper.to_dict())
        assert not restored.request_retry("k4", "unknown_no_handle").allowed
