"""Приглашения и вход не-владельцев: `/api/member/*` (участник) и приглашения владельца/автора.

Cookie участника не открывает ни один owner-маршрут: у участника отдельный аутентификатор и отдельные пути.
Права идут через матрицу `services/roles.py`: приглашённый видит всё без маскировки и пишет, наблюдатель читает с маской
проекта, чужое — 403.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.owner_login import CSRF_HEADER, SAFE_METHODS, client_key, same_origin
from swarmdeck.api.routes.agent_events import stream_response
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_events, decision_history, masking, members, projects, roles
from swarmdeck.services.members import Member, MemberSessions
from swarmdeck.services.roles import Action
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

router = APIRouter()
MEMBER_COOKIE = "swarm_member"


class AcceptBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(max_length=256)
    login: str = Field(max_length=64)
    password: str = Field(max_length=256)


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login: str = Field(max_length=64)
    password: str = Field(max_length=256)


class MessageBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=20000)


def _sessions(request: Request) -> MemberSessions:
    sessions = getattr(request.app.state, "member_sessions", None)
    if sessions is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return sessions


def _token(request: Request) -> str:
    token = request.cookies.get(MEMBER_COOKIE)
    if not token or len(token) > 128:
        raise SwarmError(ErrorCode.unauthenticated)
    return token


async def authenticate_member(request: Request) -> Member:
    sessions, token = _sessions(request), _token(request)
    member = await sessions.authenticate(token)
    if request.method not in SAFE_METHODS and (
        not same_origin(request) or not sessions.csrf_valid(token, request.headers.get(CSRF_HEADER))
    ):
        raise SwarmError(ErrorCode.forbidden)
    return member


def _envelope(response: Response, member: Member, issued: members.IssuedMemberSession) -> dict[str, Any]:
    response.set_cookie(MEMBER_COOKIE, issued.token, httponly=True, secure=True, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
    return {
        "schema_version": "0.2", "member_id": str(member.id), "login": member.login, "observer": member.observer,
        "csrf_token": issued.csrf_token, "expires_at": format_time(issued.expires_at),
    }


@router.post("/api/sessions/{session_id}/invitations", status_code=201)
async def invite_to_session(session_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.require_session_author(session, session_id, owner, Action.invite)
        return await members.create_invitation(session, session_id=session_id, inviter_id=owner)


@router.delete("/api/sessions/{session_id}/invitations/{invitation_id}", status_code=204)
async def revoke_session_invitation(
    session_id: uuid.UUID, invitation_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate),
) -> None:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.require_session_author(session, session_id, owner, Action.invite)
        await members.revoke_invitation(session, invitation_id, session_id=session_id)


@router.get("/api/sessions/{session_id}/members")
async def session_members(session_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.require_session_author(session, session_id, owner, Action.manage)
        return {"items": await members.list_members(session, session_id)}


@router.delete("/api/sessions/{session_id}/members/{member_id}", status_code=204)
async def revoke_session_member(
    session_id: uuid.UUID, member_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate),
) -> None:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await projects.require_session_author(session, session_id, owner, Action.manage)
        await members.revoke_access(session, session_id=session_id, member_id=member_id)


@router.post("/api/members/observer-invitations", status_code=201)
async def invite_observer(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return await members.create_invitation(session, session_id=None, inviter_id=owner)


@router.post("/api/members/{member_id}/disable", status_code=204)
async def disable_member(member_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> None:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await members.disable_member(session, member_id)


@router.post("/api/member/accept", status_code=201)
async def accept(body: AcceptBody, request: Request, response: Response) -> dict[str, Any]:
    login, password = members.clean_credentials(body.login, body.password)
    sessions = _sessions(request)
    async with transaction(sessionmaker_of(request)) as session:
        member = await members.accept_invitation(session, token=body.token, login=login, password=password)
    return _envelope(response, member, await sessions.issue_for(member))


@router.post("/api/member/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    member, issued = await _sessions(request).login(body.login, body.password, client_key=client_key(request))
    return _envelope(response, member, issued)


@router.post("/api/member/logout", status_code=204)
async def logout(request: Request, member: Member = Depends(authenticate_member)) -> Response:
    await _sessions(request).logout(_token(request))
    cleared = Response(status_code=204)
    cleared.delete_cookie(MEMBER_COOKIE, path="/")
    return cleared


@router.get("/api/member/me")
async def me(member: Member = Depends(authenticate_member)) -> dict[str, Any]:
    return {"member_id": str(member.id), "login": member.login, "observer": member.observer}


@router.get("/api/member/sessions")
async def member_sessions(request: Request, member: Member = Depends(authenticate_member)) -> dict[str, Any]:
    async with transaction(sessionmaker_of(request)) as session:
        return {"items": await members.granted_sessions(session, member)}


async def _session_access(session, member: Member, session_id: uuid.UUID, action: Action) -> tuple[roles.Role, list[str]]:
    role = await members.role_in_session(session, member, session_id)
    roles.require(role, action)
    project_id = await members.session_project(session, session_id)
    patterns = [] if roles.can(role, Action.view_unmasked) else await projects.display_patterns(session, project_id)
    return role, patterns


@router.get("/api/member/sessions/{session_id}/messages")
async def member_messages(
    session_id: uuid.UUID, request: Request, member: Member = Depends(authenticate_member), limit: int = 100,
) -> dict[str, Any]:
    async with transaction(sessionmaker_of(request)) as session:
        _, patterns = await _session_access(session, member, session_id, Action.view_live)
        rows = (await session.execute(
            text(
                "SELECT id, author, content, created_at FROM chat_messages WHERE session_id = :s "
                "ORDER BY created_at DESC, id DESC LIMIT :n"
            ), {"s": session_id, "n": min(max(limit, 1), 200)},
        )).all()
    items = [{
        "id": str(r.id), "author": r.author, "content": masking.mask_value(r.content, patterns),
        "created_at": format_time(r.created_at),
    } for r in reversed(rows)]
    return {"items": items}


@router.post("/api/member/sessions/{session_id}/messages", status_code=201)
async def member_post_message(
    session_id: uuid.UUID, body: MessageBody, request: Request, member: Member = Depends(authenticate_member),
) -> dict[str, Any]:
    async with transaction(sessionmaker_of(request)) as session:
        await _session_access(session, member, session_id, Action.write)
        message_id = uuid.uuid4()
        await session.execute(text(
            "INSERT INTO chat_messages (id, session_id, author, content) VALUES (:i, :s, 'owner', :c)"
        ), {"i": message_id, "s": session_id, "c": f"[{member.login}] {body.text}"})
    return {"id": str(message_id)}


@router.get("/api/member/sessions/{session_id}/tasks")
async def member_tasks(session_id: uuid.UUID, request: Request, member: Member = Depends(authenticate_member)) -> dict[str, Any]:
    async with transaction(sessionmaker_of(request)) as session:
        await _session_access(session, member, session_id, Action.view_live)
        return {"items": await members.session_tasks(session, session_id)}


async def _task_access(session, member: Member, task_id: uuid.UUID) -> list[str]:
    found = await members.task_session(session, member, task_id)
    if found is None:
        raise SwarmError(ErrorCode.forbidden)
    _, patterns = await _session_access(session, member, found[0], Action.view_live)
    return patterns


@router.get("/api/member/agents/{task_id}/events")
async def member_task_events(
    task_id: uuid.UUID, request: Request, after: str | None = None, limit: int = 200,
    member: Member = Depends(authenticate_member),
) -> dict[str, Any]:
    cursor = agent_events.parse_after(after)
    async with transaction(sessionmaker_of(request)) as session:
        patterns = await _task_access(session, member, task_id)
        rows = await agent_events.list_after(session, task_id, cursor, limit)
    items = [agent_events.project_view(row, patterns, full=True) for row in rows]
    return {"schema_version": "0.2", "items": items, "next_after": items[-1]["seq"] if items else cursor}


@router.get("/api/member/agents/{task_id}/stream")
async def member_task_stream(
    task_id: uuid.UUID, request: Request, member: Member = Depends(authenticate_member),
) -> StreamingResponse:
    cursor = agent_events.parse_after(request.headers.get("last-event-id") or request.query_params.get("after"))
    sm = sessionmaker_of(request)
    async with transaction(sm) as session:
        patterns = await _task_access(session, member, task_id)
    sessions, token = _sessions(request), _token(request)

    async def still_allowed() -> bool:
        try:
            current = await sessions.authenticate(token)
            async with transaction(sm) as session:
                await _task_access(session, current, task_id)
        except SwarmError:
            return False
        return True

    return stream_response(request, task_id, patterns, cursor, still_allowed)


@router.get("/api/member/history")
async def member_history(
    request: Request, kind: str | None = None, cursor: str | None = None, limit: int = 50,
    member: Member = Depends(authenticate_member),
) -> dict[str, Any]:
    async with transaction(sessionmaker_of(request)) as session:
        allowed = await members.visible_projects(session, member)
        page = await decision_history.query(
            session, kind=kind, project_id=None, actor_id=None, since=None, until=None, cursor=cursor, limit=limit,
            project_ids=allowed,
        )
        cache: dict[str, list[str]] = {}
        items = []
        for item in page["items"]:
            pid = item["project_id"]
            if member.observer and pid is not None and pid not in cache:
                cache[pid] = await projects.display_patterns(session, uuid.UUID(pid))
            patterns = cache.get(pid, []) if member.observer else []
            items.append({**item, "payload": masking.mask_value(item["payload"], patterns)})
    return {**page, "items": items}
