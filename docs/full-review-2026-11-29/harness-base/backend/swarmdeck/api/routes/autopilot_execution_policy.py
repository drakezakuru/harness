"""Owner-only persisted file CAS and sanitized local bridge declarations.

Registry model validation is an update callback AFTER exact command replay. It
never changes budget rights or treats a declaration as a verified model identity.
"""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services.autopilot_execution_policy import (
    MAX_BYTES,
    AutopilotExecutionPolicyStore,
    PolicyConflict,
    PolicyUnavailable,
    PolicyUncertain,
    PolicyValidationError,
    strict_json,
    valid_model_ref,
)
from swarmdeck.services.model_registry import load_registry, model_refs
from swarmdeck.wire.autopilot_execution_policy import (
    AutopilotExecutionPolicy,
    AutopilotExecutionPolicyUpdate,
    ExecutionModels,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation

router = APIRouter()
BRIDGE_MODELS_URL = 'http://127.0.0.1:12057/v1/models'
CATALOG_MAX_BYTES = 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def policy_store() -> AutopilotExecutionPolicyStore:
    # Fixed deployment-owned authority; never accepts a client path/UID.
    return AutopilotExecutionPolicyStore()


def _owner(request, auth):
    owner = owner_of(auth)
    sessions = getattr(request.app.state, 'owner_sessions', None)
    if sessions is not None and sessions.owner_id != owner:
        raise SwarmError(ErrorCode.forbidden)
    return owner


def _error(exc, *, command_id=None):
    if isinstance(exc, PolicyConflict):
        return SwarmError(ErrorCode.idempotency_conflict if exc.idempotency else ErrorCode.stale_revision,
                          current_revision=exc.revision)
    if isinstance(exc, PolicyUncertain):
        return SwarmError(ErrorCode.operation_unknown, retryable=False, operation_id=command_id)
    if isinstance(exc, PolicyValidationError):
        return SwarmError(ErrorCode.validation_error)
    return SwarmError(ErrorCode.dependency_unavailable, retryable=False)


def _trusted_provider(registry, provider_id):
    expected = {'zb': 'http://127.0.0.1:12057/v1', 'own': 'http://127.0.0.1:12046/v1'}
    provider = registry.get('providers', {}).get(provider_id, {})
    return (provider_id in expected and isinstance(provider, dict)
            and provider.get('baseURL') == expected[provider_id]
            and provider.get('npm') == '@ai-sdk/openai-compatible')


def validate_registered_models(settings):
    registry = load_registry()
    if registry is None:
        raise PolicyUnavailable('model registry unavailable')
    registered = {ref for ref in model_refs(registry)
                  if ref.startswith(('zb/', 'own/')) and _trusted_provider(registry, ref.split('/', 1)[0])}
    selected = {ref for pilot in settings['autopilots'].values()
                for ref in [pilot['primary_model'], *pilot['fallback_models']]}
    if selected <= registered:
        return
    declared = set()
    for item in _bridge_declarations():
        if type(item) is not dict or type(item.get('id')) is not str:
            continue
        try:
            declared.add(valid_model_ref('zb/' + item['id']))
        except PolicyValidationError:
            pass
    if not selected <= registered | declared:
        raise PolicyValidationError('undeclared execution model')


def _bridge_declarations():
    # No API key, proxy inheritance, redirects or caller-supplied destination.
    try:
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        with opener.open(BRIDGE_MODELS_URL, timeout=3) as response:
            raw = response.read(CATALOG_MAX_BYTES + 1)
        if len(raw) > CATALOG_MAX_BYTES:
            return []
        document = json.loads(raw)
        values = document.get('data', []) if type(document) is dict else []
        return values if type(values) is list else []
    except (OSError, ValueError, RecursionError):
        return []


def _positive(value):
    return value if type(value) is int and 0 < value <= 100000000 else None


def execution_models():
    registry = load_registry()
    if registry is None:
        raise PolicyUnavailable('model registry unavailable')
    declared = {}
    for item in _bridge_declarations():
        if type(item) is not dict:
            continue
        model_id = item.get('id')
        if type(model_id) is str and 0 < len(model_id) <= 256 and model_id != '*':
            declared[model_id] = {
                'context_tokens': next((v for key in ('max_input_tokens', 'context_tokens', 'context_length')
                                        if (v := _positive(item.get(key))) is not None), None),
                'output_tokens': _positive(item.get('max_output_tokens')),
            }
    models = {}
    for ref in model_refs(registry):
        if not ref.startswith(('zb/', 'own/')):
            continue
        provider_id, alias = ref.split('/', 1)
        if not _trusted_provider(registry, provider_id):
            continue
        configured = registry['providers'][provider_id].get('models', {})
        config = configured.get(alias, {})
        # Explicit operator id overrides the alias, never guess family identity.
        upstream_id = config.get('id', alias) if type(config) is dict else alias
        metadata = declared.get(upstream_id) if type(upstream_id) is str else None
        models[ref] = {'ref': ref, 'registered': True, 'declared': metadata is not None, 'selectable': True, 'available': None,
                       'context_tokens': metadata['context_tokens'] if metadata else None,
                       'output_tokens': metadata['output_tokens'] if metadata else None}
    for model_id, metadata in declared.items():
        ref = 'zb/' + model_id
        try:
            valid_model_ref(ref)
        except PolicyValidationError:
            continue
        if ref not in models:
            models[ref] = {'ref': ref, 'registered': False, 'declared': True, 'selectable': True, 'available': None, **metadata}
    return {'schema_version': '0.2', 'models': [models[key] for key in sorted(models)],
            'updated_at': datetime.now(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z')}


@router.get('/api/autopilot/execution-models', response_model=ExecutionModels)
async def get_execution_models(request: Request, auth: AuthContext = Depends(authenticate)) -> ExecutionModels:
    _owner(request, auth)
    try:
        return ExecutionModels.model_validate(await asyncio.to_thread(execution_models))
    except PolicyUnavailable as exc:
        raise _error(exc) from None


@router.get('/api/autopilot/execution-policy', response_model=AutopilotExecutionPolicy)
async def get_execution_policy(
    request: Request, auth: AuthContext = Depends(authenticate),
    store: AutopilotExecutionPolicyStore = Depends(policy_store),
) -> AutopilotExecutionPolicy:
    _owner(request, auth)
    try:
        return AutopilotExecutionPolicy.model_validate(await asyncio.to_thread(store.read))
    except (PolicyUnavailable, PolicyUncertain) as exc:
        raise _error(exc) from None


@router.put('/api/autopilot/execution-policy', response_model=AutopilotExecutionPolicy,
            openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {
                'schema': AutopilotExecutionPolicyUpdate.model_json_schema(ref_template='#/components/schemas/{model}'),
            }}}})
