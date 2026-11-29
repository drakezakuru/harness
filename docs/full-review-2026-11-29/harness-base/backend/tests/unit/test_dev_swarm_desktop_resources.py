"""Trusted desktop limits and exhausted-resource failures never spend a builder."""
import ast
import copy
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
# Operator controller artifacts live outside the checkout, so the default is the per-user state directory of the
# machine that staged them; another machine simply has no such directory and the checks below skip.
DEFAULT_STAGE = Path.home() / '.local/state/swarmdeck/harness-desktop-resources-20261024/staged'
STAGE = Path(os.environ.get('SWARM_DESKTOP_REPAIR_STAGE') or DEFAULT_STAGE)


def staged_source(name):
    if not STAGE.is_dir():
        pytest.skip('operator controller artifact checks require SWARM_DESKTOP_REPAIR_STAGE')
    return (STAGE / name).read_text()


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'deploy/dev-swarm' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


m = load('desktop_resources')
failure = load('gate_failure')


def clean():
    return dict(verified=True, final=True, pids_events={'max': 0},
                memory_events={'max': 0, 'oom': 0, 'oom_kill': 0})


def gui():
    return dict(schema_version=1, mode='desktop', success=False, returncode=1,
                error='command failed; see command record',
                commands=[dict(returncode=0, gate_step='build'), dict(returncode=1, gate_step='gui')],
                gui_failure=dict(verified=True, tests=4, passed=3, failures=1,
                                 errors=0, skipped=0, flaky=0))


def test_exact_user_x2_only_trusted_desktop():
    assert m.profile(agent=False, mode='desktop') == [
        'MemoryMax=3200M', 'MemorySwapMax=0', 'CPUQuota=150%', 'TasksMax=256',
        'ExecStopPost=/usr/bin/sleep 3']
    for mode in ('panel', 'pg', 'harness', None):
        assert m.profile(agent=False, mode=mode) == [
            'MemoryMax=1600M', 'MemorySwapMax=0', 'CPUQuota=75%', 'TasksMax=128']
    assert m.profile(agent=True, mode='desktop') == m.profile(agent=True, mode=None)


def test_admission_needs_cap_and_host_reserve():
    assert not m.admitted(3712 * m.MIB - 1)
    assert m.admitted(3712 * m.MIB)
    assert not m.admitted(True)


@pytest.mark.parametrize('field,key', [('pids_events', 'max'), ('memory_events', 'max'),
                                     ('memory_events', 'oom'), ('memory_events', 'oom_kill')])
def test_resources_preempt_verified_gui_assertion(field, key):
    evidence = clean()
    evidence[field][key] = 1
    assert m.decision(evidence)
    assert failure.classify(gui(), 'desktop', resource_evidence=evidence)[0] == 'infrastructure'


def test_real_gui_assertions_still_implementation():
    assert m.decision(clean()) is None
    assert failure.classify(gui(), 'desktop', resource_evidence=clean())[0] == 'implementation'


@pytest.mark.parametrize('evidence', [None, {}, dict(verified=True), dict(clean(), final=False)])
def test_missing_identity_or_final_counter_never_product_retry(evidence):
    assert failure.classify(gui(), 'desktop', resource_evidence=evidence)[0] == 'infrastructure'


@pytest.mark.parametrize('key,value', [('tests', 0), ('skipped', 1), ('flaky', 1),
                                      ('errors', 1), ('failures', 0), ('verified', False)])
def test_gui_empty_skipped_unverified_never_product_retry(key, value):
    d = gui()
    d['gui_failure'][key] = value
    assert failure.classify(d, 'desktop', resource_evidence=clean())[0] == 'infrastructure'


def views():
    a = dict(unit='harness-ap-abc.service', token='harness-ap-abc', invocation='123')
    v = dict(Id=a['unit'], Description=a['token'], InvocationID='123', User='nobody',
             ControlGroup='/system.slice/' + a['unit'], MainPID='100', SubState='running',
             ExecMainExitTimestampMonotonic='0')
    return a, v


def counters(tmp_path):
    a, v = views()
    d = tmp_path / v['ControlGroup'].lstrip('/')
    d.mkdir(parents=True)
    for n, raw in {'pids.max': '256', 'pids.current': '1', 'pids.peak': '140', 'pids.events': 'max 0\n',
                   'memory.max': str(m.DESKTOP_MEMORY), 'memory.peak': '1000000000',
                   'memory.events': 'max 0\noom 0\noom_kill 0\n'}.items():
        (d / n).write_text(raw)
    return a, v, d


