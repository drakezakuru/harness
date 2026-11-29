"""The coordinator, not a sandboxed agent, produces candidate-bound browser measurements."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[3] / 'deploy/dev-swarm/auto_browser_proof.py'
spec = importlib.util.spec_from_file_location('auto_browser_proof_tests', MODULE)
proof = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proof)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def argv():
    return proof.sandbox_command('u', ':301', '/c/cand', '/c/closure', '/w/out', '/w/log')


def test_sandbox_is_agent_equivalent_and_never_gains_privilege():
    text = '\n'.join(argv())
    for required in ('User=nobody', 'PrivateNetwork=yes', 'NoNewPrivileges=yes', 'CapabilityBoundingSet=',
                     'SystemCallFilter=~@mount @reboot @swap @raw-io @privileged', 'MemorySwapMax=0',
                     'TemporaryFileSystem=/srv:ro /opt:ro', 'ProtectSystem=strict', 'RestrictAddressFamilies=AF_UNIX AF_INET'):
        assert required in text
    assert 'PrivateNetwork=no' not in text and 'User=root' not in text
    writable = [part for part in argv() if part.startswith('--property=BindPaths=')]
    assert writable == ['--property=BindPaths=/tmp/.X11-unix', '--property=BindPaths=/w/out']
    assert '--output=/w/out/proof' in argv() and '--candidate=/c/cand' in argv()


def make_output(root, identity, **override):
    out = root / 'proof'
    out.mkdir(parents=True)
    shot = b'\x89PNG\r\n\x1a\n' + b'x' * 20
    (out / 'dark-autopilot-1280.png').write_bytes(shot)
    result = {'scope': 'integrated-actual-App-stage07', 'candidateManifestSha256': identity,
              'candidateAfterManifestSha256': identity, 'automated_checks_verified': True, 'failures': [],
              'errors': [], 'visual_verified': False, 'technical_final_gate_replaced': False,
              'screenshotHashes': {'dark-autopilot-1280.png': sha(shot)}}
    result.update(override)
    (out / 'result.json').write_text(json.dumps(result))
    return result


def test_collect_publishes_only_validated_artifacts(tmp_path):
    make_output(tmp_path / 'w', 'a' * 64)
    result, artifacts, clean = proof.collect(tmp_path / 'w', tmp_path / 'dest', 'a' * 64, sha)
    assert clean is True
    assert set(artifacts) == {'dark-autopilot-1280.png', 'result.json'}
    assert (tmp_path / 'dest/result.json').exists() and result['visual_verified'] is False


@pytest.mark.parametrize('override', [{'errors': ['boom']},
                                       {'candidateManifestSha256': 'b' * 64}, {'visual_verified': True},
                                       {'technical_final_gate_replaced': True}, {'screenshotHashes': {'../evil.png': 'a'}},
                                       {'screenshotHashes': {'dark-x-1.png': '0' * 64}}])
def test_collect_rejects_unusable_foreign_or_forged_runs(tmp_path, override):
    make_output(tmp_path / 'w', 'a' * 64, **override)
    with pytest.raises((ValueError, FileNotFoundError, OSError)):
        proof.collect(tmp_path / 'w', tmp_path / 'dest', 'a' * 64, sha)


def test_produce_failure_is_soft_and_leaves_no_authority(tmp_path, monkeypatch):
    events = []
    obj = SimpleNamespace(root=tmp_path, c={'closure': '/missing'}, fingerprint='f', save=lambda: None,
                          event=lambda *a, **k: events.append((a, k)))
    trusted = SimpleNamespace(safe_abs=lambda p, trusted=False: Path(p), digest=sha)
    monkeypatch.setattr(proof, 'XVFB', str(tmp_path / 'absent'))
    assert proof.produce(obj, {'id': 's', 'task_file': '/x'}, '/cand', 'a' * 64, trusted=trusted, base=tmp_path) is False
    assert events[-1][0][0] == 'browser_auto_proof_failed'


def test_measured_failures_are_published_as_failed_evidence_with_findings(tmp_path):
    make_output(tmp_path / 'w', 'a' * 64, failures=[{'requirement': 'contrast', 'detail': {'ratio': 2.4}}],
                automated_checks_verified=False)
    result, artifacts, clean = proof.collect(tmp_path / 'w', tmp_path / 'dest', 'a' * 64, sha)
    assert clean is False
    rows = proof.findings(result)
    assert rows[0]['requirement'] == 'contrast' and '2.4' in rows[0]['detail'] and len(artifacts) == 2
