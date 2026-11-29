"""Debt policy, durable recovery and real controller hook boundary regression tests."""
import copy
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[3] / 'deploy/dev-swarm/autopilot_debt.py'
spec = importlib.util.spec_from_file_location('tested_autopilot_debt', MODULE)
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


def real_runtime():
    runtime_path = MODULE.with_name('execution_runtime.py')
    if not runtime_path.exists():
        # Prepared private-controller integration test, before serialized promotion. The staged copy lives outside
        # the checkout under the operator's state directory; another machine overrides the location by env.
        staged = Path(os.environ.get('SWARM_AUTOPILOT_RUNTIME_STAGE')
                      or Path.home() / '.local/state/swarmdeck/autopilot-runtime-policy-20261025/staged')
        runtime_path = staged / 'execution_runtime.py'
    policy_path = runtime_path.with_name('autopilot_execution_policy.py')
    if not policy_path.exists():
        policy_path = MODULE.parents[2] / 'backend/swarmdeck/services/autopilot_execution_policy.py'
    policy_spec = importlib.util.spec_from_file_location('autopilot_execution_policy', policy_path)
    policy = importlib.util.module_from_spec(policy_spec)
    policy_spec.loader.exec_module(policy)
    sys.modules['autopilot_execution_policy'] = policy
    runtime_spec = importlib.util.spec_from_file_location('debt_real_execution_runtime', runtime_path)
    runtime = importlib.util.module_from_spec(runtime_spec)
    runtime_spec.loader.exec_module(runtime)
    return runtime


def policy_registry():
    runtime = real_runtime()
    policy = {'schema_version': '0.2', 'revision': '1', 'updated_at': None,
              'settings': copy.deepcopy(runtime.authority.DEFAULT_SETTINGS)}
    refs = {m['primary_model'] for m in policy['settings']['autopilots'].values()}
    refs.update(ref for m in policy['settings']['autopilots'].values() for ref in m['fallback_models'])
    registry = {'providers': {'zb': {'npm': '@ai-sdk/openai-compatible',
        'baseURL': runtime.BRIDGE_URL, 'apiKey': 'synthetic-not-a-secret',
        'models': {ref.split('/')[1]: {'id': ref.split('/')[1]} for ref in refs}}}}
    return runtime, policy, registry


def review():
    return {'verdict': 'changes_required', 'summary': 'One narrow presentation issue',
            'issues': ['panel/src/Card.tsx:12 card padding differs; adjust spacing; check layout'],
            'provisional_safe': True, 'deferred_issues': [{
                'issue_index': 0, 'category': 'minor_ui', 'severity': 'P3',
                'paths': ['panel/src/Card.tsx'], 'why_noncritical': 'Presentation spacing only; behavior preserved',
                'required_fix': 'Adjust card spacing to the approved reference',
                'verification': 'Check card screenshot and rerun complete configured gates',
                'safety': {k: 'unaffected' for k in d.SAFETY_FIELDS}}]}


@pytest.fixture
def journal(tmp_path):
    root = tmp_path / 'run'
    root.mkdir(mode=0o700)
    (root / 'debt').mkdir(mode=0o700)
    j = d.Journal(root, lane='panel', owner_uid=os.geteuid())
    j.provision()
    return j


def opened_payload():
    return {'candidate_sha256': 'a' * 64, 'issues': [{'issue_id': 'b' * 64}]}


def test_journal_empty_explicit_provision_and_modes(journal):
    assert journal.open_issues() == {}
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in journal.directory.iterdir())
    journal.provision()
    assert journal.read() == []


def test_missing_journal_never_means_empty(journal):
    (journal.directory / 'journal.jsonl').unlink()
    with pytest.raises((d.DebtBlocked, FileNotFoundError)):
        journal.open_issues()


def test_append_dedupe_conflict_and_no_deleted_history(journal):
    first = journal.append('opened', '1' * 64, opened_payload())
    assert journal.append('opened', '1' * 64, opened_payload()) == first
    assert len(journal.read()) == 1
    with pytest.raises(d.DebtBlocked, match='idempotency'):
        journal.append('opened', '1' * 64, {**opened_payload(), 'x': 1})
    journal.append('resolved', '2' * 64, {'candidate_sha256': 'c' * 64,
        'resolved_issues': [{'issue_id': 'b' * 64, 'original_candidate_sha256': 'a' * 64,
                             'candidate_sha256': 'c' * 64}]})
    assert journal.open_issues() == {}
    assert [r['kind'] for r in journal.read()] == ['opened', 'resolved']


