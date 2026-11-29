"""ASGI contract and auth boundaries, with the real file authority."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from test_desktop_resource_profile import ACTOR
from test_desktop_resource_profile import store as store_fixture

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.desktop_resource_profile import profile_store
from swarmdeck.api.testing import (
    DenyAllAuthenticator,
    FixedContextAuthenticator,
    FixedOwnerAuthenticator,
)
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.services.desktop_resource_profile import DEFAULT_LIMITS
from swarmdeck.wire.desktop_resource_profile import DesktopResourceProfileUpdate

PATH = '/api/harness/desktop-resource-profile'
OWNER = uuid.UUID(ACTOR)
store = store_fixture


def command(**changes):
    return {'expected_revision': '1', 'command_id': str(uuid.uuid4()), 'limits': dict(DEFAULT_LIMITS), **changes}


@pytest.fixture
async def client(store):
    app = create_app(None, FixedOwnerAuthenticator(OWNER))
    app.dependency_overrides[profile_store] = lambda: store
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
    assert set(result.json()) == {'schema_version', 'revision', 'limits', 'updated_at'}
    assert (await client.put(PATH, json=body)).json() == result.json()
    stale = await client.put(PATH, json=command())
    assert stale.status_code == 409
    assert stale.json()['error']['code'] == 'stale_revision'
    assert stale.json()['error']['current_revision'] == '2'
    changed = await client.put(PATH, json={**body, 'limits': {**DEFAULT_LIMITS, 'tasks_max': 128}})
    assert changed.status_code == 409 and changed.json()['error']['code'] == 'idempotency_conflict'
    app = create_app(None, FixedOwnerAuthenticator(OWNER))
    app.dependency_overrides[profile_store] = lambda: store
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
    {'limits': {**DEFAULT_LIMITS, 'tasks_max': True}}, {'limits': {**DEFAULT_LIMITS, 'tasks_max': '256'}},
    {'limits': {**DEFAULT_LIMITS, 'tasks_max': 256.0}}, {'limits': {**DEFAULT_LIMITS, 'memory_max_mib': 6145}},
    {'limits': {**DEFAULT_LIMITS, 'cpu_quota_percent': 401}}, {'limits': {**DEFAULT_LIMITS, 'other': 1}},
    {'limits': {'tasks_max': 256}},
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
    for name in ('DesktopResourceProfile', 'DesktopResourceLimits'):
        assert models[name]['additionalProperties'] is False
    request_schema = schema['paths'][PATH]['put']['requestBody']['content']['application/json']['schema']
    assert request_schema['additionalProperties'] is False
    assert set(request_schema['properties']) == {'expected_revision', 'command_id', 'limits'}
    limits = models['DesktopResourceLimits']['properties']
    assert limits['tasks_max']['minimum'] == 32 and limits['tasks_max']['maximum'] == 1024
    assert set(DesktopResourceProfileUpdate.model_fields) == {'expected_revision', 'command_id', 'limits'}


async def test_oversize_stream_is_bounded_and_auth_precedes_body(client, store):
    async def oversized():
        yield b' ' * 32768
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
