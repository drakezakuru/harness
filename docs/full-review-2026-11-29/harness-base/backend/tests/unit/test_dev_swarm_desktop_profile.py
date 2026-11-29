"""Owner profile snapshots change only future trusted desktop launches (stdlib)."""
import ast
import copy
import hashlib
import importlib.util
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
FROZEN_STAGE = ROOT / 'backend/tests/fixtures/desktop_profile_runtime'
STAGE = Path(os.environ.get('SWARM_DESKTOP_PROFILE_STAGE', str(FROZEN_STAGE)))
_BUNDLED_STAGE = 'SWARM_DESKTOP_PROFILE_STAGE' not in os.environ


def _stage_source_path(stage: Path, relative: str, *, bundled: bool = False) -> Path:
    return stage / f'{relative}.txt' if bundled else stage / relative


def _stage_source(relative: str) -> str:
    return _stage_source_path(STAGE, relative, bundled=_BUNDLED_STAGE).read_text()


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


store = load(ROOT / 'backend/swarmdeck/services/desktop_resource_profile.py', 'owner_profile_test')
profile = load(ROOT / 'deploy/dev-swarm/desktop_profile_template.py', 'profile_contract_test')
resources = load(ROOT / 'deploy/dev-swarm/desktop_resources.py', 'profile_resources_test')


def test_frozen_stage_inputs_match_provenance_manifest():
    manifest = json.loads((FROZEN_STAGE / 'manifest.json').read_text())
    for relative, expected in manifest['files'].items():
        assert expected['fixture_path'] == f'{relative}.txt'
        fixture_path = FROZEN_STAGE / expected['fixture_path']
        assert hashlib.sha256(fixture_path.read_bytes()).hexdigest() == expected['fixture_sha256']
        assert expected['source_sha256'] == expected['fixture_sha256']


def test_stage_source_path_uses_data_copy_only_for_bundled_fixture(tmp_path):
    bundled_path = _stage_source_path(FROZEN_STAGE, 'install.py', bundled=True)
    assert bundled_path == FROZEN_STAGE / 'install.py.txt'

    external_path = tmp_path / 'install.py'
    external_path.write_text('external historical source', encoding='utf-8')
    Path(f'{external_path}.txt').write_text('not the external source', encoding='utf-8')
    assert _stage_source_path(tmp_path, 'install.py', bundled=True).read_text() == 'not the external source'
    assert (
        _stage_source_path(tmp_path, 'install.py').read_text(encoding='utf-8')
        == 'external historical source'
    )


def snapshot(revision='1', **limits):
    return dict(schema_version='0.2', revision=revision,
                limits=dict(store.DEFAULT_LIMITS, **limits), updated_at=None)


@pytest.mark.parametrize('key,value', [('tasks_max', True), ('tasks_max', '256'),
    ('tasks_max', 31), ('tasks_max', 1025), ('memory_max_mib', 511),
    ('memory_max_mib', 6145), ('cpu_quota_percent', 24), ('cpu_quota_percent', 401),
    ('memory_max_mib', 3200.0)])
def test_strict_authoritative_validation(key, value):
    with pytest.raises(ValueError):
        profile.validate_snapshot(snapshot(**{key: value}), store)


def test_dynamic_properties_and_fixed_reserve():
    s = snapshot('4', tasks_max=400, memory_max_mib=4096, cpu_quota_percent=225)
    assert resources.profile(agent=False, mode='desktop', snapshot=s) == [
        'MemoryMax=4096M', 'MemorySwapMax=0', 'CPUQuota=225%', 'TasksMax=400',
        'ExecStopPost=/usr/bin/sleep 3']
    assert resources.admitted((4096 + 512) * resources.MIB, snapshot=s)
    assert not resources.admitted((4096 + 512) * resources.MIB - 1, snapshot=s)
    assert not resources.admitted(True, snapshot=s)
    for agent, mode in ((True, 'desktop'), (False, 'pg'), (False, 'panel')):
        assert resources.profile(agent=agent, mode=mode, snapshot=s) == resources.profile(agent=agent, mode=mode)