def test_crash_after_append_before_tip_recovers_durably(journal, monkeypatch):
    original = journal._tip
    monkeypatch.setattr(journal, '_tip', lambda *a: (_ for _ in ()).throw(OSError('simulated fsync uncertainty')))
    with pytest.raises(d.DebtBlocked, match='authority'):
        journal.append('opened', '1' * 64, opened_payload())
    monkeypatch.setattr(journal, '_tip', original)
    assert len(journal.read()) == 1
    assert journal.append('opened', '1' * 64, opened_payload())['sequence'] == 1
    assert json.loads((journal.directory / 'tip.json').read_text())['sequence'] == 1


@pytest.mark.parametrize('corruption', ['partial', 'truncate', 'edited', 'duplicate-key', 'wrong-lane'])
def test_journal_corrupt_never_failopen(journal, corruption):
    journal.append('opened', '1' * 64, opened_payload())
    path = journal.directory / 'journal.jsonl'
    raw = path.read_bytes()
    if corruption == 'partial':
        path.write_bytes(raw[:-1])
    elif corruption == 'truncate':
        path.write_bytes(b'')
    elif corruption == 'edited':
        path.write_bytes(raw.replace(b'opened', b'resolved'))
    elif corruption == 'duplicate-key':
        path.write_bytes(raw.replace(b'{', b'{"kind":"opened",', 1))
    else:
        path.write_bytes(raw.replace(b'panel', b'harness'))
    with pytest.raises(d.DebtBlocked):
        journal.read()


@pytest.mark.parametrize('unsafe', ['symlink', 'hardlink', 'mode', 'parent-mode'])
def test_journal_refuses_unsafe_authority(journal, tmp_path, unsafe):
    path = journal.directory / 'journal.jsonl'
    if unsafe == 'symlink':
        path.unlink()
        path.symlink_to(tmp_path / 'elsewhere')
    elif unsafe == 'hardlink':
        os.link(path, tmp_path / 'alias')
    elif unsafe == 'mode':
        path.chmod(0o644)
    else:
        journal.directory.chmod(0o755)
    with pytest.raises(d.DebtBlocked):
        journal.read()


def test_complete_strong_classification_only():
    assert d.classify(review(), scopes=['panel/src/'])[0]['category'] == 'minor_ui'


@pytest.mark.parametrize('mutation', [
    lambda r: r.pop('provisional_safe'),
    lambda r: r['deferred_issues'][0].pop('safety'),
    lambda r: r['deferred_issues'][0]['safety'].update(finance='uncertain'),
    lambda r: r['deferred_issues'][0].update(category='unknown'),
    lambda r: r['deferred_issues'][0].update(severity='P1'),
    lambda r: r['deferred_issues'][0].update(issue_index=True),
    lambda r: r['deferred_issues'][0].update(paths=['backend/auth.py']),
    lambda r: r['deferred_issues'][0].update(paths=['panel/../outside.tsx']),
    lambda r: r['deferred_issues'][0].update(paths=['panel/src/secret.ts']),
    lambda r: r['issues'].append('unmapped issue'),
    lambda r: r['issues'].__setitem__(0, 'P1 security defect concealed as spacing'),
    lambda r: r.update(out_of_scope=['unresolved issue']),
    lambda r: r.update(verdict='blocked'),
    lambda r: r.update(verdict='pass'),
    lambda r: r['deferred_issues'][0].update(extra='unrecognized field'),
])
def test_missing_uncertain_or_critical_risk_stays_blocked(mutation):
    r = review()
    mutation(r)
    with pytest.raises((d.DebtBlocked, TypeError)):
        d.classify(r, scopes=['panel/src/'])


