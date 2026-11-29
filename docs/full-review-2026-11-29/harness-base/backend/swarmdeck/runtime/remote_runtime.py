"""Удалённый `ContainerRuntime`: процесс swarmdeck не имеет доступа к Docker, а просит об этом службу хоста (hostctl, root).

Транспорт — Unix-сокет `sandbox.sock` (права 0660, группа службы). Спецификацию собирает и проверяет процесс (guard B44), службы
проверяют её ещё раз и сверяют с политикой хоста (образ, сеть, корень рабочих каталогов); ответы содержат только коды и ссылки."""

from __future__ import annotations

from dataclasses import fields
from pathlib import Path
from typing import Any

import httpx

from swarmdeck.runtime.containers import (
    ContainerCommandTimeout,
    ContainerRuntime,
    ContainerRuntimeError,
    ContainerState,
    SandboxMount,
    SandboxSpec,
)
from swarmdeck.services.recovery import ContainerInfo

_SPEC_FIELDS = {f.name for f in fields(SandboxSpec)}
_MOUNT_FIELDS = {f.name for f in fields(SandboxMount)}
_TUPLES = {"internal_networks", "cap_drop", "cap_add", "security_opts", "devices", "argv"}


def spec_to_json(spec: SandboxSpec) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in fields(spec):
        value = getattr(spec, f.name)
        if f.name == "workroot":
            value = str(value)
        elif f.name == "mounts":
            value = [{"kind": m.kind, "source": None if m.source is None else str(m.source), "target": m.target, "read_only": m.read_only} for m in value]
        elif f.name in _TUPLES:
            value = list(value)
        out[f.name] = value
    return out


def spec_from_json(raw: Any) -> SandboxSpec:
    """Строгий разбор: лишние и недостающие поля — ошибка; типы значений проверяет guard при запуске."""
    if not isinstance(raw, dict) or set(raw) - _SPEC_FIELDS:
        raise ValueError("spec fields")
    values = dict(raw)
    try:
        values["workroot"] = Path(values["workroot"])
        mounts = []
        for item in values["mounts"]:
            if not isinstance(item, dict) or set(item) - _MOUNT_FIELDS:
                raise ValueError("mount fields")
            mounts.append(SandboxMount(item["kind"], None if item.get("source") is None else Path(item["source"]), item["target"], bool(item.get("read_only", False))))
        values["mounts"] = tuple(mounts)
        for name in _TUPLES & set(values):
            if not isinstance(values[name], list):
                raise ValueError(name)
            values[name] = tuple(values[name])
        return SandboxSpec(**values)
    except (KeyError, TypeError) as exc:
        raise ValueError("spec shape") from exc


class RemoteContainerRuntime(ContainerRuntime):
    def __init__(self, socket_path: str | None = None, *, client: httpx.AsyncClient | None = None, timeout_s: float = 60.0) -> None:
        self._client = client or httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=socket_path), base_url="http://sandbox", timeout=timeout_s
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._client.post(path, json=body)
        except httpx.ConnectError as exc:
            raise ContainerRuntimeError("служба песочниц недоступна") from exc  # до службы запрос не дошёл: эффекта нет
        except httpx.TransportError as exc:
            # запрос мог дойти и исполниться, а ответ потерян: исход неизвестен (таймаут, обрыв чтения, разрыв соединения)
            raise ContainerCommandTimeout("исход запроса к службе песочниц неизвестен") from exc
        except httpx.HTTPError as exc:
            raise ContainerRuntimeError("служба песочниц недоступна") from exc
        if response.status_code == 504:
            raise ContainerCommandTimeout("docker CLI превысил срок ожидания")
        if response.status_code != 200:
            raise ContainerRuntimeError(f"служба песочниц отказала (HTTP {response.status_code})")
        try:
            data = response.json()
        except ValueError as exc:
            raise ContainerRuntimeError("служба песочниц вернула не JSON") from exc
        if not isinstance(data, dict):
            raise ContainerRuntimeError("служба песочниц вернула некорректный ответ")
        return data

    async def start(self, spec: SandboxSpec) -> str:
        ref = (await self._post("/start", {"spec": spec_to_json(spec)})).get("ref")
        if not isinstance(ref, str):
            raise ContainerRuntimeError("служба песочниц не вернула ссылку")
        return ref

    async def inspect(self, ref: str) -> ContainerState:
        data = await self._post("/inspect", {"ref": ref})
        status, code = data.get("status"), data.get("exit_code")
        if status not in {"created", "running", "exited", "oom", "missing"} or (code is not None and (isinstance(code, bool) or not isinstance(code, int))):
            raise ContainerRuntimeError("служба песочниц вернула некорректное состояние")
        return ContainerState(status, code)

    async def kill(self, ref: str) -> bool:
        return (await self._post("/kill", {"ref": ref})).get("ok") is True

    async def remove(self, ref: str) -> bool:
        return (await self._post("/remove", {"ref": ref})).get("ok") is True

    async def list_by_label(self, label: str) -> list[ContainerInfo]:
        items = (await self._post("/list", {"label": label})).get("containers")
        if not isinstance(items, list):
            raise ContainerRuntimeError("служба песочниц вернула некорректный инвентарь")
        try:
            return [ContainerInfo(str(item["ref"]), item.get("run_id")) for item in items]
        except (KeyError, TypeError) as exc:
            raise ContainerRuntimeError("служба песочниц вернула некорректный инвентарь") from exc

    async def logs_tail(self, ref: str, max_bytes: int) -> str:
        text = (await self._post("/logs", {"ref": ref, "max_bytes": max_bytes})).get("text")
        if not isinstance(text, str):
            raise ContainerRuntimeError("служба песочниц вернула некорректные логи")
        return text
