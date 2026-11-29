"""Доступ бота к бэкенду: только через HTTP-API владельца (C03-квитанции, свои проверки прав), без прямой записи в БД."""

from __future__ import annotations

import uuid
from typing import Any, Protocol

import httpx


class BackendError(Exception):
    """Закрытый код ошибки Wire (`stale_revision`, `system_paused`, …); текст бэкенда пользователю не показывается как есть."""

    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.code, self.status = code, status


class Backend(Protocol):
    async def system(self) -> dict[str, Any]: ...

    async def task(self, task_id: uuid.UUID) -> dict[str, Any]: ...

    async def create_task(self, goal: str, command_id: uuid.UUID, *, role: str, important: bool) -> dict[str, Any]: ...

    async def task_action(
        self, task_id: uuid.UUID, action: str, *, revision: str, command_id: uuid.UUID, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]: ...

    async def task_result(self, task_id: uuid.UUID) -> dict[str, Any] | None: ...

    async def task_question(self, task_id: uuid.UUID) -> dict[str, Any] | None: ...

    async def official_domain_add(self, domain: str, command_id: uuid.UUID) -> dict[str, Any]: ...

    async def tasks(self, limit: int) -> list[dict[str, Any]]: ...

    async def profiles(self) -> list[dict[str, Any]]: ...

    async def profile_run(self, profile_id: uuid.UUID, *, revision: str, command_id: uuid.UUID) -> dict[str, Any]: ...

    async def findings(self, status: str | None, limit: int) -> list[dict[str, Any]]: ...

    async def usage(self, period: str) -> dict[str, Any]: ...

    async def budget(self) -> dict[str, Any]: ...

    async def budget_patch(
        self, *, limit_usd: str | None, enabled: bool, revision: str, command_id: uuid.UUID
    ) -> dict[str, Any]: ...

    async def claim_trust(self) -> dict[str, Any]: ...

    async def claim_trust_patch(self, *, mode: str, revision: str, command_id: uuid.UUID) -> dict[str, Any]: ...

    async def jobs(self) -> list[dict[str, Any]]: ...

    async def setup(self) -> list[dict[str, Any]]: ...

    async def credentials(self) -> list[dict[str, Any]]: ...

    async def sources(self) -> list[dict[str, Any]]: ...

    async def bridge_urls(self) -> list[str]: ...

    async def create_credential(self, *, provider: str, label: str, secret: str, endpoint_policy_id: uuid.UUID,
                                command_id: uuid.UUID) -> dict[str, Any]: ...

    async def create_source(self, *, credential_id: uuid.UUID, base_url: str, endpoint_policy_id: uuid.UUID,
                            aliases: list[str]) -> dict[str, Any]: ...

    async def source_enable(self, source_id: uuid.UUID, *, revision: str, enabled: bool) -> dict[str, Any]: ...

    async def source_check(self, source_id: uuid.UUID) -> dict[str, Any]: ...

    async def notifications(self) -> dict[str, Any]: ...

    async def keyscan_findings(self, limit: int) -> dict[str, Any]: ...

    async def parsers_finds(self, limit: int, *, offset: int = 0, source: str | None = None) -> dict[str, Any]: ...

    async def parsers_summary(self) -> dict[str, Any]: ...

    async def services(self) -> dict[str, Any]: ...

    async def verify_requests(self) -> list[dict[str, Any]]: ...

    async def patches(self) -> list[dict[str, Any]]: ...

    async def patch(self, patch_id: uuid.UUID) -> dict[str, Any]: ...

    async def patch_decide(self, patch_id: uuid.UUID, *, accept: bool, revision: str, command_id: uuid.UUID) -> dict[str, Any]: ...

    async def telegram(self) -> dict[str, Any]: ...

    async def telegram_action(self, path: str, payload: dict[str, Any]) -> dict[str, Any]: ...

    async def notifications_patch(self, *, values: dict[str, Any], revision: str, command_id: uuid.UUID) -> dict[str, Any]: ...

    async def credential_enable(self, credential_id: uuid.UUID, *, revision: str, enabled: bool) -> dict[str, Any]: ...

    async def finding(self, finding_id: uuid.UUID) -> dict[str, Any]: ...

    async def finding_patch(
        self, finding_id: uuid.UUID, *, revision: str, command_id: uuid.UUID, payload: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def stop(self, command_id: uuid.UUID) -> dict[str, Any]: ...

    async def resume(self, barrier_id: str, *, revision: str, command_id: uuid.UUID) -> dict[str, Any]: ...

    # ---- 2b: сессии чата и согласования ----

    async def sessions(self, limit: int, archive: str = "active") -> list[dict[str, Any]]: ...

    async def session_messages(self, session_id: uuid.UUID, limit: int) -> dict[str, Any]: ...

    async def session_send(self, session_id: uuid.UUID, text: str, command_id: uuid.UUID) -> dict[str, Any]: ...

    async def current_session(self) -> uuid.UUID | None: ...

    async def set_current_session(self, session_id: uuid.UUID | None) -> uuid.UUID | None: ...

    async def approvals(self, status: str, limit: int) -> list[dict[str, Any]]: ...

    async def approval_decide(
        self, approval_id: uuid.UUID, *, decision: str, revision: str, command_id: uuid.UUID
    ) -> dict[str, Any]: ...


def _envelope(command_id: uuid.UUID, payload: dict[str, Any], revision: str | None) -> dict[str, Any]:
    return {"schema_version": "0.2", "command_id": str(command_id), "expected_revision": revision, "payload": payload}


class HttpBackend:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def _json(self, response: httpx.Response) -> dict[str, Any]:
        if response.status_code >= 400:
            try:
                code = response.json()["error"]["code"]
            except (ValueError, KeyError, TypeError):
                code = "dependency_unavailable"
            raise BackendError(str(code), response.status_code)
        return response.json()

    async def telegram(self) -> dict[str, Any]:
        return (await self._json(await self._client.get("/api/telegram")))["data"]

    async def telegram_action(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return (await self._json(await self._client.post("/api/telegram/" + path, json=payload)))["data"]

    async def system(self) -> dict[str, Any]:
        return (await self._json(await self._client.get("/api/system")))["data"]

    async def task(self, task_id: uuid.UUID) -> dict[str, Any]:
        return (await self._json(await self._client.get(f"/api/tasks/{task_id}")))["data"]

    async def create_task(self, goal: str, command_id: uuid.UUID, *, role: str, important: bool) -> dict[str, Any]:
        payload = {
            "goal": goal, "role": role, "important": important, "input_artifact_ids": [],
            "template_id": None, "template_revision": None,
        }
        return (await self._json(await self._client.post("/api/tasks", json=_envelope(command_id, payload, None))))["result"]

    async def task_action(
        self, task_id: uuid.UUID, action: str, *, revision: str, command_id: uuid.UUID, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        response = await self._client.post(
            f"/api/tasks/{task_id}/{action}", json=_envelope(command_id, payload or {}, revision)
        )
        return (await self._json(response))["result"]

    async def task_result(self, task_id: uuid.UUID) -> dict[str, Any] | None:
        return (await self._json(await self._client.get(f"/api/tasks/{task_id}/result")))["data"]

    async def official_domain_add(self, domain: str, command_id: uuid.UUID) -> dict[str, Any]:
        payload = _envelope(command_id, {"domain": domain, "official": True}, None)
        return (await self._json(await self._client.post("/api/official-domains", json=payload)))["result"]

    async def task_question(self, task_id: uuid.UUID) -> dict[str, Any] | None:
        return (await self._json(await self._client.get(f"/api/tasks/{task_id}/question")))["data"]

    async def tasks(self, limit: int) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/tasks", params={"limit": limit})))["items"]

    async def profiles(self) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/profiles")))["items"]

    async def profile_run(self, profile_id: uuid.UUID, *, revision: str, command_id: uuid.UUID) -> dict[str, Any]:
        response = await self._client.post(f"/api/profiles/{profile_id}/run", json=_envelope(command_id, {}, revision))
        return (await self._json(response))["result"]

    async def findings(self, status: str | None, limit: int) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit, **({"status": status} if status else {})}
        return (await self._json(await self._client.get("/api/findings", params=params)))["items"]

    async def jobs(self) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/jobs")))["items"]

    async def setup(self) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/setup")))["items"]

    async def credentials(self) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/credentials")))["data"]["items"]

    async def sources(self) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/sources")))["data"]["items"]

    async def bridge_urls(self) -> list[str]:
        return (await self._json(await self._client.get("/api/bridge-urls")))["data"]["items"]

    async def create_credential(self, *, provider: str, label: str, secret: str, endpoint_policy_id: uuid.UUID,
                                command_id: uuid.UUID) -> dict[str, Any]:
        response = await self._client.post("/api/credentials", json={
            "schema_version": "0.2", "command_id": str(command_id), "expected_revision": None,
            "provider": provider, "kind": "bridge", "zone": "owner", "endpoint_policy_id": str(endpoint_policy_id),
            "secret": secret, "label": label,
        })
        return (await self._json(response))["data"]

    async def create_source(self, *, credential_id: uuid.UUID, base_url: str, endpoint_policy_id: uuid.UUID,
                            aliases: list[str]) -> dict[str, Any]:
        response = await self._client.post("/api/sources", json={
            "schema_version": "0.2", "credential_id": str(credential_id), "kind": "bridge",
            "base_url": base_url, "endpoint_policy_id": str(endpoint_policy_id), "protocol": "openai_chat",
            "model_aliases": aliases, "capabilities": ["llm.free"],
        })
        return (await self._json(response))["data"]

    async def source_enable(self, source_id: uuid.UUID, *, revision: str, enabled: bool) -> dict[str, Any]:
        response = await self._client.patch(f"/api/sources/{source_id}", json={
            "schema_version": "0.2", "expected_revision": revision, "manual_enabled": enabled,
        })
        return (await self._json(response))["data"]

    async def source_check(self, source_id: uuid.UUID) -> dict[str, Any]:
        return (await self._json(await self._client.post(f"/api/sources/{source_id}/check")))["data"]

    async def notifications(self) -> dict[str, Any]:
        return (await self._json(await self._client.get("/api/settings/notifications")))["data"]

    async def keyscan_findings(self, limit: int) -> dict[str, Any]:
        return await self._json(await self._client.get("/api/keyscan/findings", params={"limit": limit}))

    async def parsers_finds(self, limit: int, *, offset: int = 0, source: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if offset:
            params["offset"] = offset
        if source:
            params["source"] = source
        return await self._json(await self._client.get("/api/researchers/finds", params=params))

    async def parsers_summary(self) -> dict[str, Any]:
        return await self._json(await self._client.get("/api/researchers/summary"))

    async def services(self) -> dict[str, Any]:
        return await self._json(await self._client.get("/api/services"))

    async def notifications_patch(self, *, values: dict[str, Any], revision: str, command_id: uuid.UUID) -> dict[str, Any]:
        response = await self._client.patch("/api/settings/notifications", json={
            "schema_version": "0.2", "command_id": str(command_id), "expected_revision": revision, "payload": values,
        })
        return (await self._json(response))["result"]

    async def credential_enable(self, credential_id: uuid.UUID, *, revision: str, enabled: bool) -> dict[str, Any]:
        response = await self._client.patch(
            f"/api/credentials/{credential_id}", json={"schema_version": "0.2", "expected_revision": revision, "manual_enabled": enabled}
        )
        return (await self._json(response))["data"]

    async def usage(self, period: str) -> dict[str, Any]:
        return await self._json(await self._client.get("/api/usage", params={"range": period, "bucket": "day"}))

    async def budget(self) -> dict[str, Any]:
        return await self._json(await self._client.get("/api/budget"))

    async def budget_patch(
        self, *, limit_usd: str | None, enabled: bool, revision: str, command_id: uuid.UUID
    ) -> dict[str, Any]:
        response = await self._client.patch(
            "/api/budget/paid_global",
            json=_envelope(command_id, {"limit_usd": limit_usd, "enabled": enabled}, revision),
        )
        return (await self._json(response))["result"]

    async def verify_requests(self) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/verify/requests")))["items"]

    async def patches(self) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get("/api/patches")))["items"]

    async def patch(self, patch_id: uuid.UUID) -> dict[str, Any]:
        return (await self._json(await self._client.get(f"/api/patches/{patch_id}")))["data"]

    async def patch_decide(self, patch_id: uuid.UUID, *, accept: bool, revision: str, command_id: uuid.UUID) -> dict[str, Any]:
        response = await self._client.post(
            f"/api/patches/{patch_id}/decision", json=_envelope(command_id, {"decision": "accept" if accept else "reject"}, revision)
        )
        return (await self._json(response))["result"]

    async def claim_trust(self) -> dict[str, Any]:
        return await self._json(await self._client.get("/api/settings/claim-trust"))

    async def claim_trust_patch(self, *, mode: str, revision: str, command_id: uuid.UUID) -> dict[str, Any]:
        response = await self._client.patch(
            "/api/settings/claim-trust", json=_envelope(command_id, {"mode": mode}, revision)
        )
        return (await self._json(response))["result"]

    async def finding(self, finding_id: uuid.UUID) -> dict[str, Any]:
        return (await self._json(await self._client.get(f"/api/findings/{finding_id}")))["data"]

    async def finding_patch(
        self, finding_id: uuid.UUID, *, revision: str, command_id: uuid.UUID, payload: dict[str, Any]
    ) -> dict[str, Any]:
        response = await self._client.patch(f"/api/findings/{finding_id}", json=_envelope(command_id, payload, revision))
        return (await self._json(response))["result"]

    async def stop(self, command_id: uuid.UUID) -> dict[str, Any]:
        return (await self._json(await self._client.post("/api/system/stop", json=_envelope(command_id, {}, None))))["result"]

    async def resume(self, barrier_id: str, *, revision: str, command_id: uuid.UUID) -> dict[str, Any]:
        response = await self._client.post(
            "/api/system/resume", json=_envelope(command_id, {"barrier_id": barrier_id}, revision)
        )
        return (await self._json(response))["result"]

    # ---- 2b: сессии чата и согласования ----

    async def sessions(self, limit: int, archive: str = "active") -> list[dict[str, Any]]:
        # API сессий живёт под /api/v1/royal (routes/royal.py) и отдаёт {"sessions": [...], "more": bool}.
        return (await self._json(await self._client.get(
            "/api/v1/royal/sessions", params={"limit": limit, "archive": archive}
        )))["sessions"]

    async def session_messages(self, session_id: uuid.UUID, limit: int) -> dict[str, Any]:
        return await self._json(await self._client.get(
            f"/api/v1/royal/sessions/{session_id}/messages", params={"limit": limit}
        ))

    async def session_send(self, session_id: uuid.UUID, text: str, command_id: uuid.UUID) -> dict[str, Any]:
        # Durable-команда: идемпотентна по command_id, ответ модели приходит позже
        # (GET .../commands/{id} или следующее открытие сессии).
        return await self._json(await self._client.post(
            f"/api/v1/royal/sessions/{session_id}/commands",
            json={"command_id": str(command_id), "text": text},
        ))

    async def current_session(self) -> uuid.UUID | None:
        raw = (await self._json(await self._client.get("/api/owner/current-session")))["session_id"]
        return None if raw is None else uuid.UUID(str(raw))

    async def set_current_session(self, session_id: uuid.UUID | None) -> uuid.UUID | None:
        raw = (await self._json(await self._client.put(
            "/api/owner/current-session", json={"session_id": None if session_id is None else str(session_id)}
        )))["session_id"]
        return None if raw is None else uuid.UUID(str(raw))

    async def approvals(self, status: str, limit: int) -> list[dict[str, Any]]:
        return (await self._json(await self._client.get(
            "/api/approvals", params={"status": status, "limit": limit}
        )))["items"]

    async def approval_decide(
        self, approval_id: uuid.UUID, *, decision: str, revision: str, command_id: uuid.UUID
    ) -> dict[str, Any]:
        response = await self._client.post(
            f"/api/approvals/{approval_id}/decision", json=_envelope(command_id, {"decision": decision}, revision)
        )
        return (await self._json(response))["result"]