@pytest.fixture
def controller(journal, monkeypatch):
    root = journal.root
    accepted = root / 'snapshots/initial'
    accepted.mkdir(parents=True)
    (accepted / 'file').write_text('base')
    attempt = root / 'attempts/00-06'
    candidate = attempt / 'candidate'
    candidate.mkdir(parents=True)
    (candidate / 'file').write_text('changed')
    task = root / 'task.txt'
    task.write_text('Implement exact feature')

    def inventory(path):
        return {str(p.relative_to(path)): {'sha256': d.sha(p.read_bytes()), 'executable': False}
                for p in Path(path).rglob('*') if p.is_file()}

    views = {}

    def terminal(op, view):
        if view.get('unit') != op['unit'] or view.get('invocation') != op['invocation']:
            raise d.DebtBlocked('identity mismatch')
        return view['code']

    v = SimpleNamespace(Blocked=d.DebtBlocked, digest=d.sha, encoded=d.encoded,
                        safe_abs=lambda p, **kw: Path(p), read_regular=lambda p, *a: Path(p).read_bytes(),
                        load_json=lambda p: json.loads(Path(p).read_bytes()), inventory=inventory,
                        changes=lambda before, after, scopes: ['file'], terminal=terminal,
                        diagnostic_text=lambda t, n: t.replace('password=example', '[REDACTED]')[:n],
                        atomic=lambda p, value: Path(p).write_bytes(d.encoded(value)))
    stage = {'id': 'feature', 'gate': 'G1', 'scopes': ['panel/src/'], 'task_file': str(task),
             'tests': [{'mode': 'panel'}]}
    final = {**copy.deepcopy(stage), 'id': 'repair', 'gate': 'G2', 'debt_final_repair': True}
    obj = SimpleNamespace(root=root, fingerprint='f' * 64, c={'debt_lane': 'panel', 'stages': [stage, final],
                          'input_sha256': {str(task): d.sha(task.read_bytes())}}, 
                          save=lambda: None, event=lambda *a, **kw: None, debt_trusted=v,
                          driver=SimpleNamespace(show=lambda op: views[op['unit']]))
    obj.state = {'config_sha256': obj.fingerprint, 'stage': 0, 'attempt': 6, 'phase': 'reviewer',
                 'attempt_dir': str(attempt), 'after': inventory(candidate), 'changed': ['file'],
                 'manifest': inventory(accepted), 'accepted': str(accepted), 'active': None,
                 'receipts': [], 'accepted_gates': ['G0'],
                 'execution_attempt_selection': {'stage_id': 'feature', 'attempt': 6,
                    'policy_snapshot': {'revision': '1', 'settings': {'primary_attempts': 5, 'fallback_attempts': 2}}}}

    runtime, policy, registry = policy_registry()
    for number in range(7):
        obj.state['attempt'] = number
        binding = runtime.bind_attempt(obj.state, 'feature', 'panel', policy, registry)

    def operation(kind, report=None):
        folder = attempt / ('run-' + kind.replace(':', '-'))
        output = folder / 'output'
        output.mkdir(parents=True, exist_ok=True)
        op = {'kind': kind, 'unit': kind, 'invocation': kind, 'output': str(output),
              'source': str(candidate), 'exit_code': 0, 'model': binding['model']}
        views[kind] = {'unit': kind, 'invocation': kind, 'code': 0}
        if kind.startswith(('pretest:', 'test:')):
            evidence = {'success': True, 'returncode': 0, 'mode': 'panel', 'commands': []}
            raw = d.encoded(evidence)
            (output / 'result.json').write_bytes(raw)
            junit_raw = b'<testsuite><testcase name="checked"/></testsuite>'
            (output / 'junit.xml').write_bytes(junit_raw)
            op.update(helper_result=evidence, helper_result_sha256=d.sha(raw),
                      junit={'cases': 1, 'skipped': 0, 'sha256': d.sha(junit_raw)},
                      terminal_junit_sha256={'output/junit.xml': d.sha(junit_raw)})
        if report:
            raw = d.encoded(report)
            (output / 'review.json').write_bytes(raw)
            op['review_sha256'] = d.sha(raw)
        return op

    obj.state['results'] = [operation('builder'), operation('pretest:0')]
    result = operation('reviewer', review())
    monkeypatch.setattr(d, 'authority', lambda _: journal)
    return obj, stage, final, result, v, runtime, operation, views