def state():
    return dict(stage=10, attempt=13, deadline=1000, agents=19, active=None)


def test_pending_survives_owner_update_and_restart_without_read():
    st = state()
    first = snapshot()
    pending = profile.bind_pending(st, 'test:6', store_module=store, now=100, reader=lambda: first)
    assert pending['admission_until'] == 160 and st['active'] is None and st['agents'] == 19
    first['limits']['tasks_max'] = 999  # No mutable alias to the store response.
    reloaded = json.loads(json.dumps(st))
    def never_read():
        raise AssertionError('pending intent must not read latest profile')
    same = profile.bind_pending(reloaded, 'test:6', store_module=store, now=150, reader=never_read)
    assert same == pending and same['profile']['limits']['tasks_max'] == 256
    reloaded.pop('pending_desktop_launch')
    updated = profile.bind_pending(reloaded, 'test:6', store_module=store, now=150,
                                  reader=lambda: snapshot('2', tasks_max=512))
    assert updated['profile']['revision'] == '2'
    assert updated['profile']['limits']['tasks_max'] == 512


def test_pending_not_rebound_to_different_phase():
    st = state()
    profile.bind_pending(st, 'test:6', store_module=store, now=100, reader=snapshot)
    with pytest.raises(ValueError, match='identity'):
        profile.bind_pending(st, 'test:7', store_module=store, now=101, reader=snapshot)


def test_root_reads_with_trusted_account_uid_and_fixed_path(monkeypatch):
    calls = []
    class Store:
        def __init__(self, **kw):
            calls.append(kw)
        def read(self):
            return snapshot()
    monkeypatch.setattr(profile.pwd, 'getpwnam', lambda user: SimpleNamespace(pw_uid=1234) if user == 'swarmdeck' else None)
    monkeypatch.setattr(store, 'DesktopResourceProfileStore', Store)
    assert profile.read_profile(store) == snapshot()
    assert calls == [dict(path=profile.PROFILE_PATH, owner_uid=1234)]


def real_store(tmp_path):
    # Run pytest --basetemp on the managed disk path, not the world-writable /tmp.
    directory = tmp_path / 'authority'
    directory.mkdir(mode=0o700)
    return store.DesktopResourceProfileStore(directory / 'profile.json', owner_uid=os.geteuid())


def test_real_store_update_and_missing_corrupt_fail_closed(tmp_path):
    authority = real_store(tmp_path)
    with pytest.raises(store.ProfileUnavailable):
        authority.read()
    authority.provision()
    st = state()
    one = profile.bind_pending(st, 'test:6', store_module=store, now=100, reader=authority.read)
    two = authority.update(expected_revision='1', command_id=str(uuid.uuid4()), actor=str(uuid.uuid4()),
                           limits=dict(store.DEFAULT_LIMITS, tasks_max=384))
    assert two['revision'] == '2'
    assert profile.bind_pending(st, 'test:6', store_module=store, now=101, reader=authority.read) == one
    assert profile.bind_pending(state(), 'test:6', store_module=store, now=101,
                                reader=authority.read)['profile'] == two
    authority.path.write_text('{malformed')
    with pytest.raises(store.ProfileUnavailable):
        profile.bind_pending(state(), 'test:6', store_module=store, now=101, reader=authority.read)
    authority.path.unlink()
    with pytest.raises(store.ProfileUnavailable):
        authority.read()


class Pause(BaseException):
    pass


