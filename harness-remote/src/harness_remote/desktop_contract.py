"""Python reference validator for `bridge-contract.json` (`v2`) & `contract-rules.json` (`B3`, `B6`, `B7`, `N1`, `N3`).

Contract 4 (0.1.4.6): `cycle.grant` / `cycle.start` take `{text, approval, phase, budget{seconds|steps}?, model?}` and mirror
`harness-app/src/shared/cycle-launch.ts` + `contract.ts::validateOperationParams` (same rules file, same error codes).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sqwidix.secret_paths import is_secret_path, is_vcs_or_config_path

ROOT = Path(__file__).resolve().parents[3]
CONTRACT_PATH = ROOT / "harness-app" / "src" / "shared" / "bridge-contract.json"
RULES_PATH = ROOT / "harness-app" / "src" / "shared" / "contract-rules.json"

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
REV_RE = re.compile(r"^(?:[0-9]{1,18}|[A-Za-z0-9._:-]{1,64})$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
CYCLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
# Mirrors `cycle-launch.ts::MODEL_ID_RE` (a model id or an LLM profile id; `inherit` keeps the configured profile).
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
MODEL_INHERIT = "inherit"
CYCLE_LAUNCH_OPS = ("cycle.start", "cycle.grant")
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


def _text_limit(spec: dict[str, Any], rules: dict[str, Any]) -> int:
    rule = (spec.get("paramRules") or {}).get("text", "")
    if isinstance(rule, str) and rule.startswith("text:"):
        return int(rule.split(":", 1)[1])
    return int(rules["limits"]["maxGoalChars"])


def parse_approval_mode(value: Any, rules: dict[str, Any] | None = None) -> str:
    """`never` and the old permission names are refused as `unknown_permission` (as `cycle-launch.ts::parseApprovalMode`)."""
    modes = (rules or load_rules())["enums"]["approval"]
    if not isinstance(value, str) or value not in modes:
        raise DesktopContractError("invalid_request", "unknown_permission", f"approval must be one of {', '.join(modes)}")
    return value


def parse_cycle_phase(value: Any, rules: dict[str, Any] | None = None) -> str:
    phases = (rules or load_rules())["enums"]["phase"]
    if not isinstance(value, str) or value not in phases:
        raise DesktopContractError("invalid_request", "invalid_param", f"phase must be one of {', '.join(phases)}")
    return value


def parse_cycle_budget(value: Any, rules: dict[str, Any] | None = None) -> dict[str, int]:
    """A20: only `seconds` and `steps` integers; any token limit is refused."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise DesktopContractError("invalid_request", "invalid_param", "budget: object {seconds?, steps?} expected")
    limits = (rules or load_rules())["limits"]
    maxima = {"seconds": int(limits["maxBudgetSeconds"]), "steps": int(limits["maxBudgetSteps"])}
    out: dict[str, int] = {}
    for key, raw in value.items():
        if key not in maxima:
            msg = ("budget: token limits are rejected (A20): only seconds and steps" if re.search("token", str(key), re.I)
                   else f"budget: unknown field {key}; only seconds and steps")
            raise DesktopContractError("invalid_request", "invalid_param", msg)
        if raw is None:
            continue
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1 or raw > maxima[key]:
            raise DesktopContractError("invalid_request", "invalid_param", f"budget.{key}: integer 1..{maxima[key]} expected")
        out[key] = raw
    return out


def parse_model_choice(value: Any) -> str | None:
    if value is None or value == MODEL_INHERIT:
        return None
    if not isinstance(value, str) or not MODEL_ID_RE.match(value):
        raise DesktopContractError("invalid_request", "invalid_param", "model: inherit or a model/profile id expected")
    return value