def mark_provisional(c):
    obj, stage, final, result, v, runtime, operation, views = c
    assert d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)
    obj.state['results'] += [result, operation('test:0')]
    fields = d.receipt_fields(obj, stage, trusted=v)
    payload = obj.state['provisional_debt']['payload']
    receipt = {**fields, 'stage': stage['id'], 'attempt': obj.state['attempt'],
               'after_sha256': payload['candidate_sha256'], 'before_sha256': payload['base_sha256']}
    path = obj.root / 'receipts' / (stage['id'] + '.json')
    path.parent.mkdir(exist_ok=True)
    v.atomic(path, receipt)
    obj.state['receipts'].append({'path': str(path), 'sha256': v.digest(v.encoded(receipt))})
    return fields


def test_provisional_is_explicit_review_changes_not_fake_pass(controller, journal):
    fields = mark_provisional(controller)
    assert fields['acceptance_status'] == 'provisional'
    assert fields['review_verdict'] == 'changes_required'
    assert fields['open_issue_ids'] == list(journal.open_issues())
    assert journal.read()[0]['payload']['attempt'] == 6


def test_crash_after_journal_before_accept_is_idempotent(controller, journal):
    fields = mark_provisional(controller)
    obj, stage, _, _, v, *_ = controller
    assert d.receipt_fields(obj, stage, trusted=v) == fields
    assert len(journal.read()) == 1


@pytest.mark.parametrize('failure', ['test-failed', 'missing-pretest', 'candidate-drift', 'wrong-attempt', 'wrong-stage', 'unknown-identity', 'review-drift', 'pg-identity'])
def test_genuine_failure_never_provisional(controller, failure):
    obj, stage, _, result, v, runtime, operation, views = controller
    if failure == 'test-failed':
        obj.state['results'][1]['exit_code'] = 1
    elif failure == 'missing-pretest':
        obj.state['results'].pop()
    elif failure == 'candidate-drift':
        (Path(obj.state['attempt_dir']) / 'candidate/file').write_text('tamper')
    elif failure == 'wrong-attempt':
        obj.state['execution_attempt_selection']['attempt'] = 5
    elif failure == 'wrong-stage':
        obj.state['execution_attempt_selection']['stage_id'] = 'other'
    elif failure == 'unknown-identity':
        views['pretest:0']['invocation'] = 'replaced'
    elif failure == 'review-drift':
        (Path(result['output']) / 'review.json').write_text('{}')
    else:
        stage['tests'][0]['mode'] = 'pg'
    with pytest.raises(d.DebtBlocked):
        d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)


def test_five_plus_two_no_early_provisional_or_epoch_reset(controller):
    obj, stage, _, result, v, runtime, *_ = controller
    saved = copy.deepcopy(obj.state)
    fresh = {'attempt': 0, 'active': None}
    runtime, policy, registry = policy_registry()
    for attempt in range(6):
        fresh['attempt'] = attempt
        runtime.bind_attempt(fresh, stage['id'], 'panel', policy, registry)
        obj.state.update(attempt=attempt, execution_attempt_selection=fresh['execution_attempt_selection'],
                         execution_model_cycle=fresh['execution_model_cycle'])
        assert d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime) is False
    obj.state = saved
    assert not d.allow_replan(obj.state)
    assert obj.state['execution_attempt_selection']['attempt'] == 6


def test_exhausted_missing_classification_blocks_clear_reason(controller):
    obj, stage, _, result, v, runtime, *_ = controller
    r = review()
    r.pop('provisional_safe')
    (Path(result['output']) / 'review.json').write_bytes(d.encoded(r))
    with pytest.raises(d.DebtBlocked, match='explicit provisional'):
        d.reviewer_provisional(obj, stage, result, r, trusted=v, execution_runtime=runtime)


def test_final_repair_never_provisional(controller):
    obj, stage, _, result, v, runtime, *_ = controller
    stage['debt_final_repair'] = True
    with pytest.raises(d.DebtBlocked, match='final repair'):
        d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)


def test_final_incomplete_cannot_complete(controller, journal):
    mark_provisional(controller)
    obj, _, _, _, v, *_ = controller
    with pytest.raises(d.DebtBlocked, match='unresolved'):
        d.completion_guard(obj, trusted=v)


def test_empty_final_explicit_skip_no_product_pass_or_fake_tests(controller, journal):
    obj, _, stage, _, v, *_ = controller
    obj.state.update(stage=1, phase='prepare', attempt=0)
    assert d.final_prepare(obj, stage, trusted=v)
    receipt = json.loads((obj.root / 'receipts/repair.json').read_text())
    assert receipt['status'] == 'not_needed'
    assert receipt['product_acceptance'] is False and receipt['operations'] == []
    assert 'acceptance_status' not in receipt
    assert d.completion_guard(obj, trusted=v)
    assert journal.read()[0]['kind'] == 'not_needed'


