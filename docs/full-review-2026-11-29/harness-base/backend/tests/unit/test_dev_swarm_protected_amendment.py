"""A partial protected-control rollout must restore its exact blocked baseline."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('protected_amendment', ROOT / 'deploy/dev-swarm/protected_amendment.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


@pytest.mark.parametrize('fail_at', [1, 2, 3, 4])
def test_partial_write_failure_restores_exact_bytes_and_modes(tmp_path, fail_at):
    paths = [tmp_path / n for n in ('control.py', 'config.json', 'new-helper.py', 'state.json')]
    for p in (paths[0], paths[1], paths[3]):
        p.write_bytes(b'blocked-baseline')
        p.chmod(0o640)
    updates = {p: (b'reviewed-new', 0o600) for p in paths}
    calls = []

    def guard():
        calls.append('guard')

    def writer(path, raw, mode):
        m.atomic_bytes(path, raw, mode)
        if len([x for x in paths if x.exists() and x.read_bytes() == b'reviewed-new']) == fail_at:
            raise OSError('injected write failure')

    with pytest.raises(OSError, match='injected'):
        m.apply_bundle(updates, guard=guard, writer=writer)
    for p in (paths[0], paths[1], paths[3]):
        assert p.read_bytes() == b'blocked-baseline'
        assert p.stat().st_mode & 0o777 == 0o640
    assert not paths[2].exists()
    assert calls == ['guard', 'guard']


def test_guard_refuses_mutation_before_writes(tmp_path):
    p = tmp_path / 'state.json'
    p.write_bytes(b'progressed')

    def guard():
        raise RuntimeError('controller no longer quiescent')

    with pytest.raises(RuntimeError, match='quiescent'):
        m.apply_bundle({p: (b'old', 0o600)}, guard=guard)
    assert p.read_bytes() == b'progressed'
