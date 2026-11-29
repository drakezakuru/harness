"""Wire DTO реестра рабочих снимков harness (A2): register-команда, статус, transport descriptor v1.

Манифест разбирает и канонизирует единственная реализация `harness.workspace_manifest`
(локальная зависимость); здесь нет второго сериализатора. Digest — «голый» lower-hex SHA256
канонических байт (как в `register_payload` клиента), а не Wire `Digest` с префиксом.
"""

from __future__ import annotations

from typing import Any, Literal

from harness.workspace_manifest import MAX_ENTRIES, ManifestError, parse_entries
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr, field_validator

from swarmdeck.wire.types import ID, Revision

# Один манифест до 20 000 файлов; обычный предел команды (256 КиБ) для него мал.
MAX_REGISTER_BODY_BYTES = 16 * 1024 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ManifestItem(_Strict):
    path: StrictStr
    size: StrictInt
    sha256: StrictStr
    mode: StrictInt


class RegisterUploadPayload(_Strict):
    server_id: ID
    manifest_sha256: StrictStr
    files_count: StrictInt
    total_bytes: StrictInt
    manifest: list[ManifestItem]

    @field_validator("manifest")
    @classmethod
    def _canonical(cls, items: list[ManifestItem]) -> list[ManifestItem]:
        """Порядок файлов не влияет ни на digest, ни на hash команды: хранится канонический порядок."""
        if len(items) > MAX_ENTRIES:
            raise ValueError("too_many_entries")
        try:
            entries = parse_entries(item.model_dump() for item in items)
        except ManifestError as exc:
            raise ValueError(str(exc)) from None
        return [ManifestItem(**entry.as_dict()) for entry in entries]

    def manifest_dicts(self) -> list[dict[str, Any]]:
        return [item.model_dump() for item in self.manifest]


class TransportDescriptor(_Strict):
    """Server-issued descriptor v1: без секретов; ключ — только непрозрачное имя resolver."""

    version: Literal[1] = 1
    node_id: ID
    host: StrictStr
    user: StrictStr
    port: StrictInt
    fingerprint: StrictStr
    staging_locator: StrictStr
    staging_id: StrictStr
    credential_resolver: StrictStr


class UploadStatus(_Strict):
    upload_id: ID
    revision: Revision
    server_id: ID
    state: Literal["registered", "staging", "verifying", "verified", "active", "failed", "expired"]
    staging_id: StrictStr
    manifest_sha256: StrictStr
    verified_manifest_sha256: StrictStr | None
    files_count: StrictInt
    total_bytes: StrictInt
    workspace_revision: StrictStr | None
    error_code: StrictStr | None


class EmptyPayload(_Strict):
    """verify/activate: клиент ничего не сообщает — digest и набор файлов определяет сервер."""


class UploadStatusEnvelope(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    data: UploadStatus