def test_nonempty_final_supplies_exact_requirements_and_does_not_skip(controller, journal):
    mark_provisional(controller)
    obj, _, stage, _, v, *_ = controller
    obj.state.update(stage=1, phase='prepare', attempt=0)
    obj.state.pop('provisional_debt')
    assert not d.final_prepare(obj, stage, trusted=v)
    prompt = d.repair_prompt(obj, stage, trusted=v)
    issue_id = next(iter(journal.open_issues()))
    assert issue_id in prompt and 'original_candidate_sha256' in prompt and 'current_base_sha256' in prompt


def test_final_resolution_current_candidate_provenance_and_replay(controller, journal):
    mark_provisional(controller)
    obj, _, _, _, v, *_ = controller
    guard = {'stage_index': 1, 'candidate_sha256': 'c' * 64, 'review_sha256': 'd' * 64,
             'gates': journal.read()[0]['payload']['gates']}
    issue_id, origin = next(iter(journal.open_issues().items()))
    resolution = {'verdict': 'pass', 'issues': [], 'resolved_issues': [{
        'issue_id': issue_id, 'original_candidate_sha256': origin['origin']['candidate_sha256'],
        'candidate_sha256': 'c' * 64, 'verification': 'Checked current card spacing and full gate outputs'}]}
    first = d._resolve(obj, guard, resolution)
    assert d._resolve(obj, guard, resolution) == first
    assert journal.open_issues() == {} and len(journal.read()) == 2


@pytest.mark.parametrize('wrong', ['stale-candidate', 'wrong-original', 'missing-issue', 'missing-gates', 'same-stage'])
def test_model_claim_stale_resolution_never_clears_debt(controller, journal, wrong):
    mark_provisional(controller)
    obj, *_ = controller
    issue_id, origin = next(iter(journal.open_issues().items()))
    guard = {'stage_index': 1, 'candidate_sha256': 'c' * 64, 'review_sha256': 'd' * 64,
             'gates': journal.read()[0]['payload']['gates']}
    item = {'issue_id': issue_id, 'original_candidate_sha256': origin['origin']['candidate_sha256'],
            'candidate_sha256': 'c' * 64, 'verification': 'verified current code'}
    r = {'resolved_issues': [item]}
    if wrong == 'stale-candidate':
        item['candidate_sha256'] = 'e' * 64
    elif wrong == 'wrong-original':
        item['original_candidate_sha256'] = 'e' * 64
    elif wrong == 'missing-issue':
        r['resolved_issues'] = []
    elif wrong == 'missing-gates':
        guard['gates'] = []
    else:
        guard['stage_index'] = 0
    with pytest.raises(d.DebtBlocked):
        d._resolve(obj, guard, r)
    assert journal.open_issues()


@pytest.mark.parametrize('where', ['prepare', 'complete'])
def test_restored_empty_ledger_with_accepted_debt_receipt_blocks(controller, journal, where):
    before = {name: (journal.directory / name).read_bytes() for name in ('journal.jsonl', 'tip.json')}
    mark_provisional(controller)
    obj, _, stage, _, v, *_ = controller
    obj.state.pop('provisional_debt')
    obj.state.update(stage=1, phase='prepare', attempt=0)
    for name, data in before.items():
        (journal.directory / name).write_bytes(data)
    with pytest.raises(d.DebtBlocked, match='missing canonical'):
        if where == 'prepare':
            d.final_prepare(obj, stage, trusted=v)
        else:
            d.completion_guard(obj, trusted=v)


@pytest.mark.parametrize('mutation', ['missing-event', 'new-current-source'])
def test_empty_final_stale_receipt_never_completes(controller, journal, mutation):
    obj, _, stage, _, v, *_ = controller
    empty = {name: (journal.directory / name).read_bytes() for name in ('journal.jsonl', 'tip.json')}
    obj.state.update(stage=1, phase='prepare', attempt=0)
    assert d.final_prepare(obj, stage, trusted=v)
    if mutation == 'missing-event':
        for name, data in empty.items():
            (journal.directory / name).write_bytes(data)
    else:
        (Path(obj.state['accepted']) / 'file').write_text('unreviewed-current-source')
        obj.state['manifest'] = v.inventory(Path(obj.state['accepted']))
    with pytest.raises(d.DebtBlocked, match='stale or unrelated'):
        d.completion_guard(obj, trusted=v)


