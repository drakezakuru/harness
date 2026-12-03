"""Python reference validator for `bridge-contract.json` (`v2`) & `contract-rules.json` (`B3`, `B6`, `B7`, `N1`, `N3`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from harness.secret_paths import is_secret_path, is_vcs_or_config_path

ROOT = Path(__file__).resolve().parents[3]
CONTRACT_PATH = ROOT / "harness-app" / "src" / "shared" / "bridge-contract.json"
RULES_PATH = ROOT / "harness-app" / "src" / "shared" / "contract-rules.json"

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
REV_RE = re.compile(r"^(?:[0-9]{1,18}|[A-Za-z0-9._:-]{1,64})$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CYCLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
AGENT_RE = re.compile(r"^(?:root(?:\.[0-9]+)*|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")


class DesktopContractError(ValueError):
    def __init__(self, category: str, code: str, message: str) -> None:
        super().__init__(message)
        self.category = category
        self.code = code


def load_contract() -> dict[str, Any]:
    data = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    if data.get("version") != 2:
        raise DesktopContractError("protocol", "invalid_contract", f"unsupported version: {data.get('version')}")
    return data


def load_rules() -> dict[str, Any]:
    return json.loads(RULES_PATH.read_text(encoding="utf-8"))


def safe_rel_path(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    if len(value.encode("utf-8")) > 1024:
        return False
    if any(ord(ch) < 0x20 for ch in value):
        return False
    if "\\" in value or value.startswith("/") or ":" in value:
        return False
    parts = value.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    if is_secret_path(value) or is_vcs_or_config_path(value):
        return False
    return True


def validate_rpc_request(raw: Any) -> dict[str, Any]:
    """Reference validator matching `ipc.ts::parseRequest` + `bridge.ts::run` boundary checks."""
    contract = load_contract()
    rules = load_rules()
    if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
        raise DesktopContractError("invalid_request", "invalid_request", "request must be an object with a type")
    req_type = raw["type"]

    if req_type in ("app.info", "folder.choose", "folder.list", "auth.requestUnlock", "auth.clear", "auth.state"):
        extra = set(raw) - {"type"}
        if extra:
            raise DesktopContractError("invalid_request", "invalid_request", f"unexpected field {sorted(extra)[0]}")
        return dict(raw)
    if req_type == "auth.set":
        raise DesktopContractError("invalid_request", "invalid_request", "auth.set from renderer is disabled")
    if req_type == "folder.forget":
        if set(raw) != {"type", "folderId"} or not isinstance(raw.get("folderId"), str) or not UUID_RE.match(raw["folderId"]):
            raise DesktopContractError("invalid_request", "invalid_request", "folderId: uuid expected")
        return dict(raw)
    if req_type == "stream.stop":
        if set(raw) != {"type", "streamId"} or not isinstance(raw.get("streamId"), str) or not UUID_RE.match(raw["streamId"]):
            raise DesktopContractError("invalid_request", "invalid_request", "streamId: uuid expected")
        return dict(raw)

    if req_type not in ("invoke", "stream.start", "confirm.request"):
        raise DesktopContractError("invalid_request", "invalid_request", "unknown request type")

    op = raw.get("op")
    if not isinstance(op, str) or op not in contract["operations"]:
        raise DesktopContractError("invalid_request", "unknown_operation", "operation is not allowlisted")
    spec = contract["operations"][op]

    allowed_fields = {"type", "op", "params", "folderId"}
    if req_type in ("invoke", "stream.start"):
        allowed_fields |= {"confirmationId", "permission"}
    extra = set(raw) - allowed_fields
    if extra:
        raise DesktopContractError("invalid_request", "invalid_request", f"unexpected field {sorted(extra)[0]}")

    if req_type in ("invoke", "stream.start"):
        wants_stream = req_type == "stream.start"
        if wants_stream != (spec["kind"] == "stream"):
            raise DesktopContractError("invalid_request", "invalid_request", "stream vs invoke mismatch")

    params = raw.get("params", {})
    if not isinstance(params, dict):
        raise DesktopContractError("invalid_request", "invalid_request", "params must be a plain object")

    folder_id = raw.get("folderId")
    if folder_id is not None:
        if spec.get("folder") == "none":
            raise DesktopContractError("invalid_request", "invalid_request", f"{op} does not accept folderId")
        if not isinstance(folder_id, str) or not UUID_RE.match(folder_id):
            raise DesktopContractError("invalid_request", "invalid_request", "folderId: uuid expected")

    if raw.get("permission") is not None:
        if not spec.get("permission"):
            raise DesktopContractError("invalid_request", "invalid_request", f"{op} does not accept permission")
        if raw["permission"] not in rules["enums"]["permission"]:
            raise DesktopContractError("invalid_request", "unknown_permission", "invalid permission mode")

    if op in ("cycle.start", "cycle.grant"):
        for f_key in rules["forbiddenCycleStartFields"]:
            if f_key in params:
                raise DesktopContractError("invalid_request", "unexpected_param", f"{op}: parameter {f_key} is forbidden")
        perm = raw.get("permission") if raw.get("permission") is not None else params.get("permission")
        if perm not in rules["enums"]["permission"]:
            raise DesktopContractError("invalid_request", "unknown_permission", "invalid permission mode")

    accepted = set(spec.get("params", [])) | set(spec.get("optionalParams", []))
    for k in params:
        if k not in accepted:
            raise DesktopContractError("invalid_request", "unexpected_param", f"{op}: parameter {k} is not accepted")
    for k in spec.get("params", []):
        if k not in params and not (k == "permission" and raw.get("permission") is not None):
            raise DesktopContractError("invalid_request", "invalid_param", f"{k}: missing")

    if req_type != "confirm.request":
        if spec.get("folder") == "required" and folder_id is None:
            raise DesktopContractError("forbidden", "folder_required", f"{op}: a bound folder is required")
        if spec.get("grant"):
            raise DesktopContractError("forbidden", "grant_missing", f"{op}: grant required")
        if spec.get("confirmation") == "native" and raw.get("confirmationId") is None:
            raise DesktopContractError("forbidden", "confirmation_required", f"{op}: native confirmation required")

    return dict(raw)
