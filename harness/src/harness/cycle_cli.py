"""Local CLI adapters for durable cycle artifacts. Never constructs model dependencies."""

from __future__ import annotations

import argparse
import hmac
import json
import re
import sys
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from harness.client_session import EXIT_CONFLICT, EXIT_OK, EXIT_PARTIAL, EXIT_USAGE
from harness.config import ConfigError, load
from harness.cycle import (
    CycleBusy,
    CycleProtocolError,
    CycleRegistry,
    EventLedger,
    GlobalCycleRegistry,
)
from harness.cycle_export import export_cycle
from harness.cycle_protocol import VALID_EVENTS
from harness.diagnostics import build_diagnostic_bundle
from harness.port import ToolError
from harness.rollback import (
    JournalChanges,
    apply_rollback,
    diff_cycle,
    preview_rollback,
    read_cycle_changes,
    validate_cycle_relpath,
)
from harness.rewind import History, apply as apply_rewind, proof as rewind_proof
from harness.safety import redact
from harness.secret_paths import is_secret_path, is_vcs_or_config_path
from harness.snapshot import SnapshotManifest, create_snapshot, read_snapshot_metadata
from harness.write_journal import WriteJournal


class _CommandError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _locations(args: argparse.Namespace, *, needs_workspace: bool) -> tuple[Path, Path]:
    cfg = load(args.config) if args.config or args.state_dir is None or (needs_workspace and args.workspace is None) else None
    workspace = Path(args.workspace or (cfg.workspace.root if cfg else ".")).expanduser().resolve()
    state_dir = Path(args.state_dir or cfg.session.dir).expanduser().resolve()
    if needs_workspace and not workspace.is_dir():
        raise _CommandError("workspace_not_found", "workspace directory not found")
    return workspace, state_dir


def _cycle_directory(registry: CycleRegistry, cycle_id: str) -> Path:
    alternatives = []
    if not registry.state_dir.is_relative_to(registry.project_root):
        readonly = CycleRegistry(registry.project_root, state_dir=registry.state_dir, read_only=True)
        alternatives.append(readonly.cycle_dir(cycle_id))
    try:
        alternatives.append(registry.cycle_dir(cycle_id))
    except CycleProtocolError:
        if not any(path.is_dir() for path in alternatives):
            raise
        # A valid read-only cycle has no dependency on the writable artifact tree.
    found = [path for path in alternatives if path.is_dir()]
    if not found:
        raise _CommandError("cycle_not_found", "cycle artifact directory not found")
    if len(found) != 1:
        raise _CommandError("cycle_ambiguous", "cycle ID exists in both workspace and host state")
    return found[0]


def _object_option(raw: str | None, *, expected: bool = False) -> dict:
    if raw is None:
        return {}
    if len(raw) > 65536:
        raise _CommandError("invalid_param", "rollback map exceeds the size limit")

    def unique(pairs: list[tuple[str, Any]]) -> dict:
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        values = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise _CommandError("invalid_param", "invalid rollback JSON object") from exc
    if not isinstance(values, dict):
        raise _CommandError("invalid_param", "rollback option must be a JSON object")
    for path, value in values.items():
        validate_cycle_relpath(path)
        if is_secret_path(path) or is_vcs_or_config_path(path):
            raise _CommandError("invalid_param", "rollback option contains a protected path")
        if expected:
            valid = value is None or (isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value))
        else:
            valid = value in ("restore", "revert_agent", "keep_current")
        if not valid:
            raise _CommandError("invalid_param", "invalid rollback option value")
    return values


def _ledger_events(cycle_dir: Path, cycle_id: str) -> list[dict[str, Any]]:
    return [record for record in EventLedger(cycle_dir).read_from()
            if record.get("cycle") == cycle_id and isinstance(record.get("event"), str)
            and record["event"] in VALID_EVENTS]