def test_recovered_tip_fsyncs_journal_first_and_sync_error_blocks(journal, monkeypatch):
    original = journal._tip
    monkeypatch.setattr(journal, '_tip', lambda *a: (_ for _ in ()).throw(OSError('crash')))
    with pytest.raises(d.DebtBlocked):
        journal.append('opened', '1' * 64, opened_payload())
    order = []
    real_sync = os.fsync
    def sync(fd):
        name = os.readlink('/proc/self/fd/' + str(fd))
        if name.endswith('journal.jsonl'):
            order.append('journal-fsync')
        real_sync(fd)
    def tip(*args):
        order.append('tip')
        original(*args)
    monkeypatch.setattr(os, 'fsync', sync)
    monkeypatch.setattr(journal, '_tip', tip)
    assert journal.open_issues()
    assert order[:2] == ['journal-fsync', 'tip']


@pytest.mark.parametrize('extra', [False, True])
def test_accepted_base_modified_after_prepare_blocks_provisional(controller, extra):
    obj, stage, _, result, v, runtime, *_ = controller
    (Path(obj.state['accepted']) / ('extra' if extra else 'file')).write_text('tamper')
    with pytest.raises(d.DebtBlocked, match='accepted base identity'):
        d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)


def test_real_runtime_legacy_gets_exactly_two_fallbacks_without_counter_reset():
    runtime, policy, registry = policy_registry()
    state = {'attempt': 18, 'active': None}
    first = runtime.bind_attempt(state, 'feature', 'panel', policy, registry)
    assert first['slot'] == 5 and first['role'] == 'fallback'
    assert not runtime.retry_exhausted(state)
    state['attempt'] = 19
    last = runtime.bind_attempt(state, 'feature', 'panel', policy, registry)
    assert last['slot'] == 6 and runtime.retry_exhausted(state)
    state['attempt'] = 20
    with pytest.raises(runtime.RuntimePolicyError, match='exhausted'):
        runtime.bind_attempt(state, 'feature', 'panel', policy, registry)
    assert state['execution_model_cycle']['origin_attempt'] == 18


def test_final_verification_only_current_base_real_full_gates_and_review(controller, journal):
    mark_provisional(controller)
    obj, _, stage, _, v, runtime, operation, views = controller
    obj.state.pop('provisional_debt')
    issue_id, entry = next(iter(journal.open_issues().items()))
    # Later normal stages already corrected source; no artificial final delta.
    obj.state['stage'] = 1
    obj.state['manifest'] = v.inventory(Path(obj.state['accepted']))
    current = d.sha(d.encoded(obj.state['manifest']))
    final_dir = obj.root / 'attempts/01-00'
    candidate = final_dir / 'candidate'
    candidate.mkdir(parents=True)
    (candidate / 'file').write_bytes((Path(obj.state['accepted']) / 'file').read_bytes())
    obj.state.update(attempt=0, attempt_dir=str(final_dir), after=v.inventory(candidate), changed=[])
    previous_ops = [operation('builder'), operation('pretest:0'), operation('reviewer', {
        'verdict': 'pass', 'issues': [], 'summary': 'Verified current repaired source', 'resolved_issues': [{
            'issue_id': issue_id, 'original_candidate_sha256': entry['origin']['candidate_sha256'],
            'candidate_sha256': current, 'verification': 'Verified card spacing on current source plus full mandatory gates'}]}),
        operation('test:0')]
    # Transfer actual fresh test/review evidence into the exact final operation root.
    import shutil
    for op in previous_ops:
        old = Path(op['output'])
        dest = final_dir / old.parent.name / 'output'
        shutil.copytree(old, dest)
        op['output'], op['source'] = str(dest), str(candidate)
    obj.state['results'] = previous_ops
    fields = d.receipt_fields(obj, stage, trusted=v)
    assert fields['verification_only'] is True and fields['acceptance_status'] == 'verified'
    assert journal.open_issues() == {}
    receipt = {**fields, 'stage': stage['id'], 'gate': stage['gate'], 'after_sha256': current}
    path = obj.root / 'receipts/repair.json'
    v.atomic(path, receipt)
    obj.state['receipts'].append({'path': str(path), 'sha256': d.sha(d.encoded(receipt))})
    obj.state['stage'] = 2
    assert d.completion_guard(obj, trusted=v)
    (Path(obj.state['accepted']) / 'file').write_text('unreviewed after final closure')
    obj.state['manifest'] = v.inventory(Path(obj.state['accepted']))
    with pytest.raises(d.DebtBlocked, match='stale or unrelated'):
        d.completion_guard(obj, trusted=v)


