"""Offline reviewer-only loop regressions; no services/models/databases."""
import copy
import hashlib
import importlib.util
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[3] / 'deploy/dev-swarm/reviewer_contract.py'
spec = importlib.util.spec_from_file_location('tested_reviewer_contract', MODULE)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class Blocked(Exception):
    pass


class Rejected(Exception):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True).encode()


def safe_abs(path, trusted=False):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts or any(x.is_symlink() for x in (path, *path.parents)):
        raise Blocked('unsafe path')
    return path


def read_regular(path, limit=2 * 1024**2):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise Blocked('unsafe bytes')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Blocked('too large')
        return data


def inventory(path):
    return {str(p.relative_to(path)): digest(p.read_bytes()) for p in path.rglob('*') if p.is_file()}


V = SimpleNamespace(Blocked=Blocked, Rejected=Rejected, digest=digest, encoded=encoded,
                    safe_abs=safe_abs, read_regular=read_regular, inventory=inventory,
                    ownership=lambda *a, **k: None)


@pytest.fixture
def controller(tmp_path):
    attempt = tmp_path / 'attempts/01-15'
    candidate = attempt / 'candidate'
    candidate.mkdir(parents=True)
    (candidate / 'leaf.ts').write_text('unchanged candidate')
    inputs = attempt / 'input'
    inputs.mkdir()
    builder = attempt / 'run-builder/output'
    builder.mkdir(parents=True)
    report = b'# Integration recipe\nactual handoff\n'
    (builder / 'REPORT.md').write_bytes(report)
    pretest = attempt / 'run-pretest/output'
    pretest.mkdir(parents=True)
    result = b'{"success":true,"visual_verified":false}'
    (pretest / 'result.json').write_bytes(result)
    (inputs / 'test-0.json').write_bytes(b'{"gate":"passed"}')
    (inputs / 'test-0.log').write_bytes(b'passed')

    class Controller(m.ReviewerOnlyMixin):
        reviewer_trusted = V

        def __init__(self):
            self.state = dict(stage=1, attempt=15, phase='reviewer', active=None,
                              attempt_dir=str(attempt), after=inventory(candidate),
                              accepted='accepted-base', manifest={'base': 'hash'},
                              deadline=12345, agents=42, model_sessions=42,
                              results=[dict(kind='builder', exit_code=0, output=str(builder), markdown_sha256=digest(report)),
                                       dict(kind='pretest:0', exit_code=0, output=str(pretest), helper_result_sha256=digest(result))])
            self.events = []
            self.responses = []
            self.calls = 0
            self.resource_checks = 0
            self.crash_on_retry = False

        def save(self):
            (attempt / 'saved-state.json').write_text(json.dumps(self.state))
            if self.crash_on_retry and self.state.get('reviewer_only', {}).get('retries') == 1 and self.state.get('active') is None:
                self.crash_on_retry = False
                raise InterruptedError('simulated controller crash after retry reservation')

        def event(self, kind, **fields):
            self.events.append((kind, fields))

        def execute(self, stage, kind):
            assert kind == 'reviewer'
            if self.state.get('active'):
                return self.state['active']
            assert (inputs / 'builder-REPORT.md').read_bytes() == report
            self.resource_checks += 1
            self.state['agents'] += 1
            self.state['model_sessions'] += 1
            self.calls += 1
            out = attempt / f'run-review-{self.calls}/output'
            out.mkdir(parents=True)
            response = self.responses.pop(0)
            if callable(response):
                response(out)
            elif isinstance(response, bytes):
                (out / 'review.json').write_bytes(response)
            elif response is not None:
                (out / 'review.json').write_text(json.dumps(response))
            result = dict(kind='reviewer', exit_code=0, unit=f'reviewer-{self.calls}', output=str(out))
            self.state['active'] = result
            return result

        def finish_operation(self, phase, result):
            self.state['results'].append(result)
            self.state.update(active=None, phase=phase)

    return Controller()


PASS = dict(verdict='pass', issues=[], summary='Independently checked')
BAD = dict(verdict='changes_required', issues=[{'id': 'R1'}], summary='Concrete finding')
STAGE = dict(id='aux-money', tests=[dict(mode='panel')])


