"""Candidate-bound external browser evidence must never manufacture a pass."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[3] / 'deploy/dev-swarm/panel_browser_evidence.py'
spec = importlib.util.spec_from_file_location('panel_browser_evidence_tests', MODULE)
browser = importlib.util.module_from_spec(spec)
spec.loader.exec_module(browser)


class Blocked(Exception):
    pass


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inventory(root):
    return {str(p.relative_to(root)): {'sha256': digest(p.read_bytes()), 'executable': False}
            for p in sorted(Path(root).rglob('*')) if p.is_file()}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    run = tmp_path / 'run'
    attempt = run / 'attempts/07-18'
    candidate = attempt / 'candidate'
    candidate.mkdir(parents=True)
    (candidate / 'source.tsx').write_text('immutable')
    inputs = attempt / 'run-abc/input'
    inputs.mkdir(parents=True)
    task = run / 'task.txt'
    task.write_text('immutable task')
    stage = {'id': '07-autopilot-models', 'task_file': str(task)}
    events = []
    closure = run / 'closure'
    closure.mkdir()
    (closure / 'pin.json').write_text('closure pin')
    fixture_root = tmp_path / 'code'
    fixture_root.mkdir()
    fixture_hashes = {}
    for name in browser.FIXTURE_FILES:
        (fixture_root / name).write_text('fixture ' + name)
        fixture_hashes[name] = digest((fixture_root / name).read_bytes())
    monkeypatch.setattr(browser, 'FIXTURE_ROOT', fixture_root)
    obj = SimpleNamespace(root=run, c={'closure': str(closure)}, fingerprint='config', state={
        'attempt_dir': str(attempt), 'active': None, 'after': inventory(candidate)},
        event=lambda *args, **kwargs: events.append((args, kwargs)))
    identity = digest(encoded(obj.state['after']))
    proof = tmp_path / 'authority/proof-01'
    proof.mkdir(parents=True)
    result = {'scope': 'integrated-actual-App-stage07', 'candidateManifestSha256': identity,
              'visual_verified': False, 'technical_final_gate_replaced': False,
              'automated_checks_verified': False, 'checks': [{'pass': False}],
              'errors': [], 'failures': [{'requirement': 'contrast'}],
              'screenshotHashes': {'dark-sample-320.png': digest(b'png')}, 'evidence': [],
              'fixtureHashes': fixture_hashes, 'closurePinSha256': digest(b'closure pin'),
              'candidateAfterManifestSha256': identity}
    (proof / 'result.json').write_bytes(encoded(result))
    (proof / 'dark-sample-320.png').write_bytes(b'png')
    receipt = {'schema_version': 1, 'candidate_manifest_sha256': identity,
               'stage': stage['id'], 'config_sha256': obj.fingerprint,
               'task_sha256': digest(task.read_bytes()), 'run_root': str(run),
               'proof_directory': proof.name, 'fixture_hashes': fixture_hashes,
               'closure_pin_sha256': digest(b'closure pin'),
               'artifacts': {'result.json': digest(encoded(result)), 'dark-sample-320.png': digest(b'png')},
               'coordinator_visual_review': {'status': 'failed', 'summary': 'Measured contrast failure'}}
    authority = proof.parent / 'authority.json'
    authority.write_bytes(encoded(receipt))
    def safe_abs(path, trusted=False):
        p = Path(path)
        if not p.is_absolute() or '..' in p.parts or p.is_symlink():
            raise Blocked('unsafe')
        return p
    def read_regular(path, limit=10000000):
        data = Path(path).read_bytes()
        if len(data) > limit:
            raise Blocked('too large')
        return data
    v = SimpleNamespace(Blocked=Blocked, safe_abs=safe_abs, read_regular=read_regular,
                        relpath=lambda value: value, digest=digest, encoded=encoded,
                        inventory=inventory, ownership=lambda *args, **kwargs: None)
    # Functional cases isolate root ownership policy; separate test below covers it.
    monkeypatch.setattr(browser, '_trusted', lambda v, path: v.safe_abs(path, trusted=True))
    def save():
        authority.write_bytes(encoded(receipt))
    return SimpleNamespace(obj=obj, stage=stage, inputs=inputs, authority=authority,
                           receipt=receipt, proof=proof, result=result, v=v, save=save,
                           candidate=candidate, events=events)


def attach(s, kind='reviewer'):
    return browser.attach(s.obj, s.stage, kind, s.inputs, trusted=s.v, authority=s.authority)


def test_failed_measurements_attach_without_becoming_pass(setup):
    s = setup
    assert attach(s) is True
    copied = json.loads((s.inputs / 'coordinator-browser/result.json').read_text())
    assert copied['visual_verified'] is False
    assert copied['automated_checks_verified'] is False
    assert s.obj.state['active'] is None
    assert inventory(s.candidate) == s.obj.state['after']
    assert s.events[-1][1]['visual_status'] == 'failed'


def test_unrelated_gate_never_reads_or_attaches_authority(setup):
    s = setup
    s.authority.write_text('corrupt')
    assert attach(s, 'pretest:0') is False
    assert not (s.inputs / 'coordinator-browser').exists()


def test_builder_attaches_verified_historical_failed_feedback(setup):
    s = setup
    s.receipt.update(candidate_path=str(s.candidate), findings=[{'id': 'contrast', 'ratio': 2.46}])
    s.save()
    assert attach(s, 'builder') is True
    feedback = json.loads((s.inputs / 'coordinator-browser/feedback.json').read_text())
    assert feedback['not_current_verification'] is True
    assert feedback['status'] == 'historical_failed_candidate'
    assert feedback['findings'][0]['id'] == 'contrast'


def test_builder_never_inherits_historical_pass(setup):
    s = setup
    s.receipt['coordinator_visual_review']['status'] = 'passed'
    s.save()
    assert attach(s, 'builder') is False


def test_builder_historical_source_must_remain_verified(setup):
    s = setup
    s.receipt.update(candidate_path=str(s.candidate), findings=[{'id': 'contrast'}])
    s.save()
    (s.candidate / 'source.tsx').write_text('changed')
    with pytest.raises(Blocked, match='historical browser candidate changed'):
        attach(s, 'builder')


def test_missing_authority_is_unavailable(setup):
    s = setup
    s.authority.unlink()
    assert attach(s) is False


def test_stale_candidate_proof_is_not_inherited(setup):
    s = setup
    s.receipt['candidate_manifest_sha256'] = 'old'
    s.save()
    assert attach(s) is False
    assert s.events[-1][0] == ('browser_evidence_unavailable',)
    assert not (s.inputs / 'coordinator-browser').exists()


@pytest.mark.parametrize('key,value', [('config_sha256', 'old'), ('task_sha256', 'old'),
                                      ('run_root', '/other'), ('proof_directory', '../escape')])
def test_authority_identity_and_path_mismatches_block(setup, key, value):
    s = setup
    s.receipt[key] = value
    s.save()
    with pytest.raises(Blocked):
        attach(s)


def test_active_reviewer_input_never_mutated(setup):
    s = setup
    s.obj.state['active'] = {'unit': 'running'}
    with pytest.raises(Blocked, match='active operation'):
        attach(s)
    assert not (s.inputs / 'coordinator-browser').exists()


def test_artifact_substitution_blocks(setup):
    s = setup
    (s.proof / 'dark-sample-320.png').write_bytes(b'changed')
    with pytest.raises(Blocked, match='digest/size'):
        attach(s)


def test_candidate_changed_blocks(setup):
    s = setup
    (s.candidate / 'source.tsx').write_text('changed')
    with pytest.raises(Blocked, match='candidate changed'):
        attach(s)


def test_missing_screenshot_from_artifacts_blocks(setup):
    s = setup
    del s.receipt['artifacts']['dark-sample-320.png']
    s.save()
    with pytest.raises(Blocked, match='screenshot artifacts incomplete'):
        attach(s)


def test_coordinator_cannot_pass_failed_automated_checks(setup):
    s = setup
    s.receipt['coordinator_visual_review']['status'] = 'passed'
    s.save()
    with pytest.raises(Blocked, match='contradicts|coverage incomplete'):
        attach(s)


def test_pass_requires_all_widths_and_zoom_coverage(setup):
    s = setup
    s.result.update(automated_checks_verified=True, checks=[{'pass': True}], errors=[], failures=[])
    (s.proof / 'result.json').write_bytes(encoded(s.result))
    s.receipt['artifacts']['result.json'] = digest(encoded(s.result))
    s.receipt['coordinator_visual_review']['status'] = 'passed'
    s.save()
    with pytest.raises(Blocked, match='contradicts|coverage incomplete'):
        attach(s)


def test_names_only_candidate_bound_pass_is_rejected_until_certified(setup):
    s = setup
    names = {f'{theme}-{view}-{width}' for theme in ('dark', 'light')
             for view in ('autopilot', 'models') for width in (1280, 1000, 760, 400, 320)}
    names |= {f'{theme}-{view}-zoom200' for theme in ('dark', 'light') for view in ('autopilot', 'models')}
    s.result.update(automated_checks_verified=True, checks=[{'pass': True}], errors=[], failures=[],
                    evidence=[{'name': name} for name in sorted(names)])
    (s.proof / 'result.json').write_bytes(encoded(s.result))
    s.receipt['artifacts']['result.json'] = digest(encoded(s.result))
    s.receipt['coordinator_visual_review']['status'] = 'passed'
    s.save()
    with pytest.raises(Blocked, match='contradicts|coverage incomplete'):
        attach(s)


def test_duplicate_authority_keys_rejected(setup):
    s = setup
    s.authority.write_text('{"schema_version":1,"schema_version":1}')
    with pytest.raises(Blocked, match='duplicate'):
        attach(s)


def test_existing_attachment_cannot_be_overwritten(setup):
    s = setup
    assert attach(s)
    with pytest.raises(Blocked, match='already exists'):
        attach(s)


@pytest.mark.parametrize('reserved', ['authority.json', 'feedback.json', 'script.js', 'page.html'])
def test_reserved_and_executable_artifacts_rejected(setup, reserved):
    s = setup
    (s.proof / reserved).write_text('untrusted')
    s.receipt['artifacts'][reserved] = digest(b'untrusted')
    s.save()
    with pytest.raises(Blocked, match='reserved or not an inert'):
        attach(s)
    assert not (s.inputs / 'coordinator-browser').exists()


@pytest.mark.parametrize('field', ['fixtureHashes', 'closurePinSha256', 'candidateAfterManifestSha256'])
def test_result_provenance_fields_are_mandatory(setup, field):
    s = setup
    del s.result[field]
    (s.proof / 'result.json').write_bytes(encoded(s.result))
    s.receipt['artifacts']['result.json'] = digest(encoded(s.result))
    s.save()
    with pytest.raises(Blocked, match='provenance|after-candidate'):
        attach(s)


def test_changed_fixture_code_rejected(setup):
    s = setup
    (browser.FIXTURE_ROOT / 'fixtures.json').write_text('changed')
    with pytest.raises(Blocked, match='fixture provenance'):
        attach(s)


def test_changed_closure_pin_rejected(setup):
    s = setup
    (Path(s.obj.c['closure']) / 'pin.json').write_text('changed')
    with pytest.raises(Blocked, match='closure provenance'):
        attach(s)


def test_attachment_must_be_in_new_run_input(setup):
    s = setup
    s.inputs = s.inputs.parent.parent / 'input'
    s.inputs.mkdir()
    with pytest.raises(Blocked, match='outside fresh'):
        attach(s)


def valid_certification():
    import struct
    names = {f'{theme}-{view}-{width}' for theme in ('dark', 'light')
             for view in ('autopilot', 'models') for width in (1280, 1000, 760, 400, 320)}
    names |= {f'{theme}-{view}-zoom200' for theme in ('dark', 'light') for view in ('autopilot', 'models')}
    names |= {f'dark-{view}-320' for view in ('aliases', 'worker', 'autopilot-editor', 'conductor', 'cli', 'prompts', 'verify')}
    names.add('mobile-drawer-open')
    checks = [{'pass': True, 'requirement': requirement} for requirement in (
        'no browser runtime errors', 'full candidate unchanged after browser checks',
        'mobile drawer Escape closes', 'mobile drawer restores trigger focus',
        'STOP dialog Escape closes without mutation', 'STOP dialog restores trigger focus',
        'native STOP dialog prevents background-page focus',
        'direct entry and refresh retain intended CLI editor', 'Back restores autopilot context',
        'Forward restores CLI context')]
    blobs, rows, hashes = {}, [], {}
    for name in sorted(names):
        theme = 'light' if name.startswith('light-') else 'dark'
        zoom = name.endswith('zoom200')
        width = 640 if zoom else int(name.rsplit('-', 1)[-1]) if name.rsplit('-', 1)[-1].isdigit() else 320
        dpr = 2 if zoom else 1
        file = name + '.png'
        blobs[file] = b'\x89PNG\r\n\x1a\n' + b'\0' * 8 + struct.pack('>II', width * dpr, 1000)
        hashes[file] = digest(blobs[file])
        editor_routes = {'aliases': '/models?editor=routes', 'worker': '/models?editor=worker',
                         'autopilot-editor': '/models?editor=autopilot', 'conductor': '/models?editor=conductor',
                         'cli': '/models?editor=cli', 'prompts': '/models?view=prompts', 'verify': '/models?view=verify'}
        if name == 'mobile-drawer-open':
            url = '/autopilot?view=settings'
        else:
            scenario = name[len(theme) + 1:].rsplit('-', 1)[0]
            url = editor_routes.get(scenario, '/autopilot?view=settings' if scenario == 'autopilot' else '/models?editor=roles')
        row = {'name': name, 'theme': theme, 'url': url, 'screenshot': file,
               'screenshotDimensions': {'width': width * dpr, 'height': 1000},
               'viewport': {'width': width, 'height': 500, 'dpr': dpr},
               'geometry': {'viewport': width, 'scrollWidth': width, 'clipped': [], 'overlaps': [], 'controls': [{}]},
               'contrast': {'unsupported': [], 'measurements': [{'threshold': 4.5, 'ratio': 7,
                    'pass': True, 'method': 'computed-solid-or-linear-gradient-worst-case'}]},
               'keyboard': [{'hit': True, 'left': 10, 'right': 50, 'top': 10, 'bottom': 54,
                             'width': width, 'height': 500,
                             'rects': [{'x': 10, 'y': 10, 'width': 40, 'height': 44}],
                             'focus': {'visible': True, 'width': 2, 'style': 'solid', 'outsideRatio': 4}} for _ in range(4)]}
        if zoom:
            row['zoom'] = {'method': 'native-XTest-browser-shortcut',
                           'before': {'width': 1280, 'dpr': 1, 'outerWidth': 1280},
                           'after': {'width': 640, 'dpr': 2, 'outerWidth': 1280}}
        rows.append(row)
        checks.extend({'pass': True, 'requirement': name + ': ' + suffix} for suffix in (
            'no page-wide horizontal overflow', 'all rendered nodes horizontally contained',
            'visible controls not occluded', 'measured text AA contrast',
            'rendered text paint supported by measurement', 'keyboard traversal preserves route',
            'actual App remains rendered before screenshot'))
    result = {'automated_checks_verified': True, 'errors': [], 'failures': [],
              'checks': checks, 'evidence': rows, 'screenshotHashes': hashes, 'screenshots': sorted(hashes)}
    assessment = {'status': 'passed', 'summary': 'All screenshots independently reviewed', 'reviewed_screenshots': hashes}
    return result, assessment, blobs


def test_concrete_certification_metrics_pass():
    result, assessment, blobs = valid_certification()
    browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


@pytest.mark.parametrize('mutation', ['route', 'width', 'png', 'focus', 'contrast', 'zoom', 'theme', 'screenshot_review', 'checks', 'coverage'])
def test_concrete_certification_rejects_forged_metrics(mutation):
    result, assessment, blobs = valid_certification()
    row = next(row for row in result['evidence'] if row['name'] == 'dark-models-1280')
    if mutation == 'route':
        row['url'] = '/home'
    if mutation == 'width':
        row['viewport']['width'] = 1000
    if mutation == 'png':
        blobs[row['screenshot']] = b'not a PNG'
    if mutation == 'focus':
        row['keyboard'][0]['focus']['outsideRatio'] = 1
    if mutation == 'contrast':
        row['contrast']['measurements'][0]['ratio'] = 2.46
    if mutation == 'zoom':
        next(row for row in result['evidence'] if row['name'].endswith('zoom200'))['zoom']['after']['width'] = 1280
    if mutation == 'theme':
        row['theme'] = 'light'
    if mutation == 'screenshot_review':
        assessment['reviewed_screenshots'] = {}
    if mutation == 'checks':
        result['checks'] = [{'pass': True, 'requirement': 'one arbitrary check'}]
    if mutation == 'coverage':
        result['evidence'] = [row]
    with pytest.raises(Blocked):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


@pytest.mark.parametrize('mutation', ['review_only_unrelated', 'row_unreviewed', 'row_reuses_other', 'hash_substitution', 'extra_unreviewed'])
def test_certificate_screenshot_review_is_bound_to_each_exact_scenario(mutation):
    result, assessment, blobs = valid_certification()
    row = next(row for row in result['evidence'] if row['name'] == 'dark-models-1280')
    if mutation == 'review_only_unrelated':
        result['screenshotHashes'] = {'unrelated.png': digest(b'unrelated')}
        assessment['reviewed_screenshots'] = dict(result['screenshotHashes'])
    elif mutation == 'row_unreviewed':
        row['screenshot'] = 'unreviewed.png'
        blobs['unreviewed.png'] = blobs['dark-models-1280.png']
    elif mutation == 'row_reuses_other':
        row['screenshot'] = 'light-models-1280.png'
    elif mutation == 'hash_substitution':
        result['screenshotHashes'][row['screenshot']] = digest(b'changed')
        assessment['reviewed_screenshots'] = dict(result['screenshotHashes'])
    else:
        blobs['extra-unreviewed.png'] = blobs[row['screenshot']]
    with pytest.raises(Blocked, match='screenshot'):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


@pytest.mark.parametrize('scenario', ['dark-models-1280', 'dark-aliases-320', 'dark-worker-320',
                                    'dark-autopilot-editor-320', 'dark-conductor-320', 'dark-cli-320',
                                    'dark-prompts-320', 'dark-verify-320', 'mobile-drawer-open'])
def test_certificate_requires_actual_intended_editor_and_view(scenario):
    result, assessment, blobs = valid_certification()
    next(row for row in result['evidence'] if row['name'] == scenario)['url'] = '/models?view=settings'
    with pytest.raises(Blocked, match='route mismatch'):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


@pytest.mark.parametrize('mutation', ['theme', 'width', 'dpr'])
def test_certificate_drawer_has_exact_dark_mobile_context(mutation):
    result, assessment, blobs = valid_certification()
    row = next(row for row in result['evidence'] if row['name'] == 'mobile-drawer-open')
    if mutation == 'theme':
        row['theme'] = 'light'
    elif mutation == 'width':
        row['viewport']['width'] = 400
    else:
        row['viewport']['dpr'] = 2
    with pytest.raises(Blocked):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


@pytest.mark.parametrize('mutation', ['row_dpr', 'row_width_and_png', 'different_valid_ratio_baseline'])
def test_certificate_native_zoom_is_bound_to_row_and_real_1280_baseline(mutation):
    import struct
    result, assessment, blobs = valid_certification()
    row = next(row for row in result['evidence'] if row['name'] == 'dark-models-zoom200')
    if mutation == 'row_dpr':
        row['viewport']['dpr'] = 1
    elif mutation == 'row_width_and_png':
        row['viewport'].update(width=1280, dpr=1)
        row['geometry']['viewport'] = 1280
        row['geometry']['scrollWidth'] = 1280
        row['screenshotDimensions']['width'] = 1280
        blobs[row['screenshot']] = b'\x89PNG\r\n\x1a\n' + b'\0' * 8 + struct.pack('>II', 1280, 1000)
        result['screenshotHashes'][row['screenshot']] = digest(blobs[row['screenshot']])
        assessment['reviewed_screenshots'] = dict(result['screenshotHashes'])
    else:
        row['zoom']['before'].update(width=1000, outerWidth=1000)
        row['zoom']['after'].update(width=500, outerWidth=1000)
    with pytest.raises(Blocked):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


@pytest.mark.parametrize('mutation', ['missing', 'nan', 'inf', 'negative', 'outside', 'zero_area', 'other_viewport', 'missing_rects', 'offscreen_rect'])
def test_certificate_keyboard_requires_finite_bound_contained_rectangles(mutation):
    result, assessment, blobs = valid_certification()
    row = next(row for row in result['evidence'] if row['name'] == 'dark-models-1280')
    item = row['keyboard'][0]
    if mutation == 'missing':
        del item['left']
    elif mutation == 'nan':
        item['left'] = float('nan')
    elif mutation == 'inf':
        item['bottom'] = float('inf')
    elif mutation == 'negative':
        item['width'] = -1280
    elif mutation == 'outside':
        item['bottom'] = 9999
    elif mutation == 'zero_area':
        item['right'] = item['left']
    elif mutation == 'other_viewport':
        item['width'] = 320
    elif mutation == 'missing_rects':
        del item['rects']
    else:
        item['rects'][0]['y'] = 9999
    with pytest.raises(Blocked, match='bounds|rect'):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


def _with_extras(result, assessment, blobs, themes=('dark', 'light')):
    import copy
    base = {row['name']: row for row in result['evidence']}
    for theme in themes:
        for slug, url in (('models-aliasform', '/models?editor=routes'), ('autopilot-expanded', '/autopilot?view=settings')):
            for suffix in ('1280', '320', 'zoom200'):
                template = base[f'{theme}-{"models" if slug.startswith("models") else "autopilot"}-{suffix}']
                name = f'{theme}-{slug}-{suffix}'
                row = copy.deepcopy(template)
                if slug == 'models-aliasform':
                    url = '/models?editor=routes&route=%5B%22gateway-b%22%2C%22shared%22%5D'
                row.update(name=name, url=url, screenshot=name + '.png')
                result['evidence'].append(row)
                blobs[name + '.png'] = blobs[template['screenshot']] + bytes([len(blobs)])
                digest_value = digest(blobs[name + '.png'])
                result['screenshotHashes'][name + '.png'] = assessment['reviewed_screenshots'][name + '.png'] = digest_value
                result['screenshots'].append(name + '.png')
                result['checks'].extend({'pass': True, 'requirement': name + ': ' + suffix_text} for suffix_text in (
                    'no page-wide horizontal overflow', 'all rendered nodes horizontally contained',
                    'visible controls not occluded', 'measured text AA contrast',
                    'rendered text paint supported by measurement', 'keyboard traversal preserves route',
                    'actual App remains rendered before screenshot'))


def test_complete_extra_contextual_scenarios_are_accepted():
    result, assessment, blobs = valid_certification()
    _with_extras(result, assessment, blobs)
    browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


def test_partial_or_misrouted_extra_scenarios_are_rejected():
    result, assessment, blobs = valid_certification()
    _with_extras(result, assessment, blobs, themes=('dark',))
    with pytest.raises(Blocked):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)
    result, assessment, blobs = valid_certification()
    _with_extras(result, assessment, blobs)
    next(row for row in result['evidence'] if row['name'] == 'dark-models-aliasform-320')['url'] = '/models?editor=routes'
    with pytest.raises(Blocked):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


def test_full_page_screenshot_may_exclude_classic_scrollbar_but_not_arbitrary_width():
    import struct
    result, assessment, blobs = valid_certification()
    row = next(row for row in result['evidence'] if row['name'] == 'dark-models-1280')
    row['geometry'].update(viewport=1270, scrollWidth=1270)
    row['screenshotDimensions']['width'] = 1270
    blobs[row['screenshot']] = blobs[row['screenshot']][:16] + struct.pack('>II', 1270, 1000)
    result['screenshotHashes'][row['screenshot']] = assessment['reviewed_screenshots'][row['screenshot']] = digest(blobs[row['screenshot']])
    browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)
    row['screenshotDimensions']['width'] = 1100
    blobs[row['screenshot']] = blobs[row['screenshot']][:16] + struct.pack('>II', 1100, 1000)
    result['screenshotHashes'][row['screenshot']] = assessment['reviewed_screenshots'][row['screenshot']] = digest(blobs[row['screenshot']])
    with pytest.raises(Blocked):
        browser._certify(SimpleNamespace(Blocked=Blocked, digest=digest), result, assessment, blobs)


def test_measured_evidence_needs_no_screenshot_review_but_never_claims_one():
    result, assessment, blobs = valid_certification()
    measured = {'status': 'measured', 'summary': 'Automatic measurements only'}
    browser.certify_measured(SimpleNamespace(Blocked=Blocked, digest=digest), result, measured, blobs)
    with pytest.raises(Blocked):
        browser.certify_measured(SimpleNamespace(Blocked=Blocked, digest=digest), result,
                                 {**measured, 'reviewed_screenshots': assessment['reviewed_screenshots']}, blobs)
    with pytest.raises(Blocked):
        browser.certify_measured(SimpleNamespace(Blocked=Blocked, digest=digest), result,
                                 {'status': 'passed', 'summary': 'x'}, blobs)
    result['failures'] = [{'requirement': 'contrast'}]
    with pytest.raises(Blocked):
        browser.certify_measured(SimpleNamespace(Blocked=Blocked, digest=digest), result, measured, blobs)


def test_stale_candidate_triggers_automatic_proof_only_for_production_authority(setup, monkeypatch):
    s = setup
    s.obj.state['after'] = {**s.obj.state['after'], 'new.tsx': {'sha256': '0' * 64, 'executable': False}}
    (s.candidate / 'new.tsx').write_text('changed candidate')
    s.obj.state['after'] = inventory(s.candidate)
    calls = []
    monkeypatch.setattr(browser, '_auto_publish', lambda *args: calls.append(args) or False)
    assert attach(s) is False
    assert calls == []
    monkeypatch.setattr(browser, 'AUTHORITY', s.authority)
    assert attach(s) is False
    assert len(calls) == 1