def runtime(tmp_path, monkeypatch):
    tree = ast.parse(_stage_source('staged/supervisor.py'))
    nodes = [n for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))
             and n.name in ('Supervisor', 'sandbox_command', 'desktop_test')]
    ns = dict(Path=Path, pwd=profile.pwd, time=SimpleNamespace(time=lambda: 100, sleep=lambda _: None),
        uuid=uuid, os=os, subprocess=SimpleNamespace(TimeoutExpired=TimeoutError),
        desktop_resources=resources, desktop_profile=profile, desktop_resource_profile=store,
        Blocked=RuntimeError, Rejected=AssertionError, SHARED_PY='/usr/bin/python3',
        DESKTOP_ELECTRON_DIST='/opt/swarmdeck-desktop-runtime/electron45linuxx64',
        safe_abs=lambda path, **kw: path, ownership=lambda *a, **k: None,
        copy_manifest=lambda source, target, manifest: target.mkdir(),
        digest=lambda data: hashlib.sha256(data).hexdigest(),
        encoded=lambda obj: json.dumps(obj, sort_keys=True).encode(),
        read_regular=lambda path, *a: Path(path).read_bytes())
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'staged-supervisor', 'exec'), ns)
    s = ns['Supervisor'].__new__(ns['Supervisor'])
    s.root = tmp_path
    s.uid, s.gid = os.geteuid(), os.getegid()
    s.c = {}
    attempt = tmp_path / 'attempt'
    attempt.mkdir()
    s.state = dict(state(), attempt_dir=str(attempt), after={})
    s.check_quota = lambda **kw: None
    s.saved = []
    s.save = lambda: s.saved.append(copy.deepcopy(s.state))
    s.event = lambda *a, **k: None
    launched = []
    def launch(argv):
        launched.append(argv)
        raise Pause()
    s.driver = SimpleNamespace(launch=launch)
    ns['resource_gate'] = lambda *a: dict(mem_available_bytes=8192 * resources.MIB)
    monkeypatch.setattr(profile, 'read_profile', lambda _: snapshot())
    return s, ns, launched


def test_execute_durable_snapshot_before_admission_then_same_launch(tmp_path, monkeypatch):
    s, ns, launched = runtime(tmp_path, monkeypatch)
    def observed(*args):
        assert s.saved[-1]['pending_desktop_launch']['profile'] == snapshot()
        # Owner changed the store while admission was in progress.
        monkeypatch.setattr(profile, 'read_profile', lambda _: snapshot('2', tasks_max=512))
        return dict(mem_available_bytes=8192 * resources.MIB)
    ns['resource_gate'] = observed
    with pytest.raises(Pause):
        s.execute({}, 'test:6', dict(mode='desktop', command='true'))
    assert s.state['active']['desktop_profile'] == snapshot()
    assert 'pending_desktop_launch' not in s.state
    assert '--property=TasksMax=256' in launched[0]
    assert '--property=MemoryMax=3200M' in launched[0]
    assert '--property=CPUQuota=150%' in launched[0]
    assert s.state['agents'] == 19
    assert all('desktop_resource_profile.py' not in arg for arg in launched[0])


def test_admission_interruption_restart_keeps_snapshot_and_original_bound(tmp_path, monkeypatch):
    s, ns, launched = runtime(tmp_path, monkeypatch)
    ns['resource_gate'] = lambda *a: dict(mem_available_bytes=1024 * resources.MIB)
    ns['time'].sleep = lambda _: (_ for _ in ()).throw(Pause())
    with pytest.raises(Pause):
        s.execute({}, 'test:6', dict(mode='desktop', command='true'))
    assert not launched and s.state['active'] is None
    assert s.saved[-1]['pending_desktop_launch']['admission_until'] == 160
    s.state = json.loads(json.dumps(s.saved[-1]))
    monkeypatch.setattr(profile, 'read_profile', lambda _: (_ for _ in ()).throw(AssertionError('must not reread')))
    ns['resource_gate'] = lambda *a: dict(mem_available_bytes=8192 * resources.MIB)
    with pytest.raises(Pause):
        s.execute({}, 'test:6', dict(mode='desktop', command='true'))
    assert s.state['active']['desktop_profile'] == snapshot()


