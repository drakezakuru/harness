"""Owner-only file CAS. Intentionally not a database command transaction."""
from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from pydantic import ValidationError

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services.desktop_resource_profile import (
    MAX_BYTES,
    DesktopResourceProfileStore,
    ProfileConflict,
    ProfileUnavailable,
    ProfileUncertain,
    ProfileValidationError,
    strict_json,
)
from swarmdeck.wire.desktop_resource_profile import (
    DesktopResourceProfile,
    DesktopResourceProfileUpdate,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_validation

router = APIRouter()


def profile_store() -> DesktopResourceProfileStore:
    # Deployment-owned fixed path; client input never selects authority or owner UID.
    return DesktopResourceProfileStore()


def _owner(request, auth):
    owner = owner_of(auth)
    sessions = getattr(request.app.state, 'owner_sessions', None)
    if sessions is not None and sessions.owner_id != owner:
        raise SwarmError(ErrorCode.forbidden)
    return owner


def _error(exc):
    if isinstance(exc, ProfileConflict):
        return SwarmError(ErrorCode.idempotency_conflict if exc.idempotency else ErrorCode.stale_revision,
                          current_revision=exc.revision)
    if isinstance(exc, ProfileUncertain):
        return SwarmError(ErrorCode.operation_unknown, retryable=False)
    if isinstance(exc, ProfileValidationError):
        return SwarmError(ErrorCode.validation_error)
    return SwarmError(ErrorCode.dependency_unavailable, retryable=False)


@router.get('/api/harness/desktop-resource-profile', response_model=DesktopResourceProfile)
async def get_desktop_resource_profile(
    request: Request, auth: AuthContext = Depends(authenticate),
    store: DesktopResourceProfileStore = Depends(profile_store),
) -> DesktopResourceProfile:
    _owner(request, auth)
    try:
        return DesktopResourceProfile.model_validate(await asyncio.to_thread(store.read))
    except (ProfileUnavailable, ProfileUncertain) as exc:
        raise _error(exc) from None


@router.put(
    '/api/harness/desktop-resource-profile', response_model=DesktopResourceProfile,
    openapi_extra={'requestBody': {'required': True, 'content': {'application/json': {
        'schema': DesktopResourceProfileUpdate.model_json_schema(ref_template='#/components/schemas/{model}'),
    }}}},
)
async def put_desktop_resource_profile(
    request: Request,
    auth: AuthContext = Depends(authenticate),
    store: DesktopResourceProfileStore = Depends(profile_store),
) -> DesktopResourceProfile:
    owner = _owner(request, auth)
    origin = request.headers.get('origin')
    if origin is not None:
        parsed = urlsplit(origin)
        if (parsed.scheme, parsed.netloc) != (request.url.scheme, request.headers.get('host', '')) or parsed.path or parsed.query or parsed.fragment:
            raise SwarmError(ErrorCode.forbidden)
    try:
        # Authenticate first; bound the stream before parsing, reject duplicate keys.
        parsed = strict_json(await read_body(request, limit=MAX_BYTES))
        verified = DesktopResourceProfileUpdate.model_validate(parsed)
        result = await asyncio.to_thread(
            store.update, expected_revision=verified.expected_revision,
            command_id=verified.command_id, limits=verified.limits.model_dump(), actor=str(owner),
        )
        return DesktopResourceProfile.model_validate(result)
    except ValidationError as exc:
        raise error_from_validation(exc) from None
    except (ProfileUnavailable, ProfileUncertain, ProfileConflict, ProfileValidationError) as exc:
        raise _error(exc) from None