def certified_gate_result(c, kind, *, mode='harness', skipped_names=None):
    import xml.etree.ElementTree as ET
    obj, stage, _, _, v, _, operation, _ = c
    op = operation(kind)
    gate_source = Path(obj.state['attempt_dir']) / ('run-' + kind.replace(':', '-')) / 'test-source'
    report = gate_source / '.gate-output' / 'harness-proof' / 'junit.xml'
    report.parent.mkdir(parents=True, exist_ok=True)
    # Real trusted helper schema: 942 passing plus the 2 allowed package-only smoke skips.
    tree = ET.Element('testsuite')
    for index in range(942):
        ET.SubElement(tree, 'testcase', name='passing_' + str(index), classname='test_cli')
    smokes = {'test_installed_core_cli_and_modules': 'HARNESS_INSTALLED_PYTHON',
              'test_installed_snapshot_worker_imports': 'HARNESS_BACKEND_INSTALLED_PYTHON'}
    for name in (list(smokes) if skipped_names is None else skipped_names):
        case = ET.SubElement(tree, 'testcase', name=name, classname='tests.test_installed_package')
        ET.SubElement(case, 'skipped', message='set ' + smokes.get(name, 'UNRECOGNIZED') +
                      ' to a prepared wheel-install venv (see harness/README.md)')
    ET.ElementTree(tree).write(report, encoding='utf-8')
    counts = {'tests': len(tree), 'failures': 0, 'errors': 0, 'skipped': len(tree) - 942, 'passed': 942}
    evidence = {'schema_version': 1, 'root': '/workspace', 'success': True, 'returncode': 0,
                'mode': mode, 'junit': counts, 'commands': [],
                'skip_justification': [{'test': name, 'reason': 'verified separately by package mode'}
                                       for name in list(smokes)],
                'artifacts': ['/workspace/.gate-output/harness-proof/junit.xml']}
    raw = d.encoded(evidence)
    (Path(op['output']) / 'result.json').write_bytes(raw)
    op.update(source=str(gate_source), helper_result=evidence, helper_result_sha256=d.sha(raw))
    op.pop('junit', None)
    op['terminal_junit_sha256'] = {'source/.gate-output/harness-proof/junit.xml': d.sha(report.read_bytes())}
    return op


def test_ordinary_verified_harness_accepts_exact_trusted_942_pass_2_legacy_skips(controller):
    obj, stage, _, _, v, _, operation, _ = controller
    stage['tests'] = [{'mode': 'harness'}]
    passing_review = operation('reviewer', {'verdict': 'pass', 'issues': [], 'summary': 'Independent current candidate review'})
    obj.state['results'] = [operation('builder'), certified_gate_result(controller, 'pretest:0'),
                            passing_review, certified_gate_result(controller, 'test:0')]
    fields = d.receipt_fields(obj, stage, trusted=v)
    assert fields == {'acceptance_status': 'verified', 'open_issue_ids': []}


