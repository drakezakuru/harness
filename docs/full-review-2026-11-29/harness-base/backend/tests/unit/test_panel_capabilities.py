"""Offline capability declaration, mounts, exports, evidence and schema subprocess."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[3] / 'deploy/dev-swarm/panel_capabilities.py'
spec = importlib.util.spec_from_file_location('panel_capabilities_tests', MODULE)
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


def stage():
    return dict(id='03-inbox-api', scopes=['backend/swarmdeck/wire/inbox.py',
                'panel/scripts/gen-inbox-types.mjs'], tests=[
                dict(mode='panel', required_paths=['panel/src/inboxApi.test.ts']),
                dict(mode='backend-unit', tests=['backend/tests/unit/test_inbox_contract.py']),
                dict(mode='pg', tests=['backend/tests/integration/test_inbox_pg.py'])])


def test_declaration_is_exact_stage_gate_selectors_not_commands():
    d = c.declaration(stage())
    assert d['tests'] == {'backend-unit': ['backend/tests/unit/test_inbox_contract.py'],
                          'pg': ['backend/tests/integration/test_inbox_pg.py']}
    assert d['inbox_schema'] is True
    assert d['schema_command'].endswith('panel_capabilities.py schema')
    assert d['verification_owner'] == 'controller pretest and final gates'
    assert d['panel_commands']['test'] == ('cd /workspace/panel && '
                                           './node_modules/.bin/vitest run --maxWorkers=1')
    assert '/closure/' not in d['panel_commands']['test']
    assert c.declaration(dict(id='ui', scopes=[], tests=[dict(mode='panel')]))['tests'] == {}
    assert c.declaration(dict(id='ui', scopes=[], tests=[]))['inbox_schema'] is False


def test_selector_duplicates_deduplicated():
    s = stage()
    s['tests'].append(s['tests'][1])
    assert c.declaration(s)['tests']['backend-unit'] == s['tests'][1]['tests']


def test_readonly_mounts_and_python_environment():
    props = c.readonly_properties('/run/private/control', '/run/private/backend-gates')
    assert len(props) == 5 and all(p.startswith('BindReadOnlyPaths=') for p in props)
    assert props[-1].endswith('/auto_replan.py:/control/auto_replan.py')
    assert c.PYTHON_ROOT in props[0] and c.PYTHON_STDLIB in props[0]
    assert '/run/private/backend-gates:/control/backend-gates' in props[1]
    assert c.environment() == ['PYTHON=' + c.PYTHON, 'PY=' + c.PYTHON]


def test_worker_identity_is_unprivileged(monkeypatch):
    monkeypatch.setattr(c.os, 'getuid', lambda: 0)
    with pytest.raises(RuntimeError, match='unprivileged'):
        c.offline_unprivileged()


def test_worker_requires_private_network(monkeypatch):
    monkeypatch.setattr(c.os, 'getuid', lambda: 65534)
    monkeypatch.setattr(c.Path, 'read_text', lambda _: 'header\nheader\n eth0: 1 2 3\n')
    with pytest.raises(RuntimeError, match='private network'):
        c.offline_unprivileged()
    monkeypatch.setattr(c.Path, 'read_text', lambda _: 'header\nheader\n lo: 1 2 3\n')
    c.offline_unprivileged()


class Exporter:
    """Small deterministic inventory adapter; trusted exporter is controller-owned."""
    @staticmethod
    def inventory(root, skip_git=False):
        result = {}
        for path in root.rglob('*'):
            rel = path.relative_to(root)
            if skip_git and any(p in ('.git', 'node_modules') for p in rel.parts):
                continue
            if path.is_file():
                result[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    @staticmethod
    def copy_manifest(source, target, manifest):
        target.mkdir()
        for rel in manifest:
            path = target/rel
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source/rel, path)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    source, output = tmp_path/'workspace', tmp_path/'output'
    for p in (source/'backend/swarmdeck/wire', source/'.git',
              source/'panel/node_modules', output):
        p.mkdir(parents=True)
    (source/'backend/swarmdeck/__init__.py').write_text('')
    (source/'backend/swarmdeck/wire/__init__.py').write_text('')
    (source/'backend/swarmdeck/wire/inbox.py').write_text('''class InboxPage:
    @staticmethod
    def model_json_schema(mode):
        assert mode == 'serialization'
        return {"type": "object", "properties": {"total": {"type": "integer"}}}
''')
    (source/'.git/marker').write_text('metadata')
    (source/'panel/node_modules/marker').write_text('dependency')
    manifest = tmp_path/'capabilities.json'
    manifest.write_text(json.dumps(c.declaration(stage())))
    monkeypatch.setattr(c, 'offline_unprivileged', lambda: None)
    original = c.load_module
    monkeypatch.setattr(c, 'load_module', lambda name, path:
                        Exporter if path.name == 'verified_supervisor.py' else original(name, path))
    return dict(manifest=manifest, source=source, output=output, control=tmp_path/'control')


def test_exact_declared_gate_gets_clean_copy_and_keeps_failure(workspace, monkeypatch):
    seen = {}
    def gate_main(argv):
        seen['argv'] = argv
        source = Path(argv[argv.index('--source')+1])
        assert not (source/'.git').exists()
        assert not (source/'panel/node_modules').exists()
        output = Path(argv[argv.index('--output')+1])
        output.write_text(json.dumps(dict(mode='pg', success=False, returncode=1,
                                         error='real test failed')))
        return 1
    load = c.load_module
    monkeypatch.setattr(c, 'load_module', lambda name, path:
                        SimpleNamespace(main=gate_main) if path.name == 'gate.py' else load(name, path))
    result = c.execute('pg', **workspace)
    assert seen['argv'][seen['argv'].index('--tests')+1] == 'backend/tests/integration/test_inbox_pg.py'
    assert result['success'] is False and result['returncode'] == 1
    assert result['builder_source_unchanged'] and result['exported_source_unchanged']
    assert result['authoritative'] is False
    assert (workspace['source']/'.git/marker').read_text() == 'metadata'


def test_schema_runs_actual_subprocess_and_records_artifact(workspace, monkeypatch):
    monkeypatch.setattr(c, 'PYTHON', sys.executable)
    config = json.loads(workspace['manifest'].read_text())
    config['python'] = sys.executable
    workspace['manifest'].write_text(json.dumps(config))
    monkeypatch.setenv('PGHOST', '/live-db')
    monkeypatch.setenv('PYTHONHOME', '/invalid')
    result = c.execute('schema', **workspace)
    artifact = Path(result['artifact'])
    assert json.loads(artifact.read_text()) == {'type': 'object', 'properties': {'total': {'type': 'integer'}}}
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == result['artifact_sha256']
    assert result['success'] and result['builder_source_unchanged']
    assert result['exported_source_unchanged'] and not result['authoritative']
    assert 'PGHOST' not in c.command_env(artifact.parent, workspace['source'])
    assert 'PYTHONHOME' not in c.command_env(artifact.parent, workspace['source'])


@pytest.mark.parametrize('action', ['pg', 'backend-unit', 'schema'])
def test_undeclared_capabilities_fail_before_export(workspace, action):
    workspace['manifest'].write_text(json.dumps(dict(schema_version=1, python=c.PYTHON,
                                                   tests={}, inbox_schema=False)))
    with pytest.raises(RuntimeError, match='capability'):
        c.execute(action, **workspace)
    assert list(workspace['output'].iterdir()) == []


def test_source_mutation_cannot_report_success(workspace, monkeypatch):
    def gate_main(argv):
        source = Path(argv[argv.index('--source')+1])
        (source/'backend/swarmdeck/wire/inbox.py').write_text('mutated')
        Path(argv[argv.index('--output')+1]).write_text(json.dumps(
            dict(mode='backend-unit', success=True, returncode=0)))
        return 0
    load = c.load_module
    monkeypatch.setattr(c, 'load_module', lambda name, path:
                        SimpleNamespace(main=gate_main) if path.name == 'gate.py' else load(name, path))
    result = c.execute('backend-unit', **workspace)
    assert result['success'] is False and result['returncode'] == 1
    assert result['builder_source_unchanged'] and not result['exported_source_unchanged']


def test_load_module_from_readonly_controller_artifact(tmp_path):
    module = tmp_path/'trusted.py'
    module.write_text('value = 42\n')
    assert c.load_module('panel_capability_fixture', module).value == 42
