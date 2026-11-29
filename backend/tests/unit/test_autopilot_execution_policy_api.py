"""ASGI contract and auth boundaries, with the real file authority."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from test_autopilot_execution_policy import ACTOR
from test_autopilot_execution_policy import store as store_fixture

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.autopilot_execution_policy import policy_store
from swarmdeck.api.testing import (
    DenyAllAuthenticator,
    FixedContextAuthenticator,
    FixedOwnerAuthenticator,
)
from swarmdeck.services.autopilot_execution_policy import DEFAULT_SETTINGS
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.autopilot_execution_policy import AutopilotExecutionPolicyUpdate

PATH = '/api/autopilot/execution-policy'
OWNER = uuid.UUID(ACTOR)
store = store_fixture


def command(**changes):
    return {'expected_revision': '1', 'command_id': str(uuid.uuid4()), 'settings': json.loads(json.dumps(DEFAULT_SETTINGS)), **changes}


@pytest.fixture
async def client(store, monkeypatch):
    from swarmdeck.api.routes import autopilot_execution_policy as route
    monkeypatch.setattr(route, 'load_registry', lambda: {'providers': {'zb': {'baseURL': 'http://127.0.0.1:12057/v1', 'npm': '@ai-sdk/openai-compatible', 'models': {ref.split('/',1)[1]: {} for pilot in DEFAULT_SETTINGS['autopilots'].values() for ref in [pilot['primary_model'], *pilot['fallback_models']]} }}})
    app = create_app(None, FixedOwnerAuthenticator(OWNER))
    app.dependency_overrides[policy_store] = lambda: store
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://test') as client:
        client.test_app = app
        yield client


async def test_read_update_replay_stale_and_restarted_app(client, store):
    initial = await client.get(PATH)
    assert initial.status_code == 200 and initial.json()['revision'] == '1'
    assert initial.headers['cache-control'] == 'no-store'
    body = command()
    result = await client.put(PATH, json=body)
    assert result.status_code == 200 and result.json()['revision'] == '2'
    assert set(result.json()) == {'schema_version', 'revision', 'settings', 'updated_at'}
    assert (await client.put(PATH, json=body)).json() == result.json()
    stale = await client.put(PATH, json=command())
    assert stale.status_code == 409
    assert stale.json()['error']['code'] == 'stale_revision'
    assert stale.json()['error']['current_revision'] == '2'
    changed = await client.put(PATH, json={**body, 'settings': {**DEFAULT_SETTINGS, 'context_tokens': 128000}})
    assert changed.status_code == 409 and changed.json()['error']['code'] == 'idempotency_conflict'
    app = create_app(None, FixedOwnerAuthenticator(OWNER))
    app.dependency_overrides[policy_store] = lambda: store
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://test') as restarted:
        assert (await restarted.get(PATH)).json() == result.json()


@pytest.mark.parametrize('auth,status', [
    (DenyAllAuthenticator(), 401),
    (FixedContextAuthenticator(AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.run)), 403),
    (FixedContextAuthenticator(AuthContext(principal_id=OWNER, principal_kind=PrincipalKind.service)), 403),
    (FixedOwnerAuthenticator(uuid.UUID(int=9002)), 403),
])
async def test_auth_boundaries(client, store, auth, status):
    client.test_app.state.authenticator = auth
    client.test_app.state.owner_sessions = SimpleNamespace(owner_id=OWNER)
    for method in ('get', 'put'):
        response = await getattr(client, method)(PATH, **({'json': command()} if method == 'put' else {}))
        assert response.status_code == status
    assert store.read()['revision'] == '1'


@pytest.mark.parametrize('change', [
    {'actor': ACTOR}, {'schema_version': '0.2'}, {'expected_revision': 1}, {'expected_revision': '0'},
    {'expected_revision': '01'}, {'expected_revision': '9223372036854775808'}, {'command_id': 'not-a-uuid'},
    {'settings': {**DEFAULT_SETTINGS, 'context_tokens': True}}, {'settings': {**DEFAULT_SETTINGS, 'context_tokens': '650000'}},
    {'settings': {**DEFAULT_SETTINGS, 'context_tokens': 650000.0}}, {'settings': {**DEFAULT_SETTINGS, 'context_tokens': 1000001}},
    {'settings': {**DEFAULT_SETTINGS, 'auto_compact': 1}}, {'settings': {**DEFAULT_SETTINGS, 'other': 1}},
    {'settings': {'context_tokens': 650000}},
])
async def test_strict_body(client, store, change):
    response = await client.put(PATH, json=command(**change))
    assert response.status_code == 422, response.text
    assert store.read()['revision'] == '1'


async def test_duplicate_keys_and_missing_authority(client, store):
    raw = json.dumps(command()).replace('"expected_revision": "1"', '"expected_revision":"2","expected_revision":"1"')
    response = await client.put(PATH, content=raw, headers={'Content-Type': 'application/json'})
    assert response.status_code == 422
    store.path.unlink()
    for method in ('get', 'put'):
        response = await getattr(client, method)(PATH, **({'json': command()} if method == 'put' else {}))
        assert response.status_code == 503
        assert response.json()['error']['retryable'] is False


@pytest.mark.parametrize('origin', ['null', 'https://evil.example', 'http://test', 'https://test/path'])
async def test_cross_origin_rejected_even_with_non_cookie_auth(client, store, origin):
    response = await client.put(PATH, json=command(), headers={'Origin': origin})
    assert response.status_code == 403
    assert store.read()['revision'] == '1'


def test_openapi_has_get_put_and_strict_documented_models():
    app = create_app(None, DenyAllAuthenticator())
    schema = app.openapi()
    assert set(schema['paths'][PATH]) == {'get', 'put'}
    models = schema['components']['schemas']
    for name in ('AutopilotExecutionPolicy', 'AutopilotExecutionSettings'):
        assert models[name]['additionalProperties'] is False
    request_schema = schema['paths'][PATH]['put']['requestBody']['content']['application/json']['schema']
    assert request_schema['additionalProperties'] is False
    assert set(request_schema['properties']) == {'expected_revision', 'command_id', 'settings'}
    settings = models['AutopilotExecutionSettings']['properties']
    assert settings['context_tokens']['minimum'] == 32000 and settings['context_tokens']['maximum'] == 1000000
    assert set(AutopilotExecutionPolicyUpdate.model_fields) == {'expected_revision', 'command_id', 'settings'}


async def test_oversize_stream_is_bounded_and_auth_precedes_body(client, store):
    async def oversized():
        yield b' ' * 65536
        yield b'X'
        raise AssertionError('must not consume further chunks')
    response = await client.put(PATH, content=oversized(), headers={'Content-Type': 'application/json'})
    assert response.status_code == 413
    client.test_app.state.authenticator = DenyAllAuthenticator()
    async def unreadable():
        raise AssertionError('unauthenticated body must not be consumed')
        yield b''
    response = await client.put(PATH, content=unreadable())
    assert response.status_code == 401
    assert store.read()['revision'] == '1'


async def test_catalog_is_owner_only_sanitized_live_union(client, monkeypatch):
    from swarmdeck.api.routes import autopilot_execution_policy as route
    registry = {'providers': {
        'zb': {'apiKey': 'synthetic-secret', 'baseURL': 'http://127.0.0.1:12057/v1', 'npm': '@ai-sdk/openai-compatible', 'models': {
            'gpt-6-astra': {}, 'opus-4.6': {'id': 'us.anthropic.claude-opus-4-6-v1'},
        }}, 'paid': {'models': {'private': {}}},
    }}
    monkeypatch.setattr(route, 'load_registry', lambda: registry)
    monkeypatch.setattr(route, '_bridge_declarations', lambda: [
        {'id': 'us.anthropic.claude-opus-4-6-v1', 'max_input_tokens': 1000000, 'max_output_tokens': 128000, 'apiKey': 'synthetic-secret'},
        {'id': 'gpt-5.6-sol', 'max_input_tokens': 922000}, {'id': '*'},
        {'id': 'bad/ref'}, {'id': 'bad type', 'max_input_tokens': True},
    ])
    response = await client.get('/api/autopilot/execution-models')
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    assert 'synthetic-secret' not in response.text and 'paid/' not in response.text
    models = {m['ref']: m for m in response.json()['models']}
    assert models['zb/opus-4.6'] == {'ref':'zb/opus-4.6', 'registered':True, 'declared':True, 'selectable':True,
                                  'available':None, 'context_tokens':1000000, 'output_tokens':128000}
    assert models['zb/gpt-6-astra']['context_tokens'] is None and not models['zb/gpt-6-astra']['declared']
    assert not models['zb/gpt-5.6-sol']['registered']
    client.test_app.state.authenticator = DenyAllAuthenticator()
    assert (await client.get('/api/autopilot/execution-models')).status_code == 401


@pytest.mark.parametrize('provider_id,port', [('zb', 12057), ('own', 12046)])
@pytest.mark.parametrize('invalid', [None, 'host', 'package'])
async def test_registered_provider_requires_pinned_host_and_package(client, store, monkeypatch, provider_id, port, invalid):
    from swarmdeck.api.routes import autopilot_execution_policy as route
    provider = {
        'baseURL': f'http://127.0.0.1:{port}/v1',
        'npm': '@ai-sdk/openai-compatible',
        'models': {'synthetic-model': {}},
    }
    if invalid == 'host':
        provider['baseURL'] = 'https://foreign.invalid/v1'
    elif invalid == 'package':
        provider['npm'] = '@ai-sdk/other'
    monkeypatch.setattr(route, 'load_registry', lambda: {'providers': {provider_id: provider}})
    monkeypatch.setattr(route, '_bridge_declarations', lambda: [])
    ref = f'{provider_id}/synthetic-model'
    body = command()
    for pilot in body['settings']['autopilots'].values():
        pilot['primary_model'] = ref
        pilot['fallback_models'] = []
    catalog = await client.get('/api/autopilot/execution-models')
    assert catalog.status_code == 200
    refs = {item['ref'] for item in catalog.json()['models']}
    assert (ref in refs) is (invalid is None)
    response = await client.put(PATH, json=body)
    assert response.status_code == (200 if invalid is None else 422), response.text
    assert store.read()['revision'] == ('2' if invalid is None else '1')


async def test_dynamic_registry_validation_and_replay_during_registry_outage(client, store, monkeypatch):
    from swarmdeck.api.routes import autopilot_execution_policy as route
    body = command()
    monkeypatch.setattr(route, '_bridge_declarations', lambda: [])
    changed = command()
    changed['settings']['autopilots']['panel']['fallback_models'] = ['zb/unregistered']
    assert (await client.put(PATH, json=changed)).status_code == 422
    committed = await client.put(PATH, json=body)
    monkeypatch.setattr(route, 'load_registry', lambda: None)
    assert (await client.put(PATH, json=body)).json() == committed.json()
    assert (await client.put(PATH, json=command(expected_revision='2'))).status_code == 503
    assert store.read()['revision'] == '2'


async def test_uncertain_cleanup_retains_command_operation_id(client, store, monkeypatch):
    import os
    import stat
    real = os.fsync
    def uncertain(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError('synthetic directory fsync')
        return real(fd)
    def cleanup(*args, **kwargs):
        raise OSError('synthetic cleanup')
    body = command()
    with monkeypatch.context() as patch:
        patch.setattr(os, 'fsync', uncertain)
        patch.setattr(os, 'unlink', cleanup)
        response = await client.put(PATH, json=body)
    assert response.status_code == 409
    assert response.json()['error']['code'] == 'operation_unknown'
    assert response.json()['error']['operation_id'] == body['command_id']
    assert response.headers['X-Swarm-Operation-Id'] == body['command_id']
    assert store.read()['revision'] == '2'
    assert (await client.put(PATH, json=body)).json() == store.read()


def test_bridge_fetch_is_local_no_credentials_proxy_or_redirect(monkeypatch):
    import io

    from swarmdeck.api.routes import autopilot_execution_policy as route
    seen = []
    class Opener:
        def open(self, url, *, timeout):
            seen.append((url, timeout))
            return io.BytesIO(b'{"data":[{"id":"declared"}]}')
    def build(*handlers):
        assert handlers[0].proxies == {}
        assert handlers[1].redirect_request(None, None, None, None, None, None) is None
        return Opener()
    monkeypatch.setattr(route, 'build_opener', build)
    assert route._bridge_declarations() == [{'id':'declared'}]
    assert seen == [('http://127.0.0.1:12057/v1/models', 3)]


async def test_declared_opus_is_selectable_without_global_registry_mutation(client, monkeypatch):
    from swarmdeck.api.routes import autopilot_execution_policy as route
    model = 'us.anthropic.claude-opus-4-6-v1'
    monkeypatch.setattr(route, '_bridge_declarations', lambda: [{'id':model, 'max_input_tokens':1000000}])
    body = command()
    body['settings']['autopilots']['panel']['fallback_models'] = ['zb/' + model]
    response = await client.put(PATH, json=body)
    assert response.status_code == 200
    assert response.json()['settings']['autopilots']['panel']['fallback_models'] == ['zb/' + model]
