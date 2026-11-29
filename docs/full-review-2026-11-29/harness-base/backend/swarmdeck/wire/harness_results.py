"""Wire DTO результата прогона harness (B1): манифест файлов, удаления и дескриптор скачивания.

Манифест — канонический `harness.workspace_manifest` (единственная реализация). `download.remote_path` —
путь относительно рабочего корня узла; секретов и абсолютных путей сервера в ответе нет.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr

from swarmdeck.wire.harness_workspace import ManifestItem
from swarmdeck.wire.types import ID


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ResultDownload(_Strict):
    version: Literal[1] = 1
    node_id: ID
    remote_path: StrictStr


class RunResultView(_Strict):
    run_id: ID
    task_id: ID
    server_id: ID
    input_revision: StrictStr
    input_digest: StrictStr
    result_digest: StrictStr
    files_count: StrictInt
    total_bytes: StrictInt
    files: list[ManifestItem]
    deleted: list[StrictStr]
    download: ResultDownload


class RunResultEnvelope(_Strict):
    schema_version: Literal["0.2"] = "0.2"
    data: RunResultView
