"""Vitest diagnostics cannot read arbitrary model-controlled artifact paths."""
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('gate_diagnostics', ROOT / 'deploy/dev-swarm/gate_diagnostics.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def fixture(tmp_path):
    p = tmp_path / '.gate-output/desktop-abc/unit-report.json'
    p.parent.mkdir(parents=True)
    report = dict(success=False, numFailedTests=1, testResults=[dict(assertionResults=[dict(
        status='failed', fullName='the tree shows both children',
        failureMessages=['Error: task-tree missing\nlong DOM dump'])])])
    p.write_text(json.dumps(report))
    result = dict(mode='desktop', success=False, commands=[dict(
        gate_step='test', returncode=1, log='/workspace/.gate-output/desktop-abc/02.log')])
    return p, result


def test_fixed_sibling_extracts_assertion_not_dom(tmp_path):
    p, result = fixture(tmp_path)
    assert m.read_vitest_failure(tmp_path, result) == ['the tree shows both children: Error: task-tree missing']


@pytest.mark.parametrize('path', ['/etc/passwd', '/workspace/.gate-output/../secret/02.log',
                                  '/workspace/.gate-output/panel-abc/02.log', '/output/unit-report.json'])
def test_arbitrary_log_path_not_followed(tmp_path, path):
    _, result = fixture(tmp_path)
    result['commands'][-1]['log'] = path
    assert m.read_vitest_failure(tmp_path, result) == []


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'oversize', 'directory'])
def test_unsafe_report_rejected(tmp_path, kind):
    p, result = fixture(tmp_path)
    if kind == 'symlink':
        target = tmp_path / 'other'
        p.rename(target)
        p.symlink_to(target)
        with pytest.raises(OSError):
            m.read_vitest_failure(tmp_path, result)
        return
    if kind == 'hardlink':
        os.link(p, tmp_path / 'other')
    elif kind == 'oversize':
        p.write_bytes(b'x' * (2 * 1024**2 + 1))
    else:
        p.unlink()
        p.mkdir()
    assert m.read_vitest_failure(tmp_path, result) == []


def test_deeply_nested_report_is_optional_not_controller_failure(tmp_path):
    p, result = fixture(tmp_path)
    p.write_text('[' * 5000 + '0' + ']' * 5000)
    assert m.read_vitest_failure(tmp_path, result) == []


def test_details_bound_and_nonfailure_ignored():
    report = dict(success=False, numFailedTests=100, testResults=[dict(assertionResults=[dict(
        status='failed', fullName='N' * 1000, failureMessages=['M' * 1000 + '\nignore']) for _ in range(100)])])
    details = m.vitest_failure_details(report)
    assert len(details) == 8 and all(len(d) <= 1402 for d in details)
    report['success'] = True
    assert m.vitest_failure_details(report) == []