@pytest.mark.parametrize('value,diagnostic', [
    ([], 'expected object'), ({}, 'verdict:'),
    ({**PASS, 'issues': {}}, 'issues:'), ({**BAD}, 'issues[0]'),
    ({**PASS, 'issues': ['']}, 'nonempty string'), ({**PASS, 'summary': []}, 'summary:'),
    ({**PASS, 'out_of_scope': [{}]}, 'out_of_scope:')])
def test_schema_diagnostics(value, diagnostic):
    with pytest.raises(m.ReviewFormatError, match=__import__('re').escape(diagnostic)):
        m.validate_review(value)


@pytest.mark.parametrize('bad', [BAD, b'{broken', b'{"verdict":"pass","verdict":"pass"}', None,
                               b'[' * 1500 + b']' * 1500, b'{"n":' + b'9' * 5000 + b'}'])
def test_format_retries_only_reviewer_same_candidate_pretest(controller, bad):
    before = copy.deepcopy(controller.state)
    controller.responses = [bad, PASS]
    controller.reviewer(STAGE)
    assert controller.calls == 2
    assert controller.state['phase'] == 'test:0'
    assert controller.state['results'][:2] == before['results']
    for field in ('attempt', 'stage', 'after', 'accepted', 'manifest', 'deadline'):
        assert controller.state[field] == before[field]
    assert controller.state['agents'] == before['agents'] + 2
    assert controller.state['model_sessions'] == before['model_sessions'] + 2
    assert controller.resource_checks == 2
    assert controller.state['reviewer_only']['retries'] == 1
    assert controller.state['reviewer_only']['failures'][0]['operation']['exit_code'] == 0


@pytest.mark.parametrize('bad', [BAD, b'[' * 1500 + b']' * 1500])
def test_exhaustion_blocks_never_builder(controller, bad):
    controller.responses = [bad, bad, bad]
    with pytest.raises(Blocked, match='reviewer-only retries exhausted'):
        controller.reviewer(STAGE)
    assert controller.calls == 3
    assert controller.state['phase'] == 'reviewer'
    assert len(controller.state['results']) == 2
    assert controller.state['attempt'] == 15


@pytest.mark.parametrize('superseded', [False, True])
def test_valid_changes_required_not_autoaccepted(controller, superseded):
    controller.state['reviewer_prompt_superseded'] = superseded
    controller.responses = [dict(verdict='changes_required', issues=['leaf.ts:1 — fix empty status filter and test selection'], summary='Defect')]
    with pytest.raises(Rejected, match='review changes required:'):
        controller.reviewer(STAGE)
    assert controller.calls == 1
    assert controller.state['phase'] == 'reviewer'


def test_explicit_blocked_is_not_retry(controller):
    controller.responses = [dict(verdict='blocked', issues=[], summary='Prerequisite unavailable')]
    with pytest.raises(Blocked, match='reviewer explicitly blocked'):
        controller.reviewer(STAGE)
    assert controller.calls == 1


@pytest.mark.parametrize('superseded', [False, True])
@pytest.mark.parametrize('unsafe', ['symlink', 'hardlink', 'oversize'])
def test_unsafe_review_blocks_without_retry(controller, unsafe, superseded):
    controller.state['reviewer_prompt_superseded'] = superseded
    def response(out):
        target = out / 'review.json'
        if unsafe == 'oversize':
            target.write_bytes(b'x' * (m.MAX_REPORT_BYTES + 1))
        else:
            source = out / 'other'
            source.write_text(json.dumps(PASS))
            target.symlink_to(source) if unsafe == 'symlink' else os.link(source, target)
    controller.responses = [response]
    with pytest.raises(Blocked):
        controller.reviewer(STAGE)
    assert controller.calls == 1


@pytest.mark.parametrize('fault', ['symlink', 'hardlink', 'oversize', 'tamper', 'outside'])
def test_builder_markdown_checks_actual_bytes(controller, tmp_path, fault):
    op = controller.state['results'][0]
    path = Path(op['output']) / 'REPORT.md'
    if fault == 'symlink':
        path.unlink()
        path.symlink_to(tmp_path / 'elsewhere')
    elif fault == 'hardlink':
        os.link(path, path.parent / 'duplicate')
    elif fault == 'oversize':
        path.write_bytes(b'x' * (m.MAX_REPORT_BYTES + 1))
    elif fault == 'tamper':
        path.write_text('changed after builder completion')
    else:
        op['output'] = str(tmp_path / 'outside')
    with pytest.raises((Blocked, FileNotFoundError)):
        m.attach_builder_markdown(controller, V)


