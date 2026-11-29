"""Infrastructure outcomes must never trigger a generic builder retry."""
import copy
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('gate_failure', ROOT / 'deploy/dev-swarm/gate_failure.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def ui(rc=2, step='typecheck'):
    return dict(schema_version=1, mode='panel', success=False, returncode=1,
                error='command failed; see command record', junit=None,
                commands=[dict(returncode=0, gate_step='install'),
                          dict(returncode=rc, gate_step=step)])


@pytest.mark.parametrize('rc', [-31, -9, 159, 137, 139, 124, 125, 126, 127, 3, 255])
def test_signal_timeout_launcher_crashes_are_infrastructure(rc):
    assert m.classify(ui(rc), 'panel')[0] == 'infrastructure'


@pytest.mark.parametrize('rc', [1, 2])
def test_strict_typecheck_rejection(rc):
    assert m.classify(ui(rc), 'panel')[0] == 'implementation'


@pytest.mark.parametrize('step', ['test', 'build'])
def test_ui_step_nonzero(step):
    assert m.classify(ui(1, step), 'panel')[0] == 'implementation'
    assert m.classify(ui(2, step), 'panel')[0] == 'infrastructure'


@pytest.mark.parametrize('step', ['install', None, 'anything'])
def test_unknown_step_not_product_failure(step):
    assert m.classify(ui(1, step), 'panel')[0] == 'infrastructure'


def test_stdout_and_embedded_signal_strings_not_authority():
    d = ui(159)
    d.update(stdout='all passed', classification='implementation', junit={'tests': 4, 'failures': 1})
    assert m.classify(d, 'panel') == ('infrastructure', 'command signal exit 159')


@pytest.mark.parametrize('key,value', [('returncode', True), ('success', True), ('mode', 'desktop'),
                                      ('schema_version', 2), ('blocked', True), ('error', 'arbitrary')])
def test_invalid_envelope(key, value):
    d = ui()
    d[key] = value
    assert m.classify(d, 'panel')[0] == 'infrastructure'


def test_nonterminal_and_ambiguous_failures():
    d = ui()
    d['commands'].append(dict(returncode=0, gate_step='test'))
    assert m.classify(d, 'panel')[0] == 'infrastructure'
    d = ui()
    d['commands'][0]['returncode'] = 1
    assert m.classify(d, 'panel')[0] == 'infrastructure'


def test_pytest_assertion_requires_counts_and_pg_identity():
    d = dict(schema_version=1, mode='pg', success=False, returncode=1,
             commands=[dict(returncode=1), dict(returncode=0)],
             error='pytest failed, empty, or unexpected skipped tests',
             junit=dict(tests=2, failures=1, errors=0, skipped=0),
             pg=dict(verified=True, stopped=True))
    assert m.classify(d, 'pg')[0] == 'implementation'
    for key in ('errors', 'skipped'):
        bad = copy.deepcopy(d)
        bad['junit'][key] = 1
        assert m.classify(bad, 'pg')[0] == 'infrastructure'
    bad = copy.deepcopy(d)
    bad['pg']['stopped'] = False
    assert m.classify(bad, 'pg')[0] == 'infrastructure'