def test_only_stop_post_after_main_exit_is_final(tmp_path):
    a, v, _ = counters(tmp_path)
    assert not m.observe(a, v, root=tmp_path)['final']
    v.update(MainPID='0')
    assert not m.observe(a, v, root=tmp_path)['final']
    v.update(SubState='stop-post', ControlPID='200', ExecMainExitTimestampMonotonic='10')
    result = m.observe(a, v, root=tmp_path)
    assert result['final'] and result['verified']
    v.update(ControlGroup='')
    assert m.observe(a, v, result, root=tmp_path) == result


@pytest.mark.parametrize('change', [{'InvocationID': 'replaced'}, {'User': 'root'},
                                   {'ControlGroup': '/system.slice/another.service'}])
def test_identity_change_not_healthy(tmp_path, change):
    a, v, _ = counters(tmp_path)
    v.update(change)
    assert m.observe(a, v, root=tmp_path)['verified'] is False


def test_exhaustion_retained_if_cgroup_disappears_or_counters_regress(tmp_path):
    a, v, d = counters(tmp_path)
    (d / 'pids.events').write_text('max 2\n')
    prior = m.observe(a, v, root=tmp_path)
    (d / 'pids.events').write_text('max 0\n')
    assert m.observe(a, v, prior, root=tmp_path) == prior
    v.update(ControlGroup='')
    assert m.observe(a, v, prior, root=tmp_path) == prior


def test_proven_final_sample_retained_but_later_exhaustion_blocks(tmp_path):
    a, v, directory = counters(tmp_path)
    v.update(SubState='stop-post', MainPID='0', ControlPID='200',
             ExecMainExitTimestampMonotonic='10')
    proven = m.observe(a, v, root=tmp_path)
    assert proven['final']
    v.update(SubState='failed', ControlPID='0')
    (directory / 'pids.current').write_text('0')
    later = m.observe(a, v, proven, root=tmp_path)
    assert later['final'] and m.decision(later) is None
    (directory / 'pids.events').write_text('max 1\n')
    exhausted = m.observe(a, v, later, root=tmp_path)
    assert exhausted['final'] and m.decision(exhausted).startswith('pids resource event')
    v.update(InvocationID='replacement')
    assert not m.observe(a, v, exhausted, root=tmp_path)['verified']


def extracted(name, file, namespace):
    tree = ast.parse(staged_source(file))
    node = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), file, 'exec'), namespace)
    return namespace[name]


def test_stoppost_mainpid_zero_is_nonterminal_not_false_block():
    terminal = extracted('terminal', 'supervisor.py', {'Blocked': RuntimeError})
    a, v = views()
    v.update(LoadState='loaded', ActiveState='deactivating', SubState='stop-post', MainPID='0')
    assert terminal(a, v) is None
    v.update(InvocationID='different')
    with pytest.raises(RuntimeError, match='invocation changed'):
        terminal(a, v)


def test_resource_check_precedes_builder_rejection_and_replan():
    source = staged_source('supervisor.py')
    execute = source[source.index('    def execute('):source.index('    def finish_operation(')]
    assert execute.index('desktop_resources.decision(') < execute.index('gate_failure.classify(')
    assert 'raise Blocked("test infrastructure failure:' in execute
    assert execute.index('desktop_resources.decision(') < execute.index('raise Rejected(')
    assert 'resource_evidence=active.get("resource_evidence")' in staged_source('auto_replan.py')


def test_gui_phase_explicit_and_existing_strict_pass_checks_preserved():
    source = staged_source('test_gate.py')
    assert "self.gate_step = 'gui'\n            self.run" in source
    assert "self.result['gui'] = gui_report(gui, declared)" in source
    assert "self.result['unit'] = unit_report" in source


def test_real_gui_failure_report_strict_counts():
    def require(ok, message):
        if not ok:
            raise ValueError(message)
    check = extracted('gui_failure_report', 'test_gate.py', dict(Path=Path, require=require))
    case = dict(expectedStatus='passed', status='unexpected',
                results=[dict(status='failed', retry=0,
                              error=dict(message='Error: expect(locator).toBeVisible() failed', location={'line': 5}))])
    report = dict(stats=dict(expected=0, unexpected=1, skipped=0, flaky=0), errors=[],
                  config=dict(rootDir='/workspace/harness-app'),
                  suites=[dict(specs=[dict(file='tests/parity.spec.ts', tests=[case])], suites=[])])
    assert check(report, {'/workspace/harness-app/tests/parity.spec.ts'})['failures'] == 1
    for key in ('skipped', 'flaky'):
        bad = copy.deepcopy(report)
        bad['stats'][key] = 1
        with pytest.raises(ValueError):
            check(bad, {'/workspace/harness-app/tests/parity.spec.ts'})
    bad = copy.deepcopy(report)
    bad['suites'][0]['specs'][0]['tests'][0]['results'][0]['status'] = 'timedOut'
    with pytest.raises(ValueError):
        check(bad, {'/workspace/harness-app/tests/parity.spec.ts'})