def normalize_launch_params(params: dict[str, Any], rules: dict[str, Any] | None = None, *, max_text: int = 20000) -> dict[str, Any]:
    """Mirror of `cycle-launch.ts::normalizeLaunchParams` (validated, canonical launch draft)."""
    rules = rules or load_rules()
    text = params.get("text")
    if not isinstance(text, str) or not text.strip() or "\0" in text or len(text.encode("utf-8")) > max_text:
        raise DesktopContractError("invalid_request", "invalid_param", f"text: non-empty text up to {max_text} bytes expected")
    approval = parse_approval_mode(params.get("approval"), rules)
    phase = parse_cycle_phase(params.get("phase"), rules)
    budget = parse_cycle_budget(params.get("budget"), rules)
    if "model" in params and params["model"] is None:
        raise DesktopContractError("invalid_request", "invalid_param", "model: inherit or a model/profile id expected")
    model = parse_model_choice(params.get("model"))
    if "resume" in params and not isinstance(params["resume"], bool):
        raise DesktopContractError("invalid_request", "invalid_param", "resume: boolean expected")
    if "cycle" in params and (not isinstance(params["cycle"], str) or not CYCLE_ID_RE.match(params["cycle"])):
        raise DesktopContractError("invalid_request", "invalid_param", "cycle: cycle id expected")
    out: dict[str, Any] = {"text": text.strip(), "approval": approval, "phase": phase, "budget": budget}
    if model:
        out["model"] = model
    return out


def permission_for_launch(approval: str, phase: str) -> str:
    """Sidecar permission derived in main (`cycle-launch.ts::permissionForLaunch`): the rights of the access mode.

    The phase does not lower it: with `phase=plan` the sidecar plans read-only and opens the build run
    only after the owner approves the plan (owner decision 2026-12-19: approve → implementation).
    """
    return "full" if approval == "ultra" else "ask"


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
    # B3, fail-closed first (as `ipc.ts::parseOpPayload`): a granted op without a bound folder is refused before fields.
    if req_type != "confirm.request" and spec.get("grant") and spec.get("folder") == "required" and folder_id is None:
        raise DesktopContractError("forbidden", "folder_required", f"{op}: a bound folder is required")

    if raw.get("permission") is not None:
        if not spec.get("permission"):
            raise DesktopContractError("invalid_request", "invalid_request", f"{op} does not accept permission")
        if raw["permission"] not in rules["enums"]["permission"]:
            raise DesktopContractError("invalid_request", "unknown_permission", "invalid permission mode")

    if op in CYCLE_LAUNCH_OPS:
        # Contract 4: no form fields (goal/role/preset/permission/...), no SSH fields, no token budgets.
        for f_key in rules["forbiddenCycleStartFields"]:
            if f_key in params:
                raise DesktopContractError("invalid_request", "unexpected_param", f"{op}: parameter {f_key} is forbidden")

    accepted = set(spec.get("params", [])) | set(spec.get("optionalParams", []))
    for k in params:
        if k not in accepted:
            raise DesktopContractError("invalid_request", "unexpected_param", f"{op}: parameter {k} is not accepted")
    for k in spec.get("params", []):
        if k not in params and not (k == "permission" and raw.get("permission") is not None):
            if op in CYCLE_LAUNCH_OPS and k == "approval":
                raise DesktopContractError("invalid_request", "unknown_permission", "approval: missing")
            raise DesktopContractError("invalid_request", "invalid_param", f"{k}: missing")
    if op in CYCLE_LAUNCH_OPS:
        normalize_launch_params(params, rules, max_text=_text_limit(spec, rules))

    if req_type != "confirm.request":
        if spec.get("folder") == "required" and folder_id is None:
            raise DesktopContractError("forbidden", "folder_required", f"{op}: a bound folder is required")
        if spec.get("grant"):
            raise DesktopContractError("forbidden", "grant_missing", f"{op}: grant required")
        if spec.get("confirmation") == "native" and raw.get("confirmationId") is None:
            raise DesktopContractError("forbidden", "confirmation_required", f"{op}: native confirmation required")

    return dict(raw)