def test_conflicting_existing_markdown_blocks(controller):
    folder = Path(controller.state['attempt_dir']) / 'input'
    (folder / 'builder-REPORT.md').write_text('not builder bytes')
    with pytest.raises(Blocked, match='conflicting'):
        m.attach_builder_markdown(controller, V)


@pytest.mark.parametrize('fault', ['candidate', 'pretest', 'input-json', 'input-log'])
def test_same_attempt_evidence_mutation_blocks(controller, fault):
    guard = m.candidate_guard(controller, STAGE, V)
    controller.state['reviewer_only'] = dict(guard=guard, retries=1, failures=[])
    if fault == 'candidate':
        (Path(controller.state['attempt_dir']) / 'candidate/leaf.ts').write_text('mutated')
    elif fault == 'pretest':
        (Path(controller.state['results'][1]['output']) / 'result.json').write_text('{}')
    else:
        suffix = 'json' if fault == 'input-json' else 'log'
        (Path(controller.state['attempt_dir']) / 'input' / ('test-0.' + suffix)).write_text('drift')
    with pytest.raises(Blocked):
        controller.reviewer(STAGE)
    assert controller.calls == 0


@pytest.mark.parametrize('superseded', [False, True])
@pytest.mark.parametrize('blocked', [dict(verdict='blocked', issues=[], summary=None),
                                   dict(blocked=True), dict(status='blocked')])
def test_explicit_block_precedes_schema_and_superseded(controller, superseded, blocked):
    controller.state['reviewer_prompt_superseded'] = superseded
    controller.responses = [blocked]
    with pytest.raises(Blocked, match='reviewer explicitly blocked'):
        controller.reviewer(STAGE)
    assert controller.calls == 1
    assert controller.state['reviewer_only']['retries'] == 0
    assert len(controller.state['results']) == 2


def test_retry_reservation_survives_restart(controller):
    controller.responses = [BAD, BAD, BAD]
    controller.crash_on_retry = True
    with pytest.raises(InterruptedError):
        controller.reviewer(STAGE)
    path = Path(controller.state['attempt_dir']) / 'saved-state.json'
    controller.state = json.loads(path.read_text())
    assert controller.state['reviewer_only']['retries'] == 1
    assert controller.calls == 1
    with pytest.raises(Blocked, match='reviewer-only retries exhausted'):
        controller.reviewer(STAGE)
    assert controller.calls == 3
    assert controller.state['reviewer_only']['retries'] == 2
    # Replaying the terminal exhausted reviewer must not launch a fourth unit.
    controller.state = json.loads(path.read_text())
    with pytest.raises(Blocked, match='reviewer-only retries exhausted'):
        controller.reviewer(STAGE)
    assert controller.calls == 3


@pytest.mark.parametrize('review', [dict(verdict='changes_required', issues=[], summary='No detail'),
                                   dict(verdict='pass', issues=['leaf.ts:1 defect'], summary='Contradiction')])
def test_no_acceptance_for_inconsistent_verdict(controller, review):
    controller.responses = [review]
    with pytest.raises(Rejected):
        controller.reviewer(STAGE)
    assert controller.state['phase'] == 'reviewer'


@pytest.mark.parametrize('fault', ['symlink', 'oversize'])
def test_existing_forwarded_markdown_unsafe_blocks(controller, fault):
    path = Path(controller.state['attempt_dir']) / 'input/builder-REPORT.md'
    if fault == 'symlink':
        path.symlink_to(Path(controller.state['results'][0]['output']) / 'REPORT.md')
    else:
        path.write_bytes(b'x' * (m.MAX_REPORT_BYTES + 1))
    with pytest.raises(Blocked):
        m.attach_builder_markdown(controller, V)


def test_operator_superseded_prompt_retries_same_candidate(controller):
    controller.state['reviewer_prompt_superseded'] = True
    controller.responses = [PASS, PASS]
    controller.reviewer(STAGE)
    assert controller.calls == 2
    assert not controller.state.get('reviewer_prompt_superseded')