async def put_execution_policy(
    request: Request, auth: AuthContext = Depends(authenticate),
    store: AutopilotExecutionPolicyStore = Depends(policy_store),
) -> AutopilotExecutionPolicy:
    owner = _owner(request, auth)
    origin = request.headers.get('origin')
    if origin is not None:
        try:
            parsed_origin = urlsplit(origin)
            valid_origin = ((parsed_origin.scheme, parsed_origin.netloc) ==
                            (request.url.scheme, request.headers.get('host', '')) and
                            not (parsed_origin.path or parsed_origin.query or parsed_origin.fragment))
        except ValueError:
            valid_origin = False
        if not valid_origin:
            raise SwarmError(ErrorCode.forbidden)
    command_id = None
    try:
        parsed = strict_json(await read_body(request, limit=MAX_BYTES))
        verified = AutopilotExecutionPolicyUpdate.model_validate(parsed)
        command_id = verified.command_id
        result = await asyncio.to_thread(
            store.update, expected_revision=verified.expected_revision, command_id=command_id,
            settings=verified.settings.model_dump(), actor=str(owner), validate_models=validate_registered_models,
        )
        return AutopilotExecutionPolicy.model_validate(result)
    except ValidationError as exc:
        raise error_from_validation(exc) from None
    except (PolicyUnavailable, PolicyUncertain, PolicyConflict, PolicyValidationError) as exc:
        raise _error(exc, command_id=command_id) from None