@pytest.mark.parametrize('mutation', ['new-skip', 'missing-justification', 'forged-count', 'missing-artifact', 'pg-mode', 'wrong-message'])
def test_ordinary_verified_never_accepts_new_or_unproven_skips(controller, mutation):
    obj, stage, _, _, v, _, operation, _ = controller
    stage['tests'] = [{'mode': 'harness'}]
    op = certified_gate_result(controller, 'pretest:0', skipped_names=['test_new_required'] if mutation == 'new-skip' else None)
    evidence = op['helper_result']
    if mutation == 'missing-justification':
        evidence['skip_justification'] = []
    elif mutation == 'forged-count':
        evidence['junit']['tests'] = 943
    elif mutation == 'missing-artifact':
        evidence['artifacts'] = []
    elif mutation == 'pg-mode':
        stage['tests'][0]['mode'] = evidence['mode'] = 'pg'
    elif mutation == 'wrong-message':
        report = Path(op['source']) / '.gate-output/harness-proof/junit.xml'
        report.write_text(report.read_text().replace('prepared wheel-install', 'anything'))
    raw = d.encoded(evidence)
    (Path(op['output']) / 'result.json').write_bytes(raw)
    op['helper_result_sha256'] = d.sha(raw)
    obj.state['results'] = [operation('builder'), op, operation('reviewer', {
        'verdict': 'pass', 'issues': [], 'summary': 'Candidate review'}), certified_gate_result(controller, 'test:0')]
    with pytest.raises(d.DebtBlocked):
        d.receipt_fields(obj, stage, trusted=v)


def test_provisional_smoke_omissions_need_actual_current_package_gate(controller):
    obj, stage, _, result, v, runtime, operation, _ = controller
    stage['tests'] = [{'mode': 'harness'}]
    obj.state['results'] = [operation('builder'), certified_gate_result(controller, 'pretest:0')]
    with pytest.raises(d.DebtBlocked, match='successful package verification'):
        d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)


def test_provisional_smoke_omissions_with_current_successful_package_gate(controller):
    obj, stage, _, result, v, runtime, operation, _ = controller
    stage['tests'] = [{'mode': 'harness'}, {'mode': 'package'}]
    package = operation('pretest:1')
    evidence = {'success': True, 'returncode': 0, 'mode': 'package',
                'junit': {'tests': 2, 'passed': 2, 'failures': 0, 'errors': 0, 'skipped': 0}}
    raw = d.encoded(evidence)
    (Path(package['output']) / 'result.json').write_bytes(raw)
    package.update(helper_result=evidence, helper_result_sha256=d.sha(raw))
    obj.state['results'] = [operation('builder'), certified_gate_result(controller, 'pretest:0'), package]
    assert d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)


def test_legacy_ordinary_certified_smoke_skips_remain_compatible_but_not_debt(controller):
    obj, stage, _, result, v, runtime, operation, _ = controller
    stage['tests'] = [{'mode': 'harness'}]
    before = certified_gate_result(controller, 'pretest:0')
    after = certified_gate_result(controller, 'test:0')
    before.pop('terminal_junit_sha256')
    after.pop('terminal_junit_sha256')
    passing = operation('reviewer', {'verdict': 'pass', 'issues': [], 'summary': 'Legacy ordinary independently verified candidate'})
    obj.state['results'] = [operation('builder'), before, passing, after]
    assert d.receipt_fields(obj, stage, trusted=v)['acceptance_status'] == 'verified'
    result = operation('reviewer', review())
    obj.state['results'] = [operation('builder'), before]
    with pytest.raises(d.DebtBlocked, match='captured at trusted test completion'):
        d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)


def test_recorded_terminal_junit_hash_detects_unchanged_count_xml_rewrite(controller):
    obj, stage, _, result, v, runtime, operation, _ = controller
    stage['tests'] = [{'mode': 'harness'}]
    before = certified_gate_result(controller, 'pretest:0')
    report = Path(before['source']) / '.gate-output/harness-proof/junit.xml'
    # All counts/skipped names/messages remain identical: only original terminal hash detects this.
    report.write_bytes(report.read_bytes().replace(b'passing_0', b'rewritten'))
    obj.state['results'] = [operation('builder'), before, operation('reviewer', {
        'verdict': 'pass', 'issues': [], 'summary': 'Candidate review'}), certified_gate_result(controller, 'test:0')]
    with pytest.raises(d.DebtBlocked, match='changed since trusted test completion'):
        d.receipt_fields(obj, stage, trusted=v)


def test_guard_journal_provenance_contains_terminal_recorded_junit_hash(controller):
    obj, stage, _, result, v, runtime, operation, _ = controller
    assert d.reviewer_provisional(obj, stage, result, review(), trusted=v, execution_runtime=runtime)
    gate = obj.state['provisional_debt']['payload']['gates'][0]
    assert gate['terminal_junit_sha256'] == obj.state['results'][1]['terminal_junit_sha256']
    assert gate['terminal_junit_sha256']