@pytest.mark.parametrize('legacy', [False, True])
def test_existing_active_resumes_without_reread_or_relaunch(tmp_path, monkeypatch, legacy):
    s, ns, launched = runtime(tmp_path, monkeypatch)
    logfile = tmp_path / 'log'
    logfile.write_text('completed actual frozen operation')
    active = dict(kind='test:6', test_mode='desktop', unit='harness-ap-frozen.service',
                  invocation='frozen', log=str(logfile), exit_code=0, command_sha256='original')
    if not legacy:
        active['desktop_profile'] = snapshot()
    s.state['active'] = active
    monkeypatch.setattr(profile, 'read_profile', lambda _: (_ for _ in ()).throw(AssertionError('must not read')))
    assert s.execute({}, 'test:6', dict(mode='desktop', command='true'))['command_sha256'] == 'original'
    assert s.state['active'] == active and not launched


def test_missing_profile_never_launches_or_allocates_intent(tmp_path, monkeypatch):
    s, ns, launched = runtime(tmp_path, monkeypatch)
    def unavailable(_):
        raise store.ProfileUnavailable()
    monkeypatch.setattr(profile, 'read_profile', unavailable)
    with pytest.raises(RuntimeError, match='no launch'):
        s.execute({}, 'test:6', dict(mode='desktop', command='true'))
    assert not launched and s.state['active'] is None and not list((tmp_path / 'attempt').iterdir())


@pytest.mark.parametrize('available', [8192, 1024])
def test_expired_pending_admission_recovery_uses_same_snapshot(tmp_path, monkeypatch, available):
    s, ns, launched = runtime(tmp_path, monkeypatch)
    pending = profile.bind_pending(s.state, 'test:6', store_module=store, now=1, reader=snapshot)
    ns['time'].time = lambda: 100  # Original admission_until=61 has expired.
    ns['resource_gate'] = lambda *a: dict(mem_available_bytes=available * resources.MIB)
    monkeypatch.setattr(profile, 'read_profile', lambda _: (_ for _ in ()).throw(AssertionError('no reread')))
    if available == 8192:
        with pytest.raises(Pause):
            s.execute({}, 'test:6', dict(mode='desktop', command='true'))
        assert s.state['active']['desktop_profile'] == pending['profile'] and launched
    else:
        with pytest.raises(RuntimeError, match='resource gate: desktop memory admission'):
            s.execute({}, 'test:6', dict(mode='desktop', command='true'))
        assert s.state['pending_desktop_launch'] == pending and not launched
        assert s.state['active'] is None and s.state['agents'] == 19


def installer_namespace():
    tree = ast.parse(_stage_source('install.py'))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ('planned_config', 'apply_validated')]
    ns = dict(Path=Path)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'installer', 'exec'), ns)
    return ns


def test_installer_canonical_pins_match_live_trusted_config_before_writes(tmp_path):
    source = _stage_source('staged/supervisor.py')
    node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == 'trusted_config')
    ns = dict(Path=Path, safe_abs=lambda *a, **k: None, validate_config=lambda c:c,
              load_json=lambda p:json.loads(ns['read_regular'](p)),
              digest=lambda b:hashlib.sha256(b).hexdigest(), read_regular=lambda p:Path(p).read_bytes())
    exec(compile(ast.Module(body=[node], type_ignores=[]), 'planned', 'exec'), ns)
    class Module:
        __file__ = str(tmp_path / 'staged/supervisor.py')
        read_regular = staticmethod(lambda p:Path(p).read_bytes())
        def trusted_config(self, path):
            ns['__file__'], ns['read_regular'] = self.__file__, self.read_regular
            return ns['trusted_config'](path)
    module = Module()
    control = tmp_path / 'control'
    control.mkdir()
    data = tmp_path / 'profile.json'
    data.write_text('owner revision 1')
    config = dict(manifest=str(control/'manifest.json'), test_helpers=[str(control/'test_gate.py')],
        opencode=str(control/'opencode'), stages=[dict(task_file=str(control/'task.txt'))],
        desktop_resource_profile_path=str(data))
    for name in ('manifest.json','test_gate.py','task.txt','auto_replan.py','gate_failure.py',
                 'desktop_resources.py','desktop_profile_template.py','desktop_resource_profile.py','gate_diagnostics.py'):
        (control/name).write_text('old-' + name)
    config_path = control/'config.json'
    config_path.write_text(json.dumps(config))
    updates = {control/'desktop_resources.py':(b'new resources',0o644)}
    before = {p:p.read_bytes() for p in control.iterdir()}
    planned = installer_namespace()['planned_config'](module, config_path, updates)
    assert {p:p.read_bytes() for p in control.iterdir()} == before
    assert str(control/'gate_diagnostics.py') in planned['input_sha256']
    assert str(data) not in planned['input_sha256']
    for path, (raw, _) in updates.items():
        path.write_bytes(raw)
    module.__file__ = str(control/'supervisor.py')
    assert module.trusted_config(config_path) == planned
    data.write_text('owner revision 2')
    assert module.trusted_config(config_path) == planned


