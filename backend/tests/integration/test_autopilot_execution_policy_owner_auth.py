"""Real migrated PostgreSQL owner sessions + cookie/CSRF + persisted file CAS."""
from __future__ import annotations

import json
import os
import pwd
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.api.routes.autopilot_execution_policy import policy_store
from swarmdeck.core.db import transaction
from swarmdeck.services.autopilot_execution_policy import (
    DEFAULT_SETTINGS,
    AutopilotExecutionPolicyStore,
)
from swarmdeck.services.owner_sessions import OwnerSessions

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=9010)
PATH = '/api/autopilot/execution-policy'
PASSWORD = 'synthetic-desktop-profile-owner-password'


@pytest.fixture
async def client(sessionmaker, monkeypatch):
    monkeypatch.setattr(os, 'fstatvfs', lambda _fd: SimpleNamespace(f_bavail=1024, f_frsize=4096, f_favail=1024))
    from swarmdeck.api.routes import autopilot_execution_policy as route
    monkeypatch.setattr(route, 'load_registry', lambda: {'providers': {'zb': {'baseURL': 'http://127.0.0.1:12057/v1', 'npm': '@ai-sdk/openai-compatible', 'models': {ref.split('/',1)[1]: {} for pilot in DEFAULT_SETTINGS['autopilots'].values() for ref in [pilot['primary_model'], *pilot['fallback_models']]} }}})
    sessions = OwnerSessions(sessionmaker, owner_id=OWNER, csrf_key=b'd' * 32)
    async with transaction(sessionmaker) as session:
        await sessions.set_password(session, PASSWORD)
    with tempfile.TemporaryDirectory(prefix='.desktop-profile-pg-', dir=Path(pwd.getpwuid(os.geteuid()).pw_dir)) as root:
        store = AutopilotExecutionPolicyStore(Path(root) / 'policy.json')
        store.provision()
        app = create_app(sessionmaker, CookieSessionAuthenticator(sessions), owner_sessions=sessions)
        app.dependency_overrides[policy_store] = lambda: store
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://test') as client:
            client.policy_store = store
            yield client


async def login(client):
    result = await client.post('/api/auth/login', json={'password': PASSWORD})
    assert result.status_code == 200
    return result.json()['csrf_token']


def command():
    return {'expected_revision': '1', 'command_id': str(uuid.uuid4()), 'settings': json.loads(json.dumps(DEFAULT_SETTINGS))}


async def test_missing_cookie_and_bearer_not_cookie_transport(client):
    await login(client)
    token = client.cookies['swarm_session']
    client.cookies.clear()
    for method in ('get', 'put'):
        for headers in ({}, {'Authorization': f'Bearer {token}'}):
            response = await getattr(client, method)(PATH, headers=headers, **({'json': command()} if method == 'put' else {}))
            assert response.status_code == 401
    assert client.policy_store.read()['revision'] == '1'


@pytest.mark.parametrize('rejection', ['missing', 'wrong', 'foreign-origin', 'null-origin', 'scheme-origin'])
async def test_cookie_put_rejects_csrf_or_origin_without_consuming_command(client, rejection):
    csrf = await login(client)
    headers = {'X-CSRF-Token': csrf}
    if rejection == 'missing':
        headers.clear()
    elif rejection == 'wrong':
        headers['X-CSRF-Token'] = 'synthetic-invalid'
    else:
        headers['Origin'] = {'foreign-origin': 'https://evil.example', 'null-origin': 'null', 'scheme-origin': 'http://test'}[rejection]
    body = command()
    response = await client.put(PATH, json=body, headers=headers)
    assert response.status_code == 403, response.text
    assert client.policy_store.read()['revision'] == '1'
    response = await client.put(PATH, json=body, headers={'X-CSRF-Token': csrf, 'Origin': 'https://test'})
    assert response.status_code == 200 and response.json()['revision'] == '2'
    replay = await client.put(PATH, json=body, headers={'X-CSRF-Token': csrf})
    assert replay.json() == response.json()
    assert (await client.get(PATH)).json() == response.json()


async def test_two_sessions_cannot_exchange_csrf_and_logout_invalidates(client):
    first_csrf = await login(client)
    first_cookie = client.cookies['swarm_session']
    second_csrf = await login(client)
    assert first_csrf != second_csrf
    body = command()
    assert (await client.put(PATH, json=body, headers={'X-CSRF-Token': first_csrf})).status_code == 403
    assert (await client.put(PATH, json=body, headers={'X-CSRF-Token': second_csrf})).status_code == 200
    response = await client.post('/api/auth/logout-all', headers={'X-CSRF-Token': second_csrf})
    assert response.status_code == 204
    client.cookies.clear()
    for method in ('get', 'put'):
        response = await getattr(client, method)(PATH, headers={'Cookie': f'swarm_session={first_cookie}', 'X-CSRF-Token': first_csrf}, **({'json': command()} if method == 'put' else {}))
        assert response.status_code == 401
    assert client.policy_store.read()['revision'] == '2'