def _safe_file(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        validate_cycle_relpath(value)
    except ToolError:
        return None
    return value if not (is_secret_path(value) or is_vcs_or_config_path(value)) else None


def _safe_identifier(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value) else ""


def _report_content(workspace: Path, cycle_dir: Path, cycle_id: str, args: argparse.Namespace) -> str:
    events = _ledger_events(cycle_dir, cycle_id)
    summary = f"Cycle {cycle_id}: no final summary recorded"
    files = {write.path.as_posix() for write in read_cycle_changes(cycle_dir).writes}
    findings: dict[str, dict] = {}
    evidence: dict[str, dict] = {}
    not_checked: list[str] = []
    for record in events:
        name = record["event"]
        if name == "finished" and isinstance(record.get("summary"), str):
            summary = record["summary"]
        if name in {"finished", "stage.finished"}:
            if isinstance(record.get("files"), list):
                files.update(path for raw in record["files"] if (path := _safe_file(raw)))
            if isinstance(record.get("not_checked"), list):
                not_checked.extend(value for value in record["not_checked"] if isinstance(value, str))
            if isinstance(record.get("evidence"), list):
                for item in record["evidence"]:
                    if not isinstance(item, dict) or not (check_id := _safe_identifier(item.get("check_id"))):
                        continue
                    evidence[check_id] = {
                        "check_id": check_id, "status": _safe_identifier(item.get("status")),
                        "exit_code": item["exit_code"] if type(item.get("exit_code")) is int else None,
                        "error_code": _safe_identifier(item.get("error_code")),
                        "artifact_id": _safe_identifier(item.get("artifact_id")),
                    }
        if name == "findings" and isinstance(record.get("findings"), list):
            for item in record["findings"]:
                if not isinstance(item, dict) or not (fid := _safe_identifier(item.get("finding_id"))):
                    continue
                path = _safe_file(item.get("file"))
                line = item.get("line_start")
                if item.get("file") and path is None:
                    continue
                findings[fid] = {
                    "id": fid, "severity": _safe_identifier(item.get("severity")),
                    "location": f"{path}:{line}" if path and type(line) is int and line > 0 else (path or ""),
                    "summary": item["title"] if isinstance(item.get("title"), str) else "",
                }
    return export_cycle(
        Path(args.output).expanduser() if args.output else None, workspace=workspace,
        summary=summary, files=sorted(path for path in files if _safe_file(path)),
        findings=list(findings.values()), evidence=list(evidence.values()),
        not_checked=list(dict.fromkeys(not_checked)), fmt=args.format,
    )


def _diagnostics(args: argparse.Namespace, workspace: Path, state_dir: Path) -> dict[str, Any]:
    registry = GlobalCycleRegistry(state_dir)
    active = [{"cycle_id": item["cycle_id"], "folder_token": item["folder_token"], "status": item["status"]}
              for item in registry.list_active()]
    events = []
    if args.cycle:
        cycle_dir = _cycle_directory(CycleRegistry(workspace, state_dir=state_dir), args.cycle)
        for item in _ledger_events(cycle_dir, args.cycle)[-200:]:
            # Only lifecycle metadata; user prompts, arguments, paths and stderr aren't diagnostics.
            events.append({"event": item["event"], **{
                key: item[key] for key in ("seq", "step", "exit_code", "partial", "aborted")
                if type(item.get(key)) in (int, bool)
            }})
    bundle_id = f"diag-{uuid.uuid4().hex}"
    output = Path(args.output).expanduser() if args.output else state_dir / "diagnostics" / f"{bundle_id}.json"
    destination = build_diagnostic_bundle(
        output, workspace=workspace, status={"cycles": active, "requested_cycle": args.cycle},
        events=events, extra={"platform": sys.platform},
    )
    return {"type": "diagnostics.bundle", "id": bundle_id, "path": str(destination),
            "sizeBytes": destination.stat().st_size, "redacted": True}


def _cycle_command(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.cmd == "cycle" and args.cycle_cmd in {"ls", "stop-all"}:
        _, state_dir = _locations(args, needs_workspace=False)
        registry = GlobalCycleRegistry(state_dir)
        if args.cycle_cmd == "ls":
            return {"type": "cycle.ls", "cycles": registry.list_active()}, EXIT_OK
        if not args.reason or len(args.reason) > 200 or any(ord(c) < 32 for c in args.reason):
            raise _CommandError("invalid_param", "invalid stop reason")
        requests = registry.stop_all(reason=redact(args.reason))
        return {"type": "cycle.stopAll", "count": len(requests), "cycles": requests}, EXIT_OK

    workspace, state_dir = _locations(args, needs_workspace=True)
    if args.cmd == "diagnostics":
        return _diagnostics(args, workspace, state_dir), EXIT_OK
    operation, cycle_id = args.cycle_cmd, args.cycle
    registry = CycleRegistry(workspace, state_dir=state_dir, read_only=getattr(args, "read_only", False))
    if operation == "snapshot":
        with registry.guard_artifact_write():
            manifest = create_snapshot(workspace, registry.cycle_dir(cycle_id), cycle_id, read_only=args.read_only)
        return {"type": "cycle.snapshot", "cycle": cycle_id, "manifest": manifest.to_dict()}, EXIT_OK
    if operation in {"rollback", "rewind-points"}:
        with registry.guard_artifact_write():
            cdir = _cycle_directory(registry, cycle_id)
            authority = registry.write_authority(cycle_id)
            journal = WriteJournal(cdir, authority=authority)
            target = getattr(args, "target_write_seq", None)
            token = getattr(args, "preview_token", None)
            if operation == "rewind-points":
                history = History(journal)
                return {"type": "cycle.rewindPoints", "cycle": cycle_id, "points": history.points()}, EXIT_OK
            if journal.records or target is not None or token is not None:
                if not journal.records:
                    raise _CommandError("unsupported_target_write_seq", "historical rollback requires stored historical file versions")
                if target is not None and not re.fullmatch(r"0|[1-9][0-9]{0,9}", target):
                    raise _CommandError("invalid_param", "invalid historical write sequence")
                if cdir.is_relative_to(state_dir) and not cdir.is_relative_to(workspace):
                    raise _CommandError("rollback_read_only", "read-only cycles cannot be rewound")
                seq = int(target or 0)
                choices = _object_option(args.resolutions_json)
                expectations = _object_option(args.expected_current_json, expected=True)
                if not args.apply and (token is not None or args.resolutions_json is not None or args.expected_current_json is not None):
                    raise _CommandError("invalid_param", "proof, resolutions and expectations require --apply")
                selected = {validate_cycle_relpath(path) for path in args.path} if args.path else None
                history = History(journal)
                entries = history.preview(workspace, seq, selected)
                key = registry.preview_key(create=not args.apply)
                proof = rewind_proof(key, workspace, cycle_id, seq, history.revision, entries)
                if not args.apply:
                    return {"type": "cycle.rollbackPreview", "cycle": cycle_id, "targetWriteSeq": seq,
                            "previewToken": proof, "entries": [asdict(entry.item) for entry in entries]}, EXIT_OK
                if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token) or not hmac.compare_digest(token, proof):
                    return {"type": "error", "code": "rollback_preview_stale",
                            "message": "preview no longer matches this cycle, target, paths and file state"}, EXIT_CONFLICT
                result = apply_rewind(workspace, history, entries, choices, expectations)
                return {"type": "cycle.rollback", "cycle": cycle_id, "targetWriteSeq": seq,
                        "applied": [*result.restored, *result.deleted], **asdict(result)}, EXIT_CONFLICT if result.conflicts else EXIT_OK
    if operation == "export":
        cycle_dir = _cycle_directory(registry, cycle_id)
        content = _report_content(workspace, cycle_dir, cycle_id, args)
        return {"type": "cycle.export", "cycle": cycle_id, "format": args.format, "content": content}, EXIT_OK

    def load_changes():
        cycle_dir = _cycle_directory(registry, cycle_id)
        try:
            data = read_snapshot_metadata(cycle_dir)
        except ToolError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                raise _CommandError("cycle_not_found", "snapshot manifest not found") from exc
            raise
        if isinstance(data.get("files"), dict) and operation == "diff":
            return cycle_dir, data, None
        if isinstance(data.get("files"), dict):
            raise _CommandError("rollback_requires_journal", "legacy snapshots are available for diff only")
        manifest = SnapshotManifest.from_dict(data)
        if manifest.cycle_id != cycle_id:
            raise _CommandError("invalid_artifact", "snapshot cycle ID mismatch")
        return cycle_dir, manifest, read_cycle_changes(cycle_dir)

    if operation == "diff":
        _, manifest, changes = load_changes()
        from harness.rollback import JournalChanges

        return {"type": "cycle.diff", "cycle": cycle_id,
                "entries": diff_cycle(workspace, manifest, changes or JournalChanges())}, EXIT_OK

    choices = _object_option(args.resolutions_json)
    expectations = _object_option(args.expected_current_json, expected=True)
    if not args.apply and (args.resolutions_json is not None or args.expected_current_json is not None):
        raise _CommandError("invalid_param", "resolutions and expectations require --apply")
    targets = {validate_cycle_relpath(path) for path in args.path} if args.path else None
    if targets is not None and (choices.keys() | expectations.keys()) - targets:
        raise _CommandError("invalid_param", "rollback resolution is outside selected paths")
    with registry.guard_artifact_write():
        cycle_dir, manifest, changes = load_changes()
        if not args.apply:
            preview = preview_rollback(workspace, manifest, changes.writes, target_paths=targets,
                                       interrupted_paths=changes.interrupted_paths)
            return {"type": "cycle.rollbackPreview", "cycle": cycle_id, "entries": [asdict(item) for item in preview]}, EXIT_OK
        if cycle_dir.is_relative_to(state_dir) and not cycle_dir.is_relative_to(workspace):
            raise _CommandError("rollback_read_only", "cannot apply a rollback to a read-only cycle")
        if not changes.writes and not changes.interrupted_paths:
            raise _CommandError("rollback_requires_journal", "no journaled cycle changes to apply")
        result = apply_rollback(
            workspace, cycle_dir, manifest, changes.writes, resolutions=choices, target_paths=targets,
            interrupted_paths=changes.interrupted_paths, expected_current=expectations, require_expected=True,
        )
    return {"type": "cycle.rollback", "cycle": cycle_id, "applied": [*result.restored, *result.deleted],
            **asdict(result)}, EXIT_CONFLICT if result.conflicts else EXIT_OK


def run_cycle_command(args: argparse.Namespace, stdout, stderr) -> int:
    try:
        payload, code = _cycle_command(args)
    except _CommandError as exc:
        payload, code = {"type": "error", "code": exc.code, "message": str(exc)}, EXIT_USAGE
    except CycleBusy as exc:
        payload, code = {"type": "error", "code": "cycle_active", "message": str(exc)}, EXIT_CONFLICT
    except (ConfigError, CycleProtocolError, ValueError, TypeError, KeyError, ToolError, OSError) as exc:
        payload, code = {"type": "error", "code": "cycle_artifact_error", "message": redact(str(exc))}, EXIT_PARTIAL
    if args.json:
        print(json.dumps(payload, ensure_ascii=False), file=stdout)
    elif payload["type"] == "error":
        print(payload["message"], file=stderr)
    elif payload["type"] == "cycle.export":
        print(payload["content"], end="", file=stdout)
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=stdout)
    return code