def test_installer_postvalidation_failure_rolls_back_every_byte(tmp_path):
    bundle = load(ROOT/'deploy/dev-swarm/protected_amendment.py', 'profile_bundle_test')
    old = tmp_path/'supervisor.py'
    old.write_bytes(b'old supervisor')
    old.chmod(0o644)
    config = tmp_path/'config.json'
    config.write_bytes(b'old config')
    config.chmod(0o600)
    new = tmp_path/'desktop_resource_profile.py'
    calls = []
    def guard():
        calls.append('guard')
    def validate():
        assert old.read_bytes() == b'new supervisor'
        assert config.read_bytes() == b'new config' and new.exists()
        raise ValueError('simulated canonical fingerprint failure')
    with pytest.raises(ValueError, match='fingerprint failure'):
        installer_namespace()['apply_validated'](bundle, {old:(b'new supervisor',0o644),
            new:(b'store code',0o644), config:(b'new config',0o644)}, guard=guard, validate=validate)
    assert old.read_bytes() == b'old supervisor' and config.read_bytes() == b'old config'
    assert not new.exists() and config.stat().st_mode & 0o777 == 0o600
    assert calls == ['guard', 'guard']


@pytest.mark.parametrize('available,expected', [(3000, 'wait'), (3712, 'resume')])
def test_watchdog_waits_for_snapshot_threshold_without_spending_recoveries(tmp_path, available, expected):
    source = _stage_source('staged/watchdog.py')
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Watchdog')
    classify = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'classify')
    ns = dict(WAIT='wait',RESUME='resume',HUMAN='human',RETRY='retry',RERUN_GATE='rerun',json=json)
    exec(compile(ast.Module(body=[classify], type_ignores=[]), 'watchdog-classify', 'exec'), ns)
    (tmp_path/'config.json').write_text(json.dumps(dict(resources=dict(min_mem_available_bytes=2300*resources.MIB))))
    supervisor = SimpleNamespace(Blocked=RuntimeError,desktop_profile=profile,desktop_resource_profile=store,
        desktop_resources=resources,resource_gate=lambda *a:dict(mem_available_bytes=available*resources.MIB))
    watchdog = SimpleNamespace(root=tmp_path,control=tmp_path,S=supervisor)
    st = dict(state(), phase='test:6')
    profile.bind_pending(st, 'test:6', store_module=store, now=1, reader=snapshot)
    data = dict(stopped_units=[],interventions=[dict(t=1,action='historic')])
    before = copy.deepcopy((st,data))
    action, _, _ = ns['classify'](watchdog,st,'resource gate: desktop memory admission',data,100)
    assert action == expected and (st,data) == before
    st['pending_desktop_launch']['kind'] = 'test:5'
    assert ns['classify'](watchdog,st,'resource gate: desktop memory admission',data,100)[0] == 'human'


def test_private_code_pins_exclude_profile_contents():
    source = _stage_source('staged/supervisor.py')
    pins = source[source.index('def trusted_config('):source.index('def main(')]
    assert 'with_name("desktop_resource_profile.py")' in pins
    assert 'with_name("desktop_profile_template.py")' in pins
    assert 'desktop_resource_profile_path' not in pins
    assert 'config["desktop_resource_profile_path"]' not in source
    assert 'desktop_profile.PROFILE_PATH' in source
