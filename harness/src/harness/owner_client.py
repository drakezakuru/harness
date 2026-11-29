"""Synchronous owner API client (server integration contract v1).

Only the established cookie/CSRF API is implemented. Session credentials live in
this instance, never in a config file. Login/session return public session
metadata; the csrf_token from SessionEnvelope is retained privately.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import urllib.error
import urllib.parse
import urllib.request
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from harness.check_catalog import (
    GIT_PRESETS,
    cleanup_keep,
    cleanup_preview_identity,
    deadline_s as check_deadline,
    observation_time,
    preset_name,
)
from harness.workspace_manifest import ManifestEntry, ManifestError, canonical_bytes, digest_of_bytes, parse_entries


class SwarmdeckClient(Protocol):
    """The existing control-plane interface, also implemented by injected adapters."""

    def server_status(self, server_id: str) -> dict[str, Any]: ...
    def worker_control(self, server_id: str, action: str) -> dict[str, Any]: ...
    def run_check_preset(self, server_id: str, preset: str) -> dict[str, Any]: ...
    def clean_staging(self, server_id: str, keep: int = 3) -> dict[str, Any]: ...  # server adapter: preview (+ execute=True)
    def steer_agent(self, session_or_task_id: str, agent_id: str, text: str) -> dict[str, Any]: ...


class OwnerClientError(RuntimeError):
    """Safe error summary; wire retryable is information, never a POST retry rule."""

    def __init__(
        self, *, status: int | None, code: str, retryable: bool = False,
        correlation_id: str | None = None, login_required: bool = False,
        outcome_unknown: bool = False,
    ) -> None:
        self.status = status
        self.code = code
        self.retryable = retryable
        self.correlation_id = correlation_id
        self.login_required = login_required
        self.outcome_unknown = outcome_unknown
        # Neither upstream messages/bodies nor request values are rendered.
        super().__init__("Owner API request failed" + (f" (HTTP {status})" if status else "")
                         + ("; login required" if login_required else "")
                         + ("; mutation outcome unknown" if outcome_unknown else ""))


UPLOAD_STATES = ("registered", "staging", "verifying", "verified", "active", "failed", "expired")


@dataclass(frozen=True)
class UploadStatus:
    """Registry view of one upload operation; `revision` is the decimal-string operation revision."""

    upload_id: str
    revision: str
    server_id: str
    state: str
    staging_id: str
    manifest_sha256: str
    verified_manifest_sha256: str | None
    files_count: int
    total_bytes: int
    workspace_revision: str | None
    error_code: str | None


@dataclass(frozen=True)
class UploadRegistration:
    """Register receipt: the status plus the server-issued transport descriptor (raw, validated by the transport)."""

    status: UploadStatus
    descriptor: dict[str, Any]
    replayed: bool


def _upload_status(data: Any) -> UploadStatus:
    """Strict parse; a malformed registry answer is a protocol error, never a guessed state."""
    try:
        if not isinstance(data, dict):
            raise ValueError
        text = {k: data[k] for k in ("revision", "state", "staging_id", "manifest_sha256")}
        if (not all(isinstance(v, str) and v for v in text.values()) or text["state"] not in UPLOAD_STATES
                or not text["revision"].isdigit()):
            raise ValueError
        for key in ("verified_manifest_sha256", "workspace_revision", "error_code"):
            if data[key] is not None and not isinstance(data[key], str):
                raise ValueError
        counts = (data["files_count"], data["total_bytes"])
        if any(type(v) is not int or v < 0 for v in counts):
            raise ValueError
        return UploadStatus(
            upload_id=str(UUID(data["upload_id"])), revision=text["revision"], server_id=str(UUID(data["server_id"])),
            state=text["state"], staging_id=text["staging_id"], manifest_sha256=text["manifest_sha256"],
            verified_manifest_sha256=data["verified_manifest_sha256"], files_count=counts[0], total_bytes=counts[1],
            workspace_revision=data["workspace_revision"], error_code=data["error_code"],
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        raise OwnerClientError(status=200, code="invalid_upload_status") from None


@dataclass(frozen=True)
class RunResult:
    """Серверный результат прогона: манифест изменённых/добавленных файлов и удалённые пути (проверен строго)."""

    run_id: str
    task_id: str
    server_id: str
    input_revision: str
    input_digest: str
    result_digest: str
    files: tuple[ManifestEntry, ...]
    deleted: tuple[str, ...]
    remote_path: str
    files_count: int
    total_bytes: int


_UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_REMOTE_PATH = re.compile(rf"results/({_UUID_RE})/({_UUID_RE})/({_UUID_RE})/files")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _canonical_uuid(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError
    parsed = str(UUID(value))
    if parsed != value:
        raise ValueError
    return parsed


def _run_result(data: Any, run_id: str) -> RunResult:
    """Strict parse; any mismatch is a protocol error, never a partially trusted result."""
    try:
        if not isinstance(data, dict) or set(data) != {
            "run_id", "task_id", "server_id", "input_revision", "input_digest", "result_digest",
            "files_count", "total_bytes", "files", "deleted", "download",
        }:
            raise ValueError
        got_run, task, server = (_canonical_uuid(data[k]) for k in ("run_id", "task_id", "server_id"))
        if got_run != run_id:
            raise ValueError
        revision = data["input_revision"]
        if not isinstance(revision, str) or not revision or len(revision) > 128 or not revision.isprintable():
            raise ValueError
        digests = (data["input_digest"], data["result_digest"])
        if not all(isinstance(d, str) and _HEX64.fullmatch(d) for d in digests):
            raise ValueError
        if not isinstance(data["files"], list) or not isinstance(data["deleted"], list):
            raise ValueError
        entries = parse_entries(data["files"])
        deleted = data["deleted"]
        if not all(isinstance(p, str) for p in deleted):
            raise ValueError
        # Same path rules as manifest entries (no "..", no absolute, no backslash); reuse via a dummy entry.
        parse_entries([{"path": p, "size": 0, "sha256": "0" * 64, "mode": 0} for p in deleted])
        if list(deleted) != sorted(set(deleted)):
            raise ValueError
        if {e.path for e in entries} & set(deleted):
            raise ValueError
        counts = (data["files_count"], data["total_bytes"])
        if any(type(v) is not int or v < 0 for v in counts):
            raise ValueError
        if counts != (len(entries), sum(e.size for e in entries)):
            raise ValueError
        if digest_of_bytes(canonical_bytes(entries)) != digests[1]:
            raise ValueError
        download = data["download"]
        if not isinstance(download, dict) or set(download) != {"version", "node_id", "remote_path"}:
            raise ValueError
        if type(download["version"]) is not int or download["version"] != 1 or download["node_id"] != server:
            raise ValueError
        remote = download["remote_path"]
        match = _REMOTE_PATH.fullmatch(remote) if isinstance(remote, str) else None
        if match is None or match.group(2) != server or match.group(3) != got_run:
            raise ValueError
        return RunResult(
            run_id=got_run, task_id=task, server_id=server, input_revision=revision, input_digest=digests[0],
            result_digest=digests[1], files=entries, deleted=tuple(deleted), remote_path=remote,
            files_count=counts[0], total_bytes=counts[1],
        )
    except (KeyError, ValueError, TypeError, AttributeError, ManifestError):
        raise OwnerClientError(status=200, code="invalid_run_result") from None


class UnsupportedOwnerOperation(NotImplementedError):
    """No established owner route exists for this control operation."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # An owner request is addressed to one exact endpoint. Returning None
        # also avoids urllib's POST->GET conversion on 301/302/303.
        return None


class HttpSwarmdeckClient:
    """One in-memory owner session; HTTPS by default, no automatic POST retries.

    ``allow_loopback_http_for_tests`` only enables literal loopback HTTP; Secure
    cookies still retain their normal CookieJar semantics (they are not sent on
    HTTP). Use an HTTPS mock transport for production-shaped Secure fixtures.
    A nonempty legacy ``token`` is incompatible with owner authentication.
    """

    def __init__(
        self, api_base: str = "https://127.0.0.1:8000", *, token: str = "",
        timeout: float = 15.0, allow_loopback_http_for_tests: bool = False,
    ) -> None:
        if token:
            raise ValueError("Bearer token is incompatible with owner auth; use login()")
        try:
            parts = urlsplit(api_base)
            port = parts.port
            host = parts.hostname
        except ValueError:
            raise ValueError("Invalid owner API origin") from None
        if (not host or parts.username is not None or parts.password is not None
                or parts.path not in ("", "/") or parts.query or parts.fragment
                or any(c.isspace() or ord(c) < 32 for c in api_base)
                or parts.scheme not in ("http", "https") or port == 0):
            raise ValueError("Expected an owner API origin without credentials or path")
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if parts.scheme != "https" and not (allow_loopback_http_for_tests and loopback):
            raise ValueError("Owner API requires HTTPS; test HTTP needs explicit literal loopback")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self.api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._cookies = CookieJar(policy=DefaultCookiePolicy(
            strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain,
        ))
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._cookies), _NoRedirect(),
        )
        self._csrf: str | None = None
        self.requires_login = True
        # Курсоры потока событий и соответствие локальных меток Task UUID живут отдельно от учётных данных:
        # потеря входа/переподключение (`close`, 401) их не стирает.
        self._cursors: dict[str, str] = {}
        self._labels: dict[str, dict[str, str]] = {}

    def close(self) -> None:
        """Forget local credentials; server revocation requires logout/logout_all."""
        self._cookies.clear()
        self._csrf = None
        self.requires_login = True

    def __enter__(self) -> HttpSwarmdeckClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _req(
        self, method: str, path: str, body: dict[str, Any] | None = None,
        *, authenticated: bool = True,
    ) -> dict[str, Any]:
        mutation = method != "GET"
        if mutation and authenticated and self._csrf is None:
            self.session()
        headers = {"Accept": "application/json"}
        if mutation and authenticated:
            headers["x-csrf-token"] = self._csrf or ""
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.api_base + path, data=data, headers=headers, method=method)
        try:
            response = self._opener.open(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            raise OwnerClientError(
                status=None, code="network_error", retryable=not mutation,
                outcome_unknown=mutation,
            ) from None
        try:
            with response:
                status = response.code
                raw = b"" if status == 204 else response.read()
        except (OSError, http.client.HTTPException):
            raise OwnerClientError(
                status=None, code="network_error", retryable=not mutation,
                outcome_unknown=mutation,
            ) from None
        if status == 401:
            self.close()
        payload: Any = None
        if status != 204:
            try:
                payload = json.loads(raw)
            except (ValueError, UnicodeError):
                pass
        if not 200 <= status < 300:
            error = payload.get("error") if isinstance(payload, dict) else None
            error = error if isinstance(error, dict) else {}
            # Only an application 4xx refusal establishes non-acceptance. A
            # gateway/server failure may arrive after the mutation committed.
            authoritative_refusal = (
                400 <= status < 500 and isinstance(payload, dict)
                and payload.get("schema_version") == "0.2"
                and isinstance(error.get("code"), str) and bool(error["code"])
            )
            failure = OwnerClientError(
                status=status,
                # A peer's conflict code cannot make a non-authoritative
                # mutation response definite in downstream exit classification.
                code=("operation_unknown" if mutation and not authoritative_refusal and isinstance(error.get("code"), str) and error["code"] in {
                          "stale_revision", "state_conflict", "idempotency_conflict", "cursor_expired", "stale_run", "approval_required"
                      } else
                      error.get("code") if isinstance(error.get("code"), str) else "http_error"),
                retryable=error.get("retryable") is True,
                correlation_id=(error.get("correlation_id")
                                if isinstance(error.get("correlation_id"), str) else None),
                login_required=status == 401,
                outcome_unknown=mutation and (not authoritative_refusal or error.get("code") == "operation_unknown"),
            )
            if status == 403 and mutation and authenticated:
                # Refresh CSRF for the next explicit action, never replay this POST.
                self._csrf = None
                try:
                    self.session()
                except OwnerClientError:
                    pass
            raise failure
        if status == 204:
            return {}
        if not isinstance(payload, dict):
            raise OwnerClientError(status=status, code="invalid_response", outcome_unknown=mutation)
        return payload

    def _session_metadata(self, envelope: dict[str, Any]) -> dict[str, Any]:
        if (envelope.get("schema_version") != "0.2"
                or not all(isinstance(envelope.get(k), str) and envelope[k]
                           for k in ("owner_id", "csrf_token", "expires_at"))):
            self.close()
            raise OwnerClientError(status=200, code="invalid_session")
        self._csrf = envelope["csrf_token"]
        self.requires_login = False
        return {key: envelope[key] for key in ("schema_version", "owner_id", "expires_at")}

    def login(self, password: str, *, remember: bool = False) -> dict[str, Any]:
        self.close()
        try:
            return self._session_metadata(self._req(
                "POST", "/api/auth/login", {"password": password, "remember": remember}, authenticated=False,
            ))
        except OwnerClientError:
            self.close()
            raise

    def login_telegram(self, data: Mapping[str, str], *, remember: bool = False) -> dict[str, Any]:
        """Submit existing Telegram Login Widget fields, signed outside this client."""
        self.close()
        try:
            return self._session_metadata(self._req(
                "POST", "/api/auth/telegram", {"data": dict(data), "remember": remember}, authenticated=False,
            ))
        except OwnerClientError:
            self.close()
            raise

    def session(self) -> dict[str, Any]:
        return self._session_metadata(self._req("GET", "/api/auth/session"))

    def logout(self) -> dict[str, Any]:
        result = self._req("POST", "/api/auth/logout")
        self.close()
        return result

    def logout_all(self) -> dict[str, Any]:
        result = self._req("POST", "/api/auth/logout-all")
        self.close()
        return result

    def _settings_request(self, method: str, path: str, validator, body: dict | None = None) -> dict:
        response = self._req(method, path, body)
        try:
            return validator(response)
        except (ValueError, TypeError, KeyError):
            raise OwnerClientError(status=200, code="invalid_response", outcome_unknown=method != "GET") from None

    def desktop_resources(self) -> dict:
        from harness.desktop_resources import profile
        return self._settings_request("GET", "/api/harness/desktop-resource-profile", profile)

    def set_desktop_resources(self, *, expected_revision: str, command_id: str, limits: dict) -> dict:
        from harness.desktop_resources import profile, update
        body = update(expected_revision, command_id, limits)
        receipt = self._settings_request("PUT", "/api/harness/desktop-resource-profile", profile, body)
        self._verify_settings_receipt(receipt, body, "limits")
        return receipt

    def execution_policy(self) -> dict:
        from harness.execution_policy import policy
        return self._settings_request("GET", "/api/autopilot/execution-policy", policy)

    def execution_models(self) -> dict:
        from harness.execution_policy import models
        return self._settings_request("GET", "/api/autopilot/execution-models", models)

    def set_execution_policy(self, *, expected_revision: str, command_id: str, settings: dict) -> dict:
        from harness.execution_policy import policy, update
        body = update(expected_revision, command_id, settings)
        receipt = self._settings_request("PUT", "/api/autopilot/execution-policy", policy, body)
        self._verify_settings_receipt(receipt, body, "settings")
        return receipt

    @staticmethod
    def _verify_settings_receipt(receipt: dict, body: dict, field: str) -> None:
        # A 2xx response with the wrong revision or content cannot acknowledge this UUID.
        if (receipt["revision"] != str(int(body["expected_revision"]) + 1)
                or receipt[field] != body[field]):
            raise OwnerClientError(status=200, code="invalid_response", outcome_unknown=True)

    @staticmethod
    def _uuid(value: str, label: str) -> str:
        try:
            return str(UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise ValueError(f"{label} must be a server UUID; resolve local labels explicitly") from None

    def server_status(self, server_id: str) -> dict[str, Any]:
        """Return envelope.node verbatim, including nulls/timestamps; not readiness."""
        node_id = self._uuid(server_id, "node_id")
        envelope = self._req("GET", f"/api/roy/nodes/{node_id}")
        if envelope.get("schema_version") != "0.2" or not isinstance(envelope.get("node"), dict):
            raise OwnerClientError(status=200, code="invalid_node_profile")
        return envelope["node"]

    def steer(self, task_id: str, text: str, *, kind: str = "steer", override_id: str | None = None) -> dict[str, Any]:
        """Create an override; pending=True is acceptance, not application evidence (see `steer_state`).

        Without `override_id` the wire body is the legacy one and a repeated call creates a NEW override (never retried by
        the client). With a client-chosen `override_id` (persist it before the first send) the SAME call may be repeated
        after an unknown outcome: the server returns the same record or refuses a different body."""
        target = self._uuid(task_id, "task_id")
        if kind not in ("steer", "goal") or not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise ValueError("steer requires nonempty text (up to 4000 characters) and kind steer/goal")
        body: dict[str, Any] = {"text": text, "kind": kind}
        if override_id is not None:
            body["override_id"] = self._uuid(override_id, "override_id")
        receipt = self._req("POST", f"/api/v1/royal/tasks/{target}/steer", body)
        try:
            self._uuid(receipt.get("override_id"), "override_id")
            if override_id is not None and receipt["override_id"] != body["override_id"]:
                raise ValueError("Invalid steer receipt")
            if receipt.get("kind") != kind or not (receipt.get("pending") is True
                                                    or (override_id is not None and isinstance(receipt.get("pending"), bool))):
                raise ValueError("Invalid steer receipt")
        except ValueError:
            raise OwnerClientError(
                status=None, code="invalid_steer_receipt", outcome_unknown=True,
            ) from None
        return receipt

    def set_child_labels(self, root_task_id: str, mapping: Mapping[str, str]) -> None:
        """Install the 06 label mapping (`root.N` -> child Task UUID) for one root Task. Replaces the previous one."""
        root = self._uuid(root_task_id, "task_id")
        self._labels[root] = {str(label): self._uuid(task, "child task id") for label, task in mapping.items()}

    def resolve_task(self, task_or_label: str, *, root_task_id: str | None = None) -> str:
        """Task UUID as is; a local label only through an installed mapping (never guessed)."""
        try:
            return str(UUID(task_or_label))
        except (ValueError, TypeError, AttributeError):
            pass
        mapped = self._labels.get(self._uuid(root_task_id, "task_id"), {}).get(task_or_label) if root_task_id else None
        if mapped is None:
            raise ValueError("Resolve child label to Task UUID and call steer(); no child mapping is installed")
        return mapped

    def steer_agent(self, session_or_task_id: str, agent_id: str, text: str) -> dict[str, Any]:
        if agent_id == "root":
            return self.steer(session_or_task_id, text)
        return self.steer(self.resolve_task(agent_id, root_task_id=session_or_task_id), text)

    def steer_state(self, task_id: str, override_id: str) -> dict[str, Any]:
        """Server evidence for one override: accepted/pending/delivered/applied are separate; pending=False is not applied."""
        target, wanted = self._uuid(task_id, "task_id"), self._uuid(override_id, "override_id")
        envelope = self._req("GET", f"/api/v1/royal/tasks/{target}/steer")
        for item in envelope.get("items") or []:
            if isinstance(item, dict) and item.get("override_id") == wanted:
                return item
        raise OwnerClientError(status=200, code="unknown_override")

    # -- control: cancel / pause / resume / branch / replay by Task UUID (never a local label) ---------------------

    def _task_command(self, task: str, action: str, command_id: str, expected_revision: str, payload: dict[str, Any]) -> dict[str, Any]:
        target = self._uuid(task, "task_id")
        receipt = self._req("POST", f"/api/tasks/{target}/{action}", self._command(command_id, expected_revision, payload))
        if receipt.get("status") not in ("completed", "accepted"):
            raise OwnerClientError(status=200, code="invalid_command_receipt", outcome_unknown=True)
        return receipt

    def cancel_task(self, task: str, command_id: str, expected_revision: str, *, subtree: bool = False) -> dict[str, Any]:
        """Logical cancel only. Physical exit is separate: read `task_control` until physical.state is quiescent."""
        return self._task_command(task, "cancel", command_id, expected_revision, {"subtree": bool(subtree)})

    def pause_task(self, task: str, command_id: str, expected_revision: str, reason: str) -> dict[str, Any]:
        return self._task_command(task, "pause", command_id, expected_revision, {"reason": reason})

    def resume_task(self, task: str, command_id: str, expected_revision: str, hold_id: str) -> dict[str, Any]:
        return self._task_command(task, "resume", command_id, expected_revision, {"hold_id": self._uuid(hold_id, "hold_id")})

    def pause_branch(self, task: str) -> dict[str, Any]:
        target = self._uuid(task, "task_id")
        return self._req("POST", f"/api/v1/royal/tasks/{target}/pause-branch")

    def resume_branch(self, task: str) -> dict[str, Any]:
        target = self._uuid(task, "task_id")
        return self._req("POST", f"/api/v1/royal/tasks/{target}/resume-branch")

    def task_control(self, task: str) -> dict[str, Any]:
        """Logical Task state and physical run state, separately (physical: running/stopping/unknown/quiescent/...)."""
        target = self._uuid(task, "task_id")
        envelope = self._req("GET", f"/api/v1/royal/tasks/{target}/control")
        if not isinstance(envelope.get("logical"), dict) or not isinstance(envelope.get("physical"), dict):
            raise OwnerClientError(status=200, code="invalid_task_control")
        return envelope

    # -- events: persisted cursor, explicit expiry ---------------------------------------------------------------

    def cursor(self, task: str) -> str | None:
        return self._cursors.get(self._uuid(task, "task_id"))

    def events(self, task: str, *, limit: int = 200, cursor: str | None = None) -> dict[str, Any]:
        """One page after the stored cursor. The cursor advances only after the page was received intact, survives login
        expiry/reconnect, and an expired cursor (HTTP 410 cursor_expired) is reported, never silently reset."""
        target = self._uuid(task, "task_id")
        after = cursor if cursor is not None else self._cursors.get(target)
        if after is not None and not (isinstance(after, str) and after.isascii() and after.isdigit()):
            raise ValueError("cursor must be a decimal string from a previous page")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be 1..500")
        query = f"?limit={limit}" + ("" if after is None else f"&cursor={after}")
        page = self._req("GET", f"/api/v1/royal/tasks/{target}/events{query}")
        nxt = page.get("next_cursor")
        if not isinstance(page.get("items"), list) or not (isinstance(nxt, str) and nxt.isdigit()):
            raise OwnerClientError(status=200, code="invalid_events_page")
        self._cursors[target] = nxt
        return page

    def reset_cursor(self, task: str) -> None:
        """Explicit owner decision after cursor_expired: start again from the server watermark."""
        self._cursors.pop(self._uuid(task, "task_id"), None)

    # -- server operations (stage 09): worker, check presets, staging cleanup. A command is ACCEPTED (queued), never completed
    #    by the POST itself; the effect and its evidence are read from the operation. No capability -> UnsupportedOwnerOperation.

    poll_interval = 0.5
    wait_timeout = 120.0
    _sleep = staticmethod(time.sleep)
    _clock = staticmethod(time.monotonic)
    OPERATION_FINAL = ("completed", "failed", "unknown")

    def node_operations(self, server_id: str) -> dict[str, Any]:
        """GET measured readiness sources of one node: observed worker state, check and cleanup capability, `measured_at`."""
        node = self._uuid(server_id, "node_id")
        envelope = self._req("GET", f"/api/harness/servers/{node}/operations")
        data = envelope.get("data")
        if (envelope.get("schema_version") != "0.2" or not isinstance(data, dict) or data.get("server_id") != node
                or not isinstance(data.get("worker"), dict) or not isinstance(data.get("measured_at"), str)
                or not isinstance(data.get("checks"), dict) or not isinstance(data.get("cleanup"), dict)):
            raise OwnerClientError(status=200, code="invalid_node_operations")
        return data

    def _operation_command(self, path: str, command_id: str | None, expected: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        """POST one operation command. Returns the operation view of the receipt (accepted or completed, never rejected)."""
        body = self._command(command_id or str(uuid4()), expected, payload)
        try:
            receipt = self._req("POST", path, body)
        except OwnerClientError as exc:
            # The server refused for lack of the capability: no operation exists, nothing was sent.
            if exc.code == "unsupported_feature":
                raise UnsupportedOwnerOperation("the server has no capability for this operation") from None
            raise
        result = receipt.get("result")
        if (receipt.get("status") not in ("accepted", "completed") or not isinstance(result, dict)
                or not isinstance(result.get("operation_id"), str) or receipt.get("operation_id") != result.get("operation_id")
                or result.get("state") not in ("queued", "running", "completed", "failed", "unknown")):
            raise OwnerClientError(status=200, code="invalid_command_receipt", outcome_unknown=True)
        return result

    def _require(self, server_id: str, capability: str) -> str:
        """Capability gate: the operation is sent only when the server itself reports the capability for THIS node.

        A server without the operations API (or an unknown node) answers 404 -> unsupported, never an emulated success."""
        node = self._uuid(server_id, "node_id")
        try:
            data = self.node_operations(node)
        except OwnerClientError as exc:
            if exc.status == 404:
                raise UnsupportedOwnerOperation("the server exposes no operations capability for this node") from None
            raise
        section = data["worker"] if capability == "worker" else data[capability]
        if section.get("supported") is not True:
            raise UnsupportedOwnerOperation(f"the server reports no {capability} capability for this node")
        return node

    def operation(self, operation_id: str) -> dict[str, Any]:
        """GET one operation with its evidence (observation, stdout/stderr refs, exit status, retry evidence)."""
        target = self._uuid(operation_id, "operation_id")
        envelope = self._req("GET", f"/api/harness/operations/{target}")
        data = envelope.get("data")
        if (envelope.get("schema_version") != "0.2" or not isinstance(data, dict) or data.get("operation_id") != target
                or data.get("state") not in ("queued", "running") + self.OPERATION_FINAL):
            raise OwnerClientError(status=200, code="invalid_operation")
        return data

    def wait_operation(self, view: dict[str, Any]) -> dict[str, Any]:
        """Poll until the operation is final or `wait_timeout` passes; the last view is returned (maybe still open)."""
        deadline = self._clock() + self.wait_timeout
        while view.get("state") not in self.OPERATION_FINAL and self._clock() < deadline:
            self._sleep(self.poll_interval)
            view = self.operation(view["operation_id"])
        return view

    def _finish(self, view: dict[str, Any], wait: bool) -> dict[str, Any]:
        return self.wait_operation(view) if wait and view.get("state") not in self.OPERATION_FINAL else view

    def worker_control(self, server_id: str, action: str, *, command_id: str | None = None, wait: bool = True) -> dict[str, Any]:
        if action not in ("start", "stop", "restart"):
            raise ValueError("action must be start, stop or restart")
        node = self._require(server_id, "worker")
        view = self._finish(self._operation_command(f"/api/harness/servers/{node}/worker", command_id, None, {"action": action}), wait)
        after = (view.get("observation") or {}).get("after")
        return {"server_id": node, "action": action, "operation_id": view["operation_id"], "state": view["state"],
                "worker": after.get("state") if isinstance(after, dict) else None, "operation": view}

    def run_check_preset(self, server_id: str, preset: str, *, workspace_revision: str | None = None, run_id: str | None = None,
                         deadline_s: int = 120, command_id: str | None = None, wait: bool = True) -> dict[str, Any]:
        preset, timeout = preset_name(preset), check_deadline(deadline_s)
        if run_id is not None and preset not in GIT_PRESETS:
            raise ValueError("run_id is only accepted for git-status and git-diff")
        node = self._require(server_id, "checks")
        payload: dict[str, Any] = {"preset": preset, "deadline_s": timeout}
        if workspace_revision is not None:
            payload["workspace_revision"] = workspace_revision
        if run_id is not None:
            payload["run_id"] = self._uuid(run_id, "run_id")
        view = self._finish(self._operation_command(f"/api/harness/servers/{node}/checks", command_id, None, payload), wait)
        return {"server_id": node, "preset": preset, "operation_id": view["operation_id"], "status": view["state"],
                "exit_status": view.get("exit_status"), "operation": view}

    def cleanup_preview(self, server_id: str, keep: int = 3, *, command_id: str | None = None) -> dict[str, Any]:
        """The exact candidate set (+ digest, revision) the server would remove. Nothing is removed by this call."""
        keep = cleanup_keep(keep)
        node = self._require(server_id, "cleanup")
        view = self._operation_command(f"/api/harness/servers/{node}/cleanup/preview", command_id, None, {"keep": keep})
        observation = view.get("observation")
        if (view.get("state") != "completed" or not isinstance(observation, dict) or not isinstance(observation.get("items"), list)
                or not isinstance(observation.get("digest"), str) or not _HEX64.fullmatch(observation["digest"])):
            raise OwnerClientError(status=200, code="invalid_cleanup_preview")
        return view

    def cleanup_execute(self, preview: dict[str, Any], *, command_id: str | None = None, wait: bool = True) -> dict[str, Any]:
        """Execute exactly this preview (its revision and digest are the guard); per-item completed/conflict/unknown follow."""
        preview_id, revision, digest = cleanup_preview_identity(preview)
        view = self._operation_command(f"/api/harness/operations/{self._uuid(preview_id, 'operation_id')}/cleanup",
                                       command_id, revision, {"preview_digest": digest})
        return self._finish(view, wait)

    def clean_staging(self, server_id: str, keep: int = 3, *, execute: bool = False, command_id: str | None = None,
                      wait: bool = True) -> dict[str, Any]:
        preview = self.cleanup_preview(server_id, keep)
        items = preview["observation"]["items"]
        out: dict[str, Any] = {"server_id": preview["server_id"], "keep": keep, "preview": preview, "candidates": len(items),
                               "removed": None, "executed": False}
        if execute:
            done = self.cleanup_execute(preview, command_id=command_id, wait=wait)
            counts = (done.get("observation") or {}).get("counts")
            out.update(executed=True, operation=done, removed=counts.get("completed") if isinstance(counts, dict) else None)
        return out

    # -- harness upload registry (contract v1 section 6): register / status / verify / activate ---------------

    @staticmethod
    def _command(command_id: str, expected_revision: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            cid = str(UUID(command_id))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("command_id must be a UUID persisted before the first send") from None
        if expected_revision is not None and not (isinstance(expected_revision, str) and expected_revision.isdigit()):
            raise ValueError("expected_revision must be the decimal-string revision of the upload status")
        return {"schema_version": "0.2", "command_id": cid, "expected_revision": expected_revision, "payload": payload}

    def _upload_command(self, path: str, body: dict[str, Any]) -> UploadStatus:
        receipt = self._req("POST", path, body)
        result = receipt.get("result")
        if receipt.get("status") != "completed" or not isinstance(result, dict):
            # Accepted-but-not-completed or a rejected-looking 2xx is not an established effect.
            raise OwnerClientError(status=200, code="invalid_command_receipt", outcome_unknown=True)
        try:
            return _upload_status({k: v for k, v in result.items() if k != "transport_descriptor"})
        except OwnerClientError:
            raise OwnerClientError(status=200, code="invalid_command_receipt", outcome_unknown=True) from None

    def register_upload(self, command_id: str, payload: dict[str, Any]) -> UploadRegistration:
        """POST the register command. The same command_id is replayed after a lost response; never a new one."""
        body = self._command(command_id, None, payload)
        receipt = self._req("POST", "/api/harness/uploads", body)
        result = receipt.get("result")
        descriptor = result.get("transport_descriptor") if isinstance(result, dict) else None
        if receipt.get("status") != "completed" or not isinstance(descriptor, dict):
            raise OwnerClientError(status=200, code="invalid_command_receipt", outcome_unknown=True)
        try:
            status = _upload_status({k: v for k, v in result.items() if k != "transport_descriptor"})
        except OwnerClientError:
            raise OwnerClientError(status=200, code="invalid_command_receipt", outcome_unknown=True) from None
        return UploadRegistration(status, descriptor, receipt.get("replayed") is True)

    def upload_status(self, upload_id: str) -> UploadStatus:
        target = self._uuid(upload_id, "upload_id")
        envelope = self._req("GET", f"/api/harness/uploads/{target}")
        if envelope.get("schema_version") != "0.2":
            raise OwnerClientError(status=200, code="invalid_upload_status")
        status = _upload_status(envelope.get("data"))
        if status.upload_id != target:
            raise OwnerClientError(status=200, code="invalid_upload_status")
        return status

    def verify_upload(self, upload_id: str, command_id: str, expected_revision: str) -> UploadStatus:
        """Ask the server to read its staging bytes. The result is the server's own verified digest, not ours."""
        target = self._uuid(upload_id, "upload_id")
        return self._upload_command(
            f"/api/harness/uploads/{target}/verify", self._command(command_id, expected_revision, {}))

    def activate_upload(self, upload_id: str, command_id: str, expected_revision: str) -> UploadStatus:
        target = self._uuid(upload_id, "upload_id")
        return self._upload_command(
            f"/api/harness/uploads/{target}/activate", self._command(command_id, expected_revision, {}))

    def run_result(self, run_id: str) -> RunResult:
        """GET the server-published result manifest of a harness run; validated strictly, nothing is downloaded here."""
        target = self._uuid(run_id, "run_id")
        envelope = self._req("GET", f"/api/harness/runs/{target}/result")
        if envelope.get("schema_version") != "0.2":
            raise OwnerClientError(status=200, code="invalid_run_result")
        return _run_result(envelope.get("data"), target)

    # -- tasks / chat sessions / node metrics: the routes the CLI uses for server runs (contract v1 sections 1, 5, 7) --

    def create_chat_session(self, title: str = "") -> str:
        """POST /api/v1/royal/sessions: the chat session UUID a harness task must reference. Not retried."""
        body = self._req("POST", "/api/v1/royal/sessions", {"title": title[:200]})
        try:
            return self._uuid(body.get("session_id"), "session_id")
        except ValueError:
            raise OwnerClientError(status=200, code="invalid_chat_session", outcome_unknown=True) from None

    def create_task(self, command_id: str, goal: str, *, node_id: str, chat_session_id: str,
                    workspace_revision: str, role: str = "coder", important: bool = False) -> dict[str, Any]:
        """POST /api/tasks (C0, expected_revision null) for an active workspace revision. The same command_id replays."""
        payload = {
            "goal": goal, "role": role, "important": bool(important), "input_artifact_ids": [],
            "template_id": None, "template_revision": None, "execution": "harness",
            "server_id": self._uuid(node_id, "node_id"), "chat_session_id": self._uuid(chat_session_id, "chat_session_id"),
            "workspace_revision": workspace_revision,
        }
        receipt = self._req("POST", "/api/tasks", self._command(command_id, None, payload))
        ref = receipt.get("entity_ref")
        try:
            task_id = self._uuid(ref.get("id"), "task_id") if isinstance(ref, dict) else None
        except ValueError:
            task_id = None
        if task_id is None or receipt.get("status") not in ("completed", "accepted"):
            raise OwnerClientError(status=200, code="invalid_command_receipt", outcome_unknown=True)
        return {"task_id": task_id, "replayed": receipt.get("replayed") is True}

    def get_task(self, task: str) -> dict[str, Any]:
        target = self._uuid(task, "task_id")
        envelope = self._req("GET", f"/api/tasks/{target}")
        data = envelope.get("data")
        if envelope.get("schema_version") != "0.2" or not isinstance(data, dict) or data.get("task_id") != target:
            raise OwnerClientError(status=200, code="invalid_task")
        return data

    def list_tasks(self, *, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be 1..500")
        query = f"?limit={limit}" + ("" if cursor is None else f"&cursor={urllib.parse.quote(str(cursor), safe='')}")
        page = self._req("GET", "/api/tasks" + query)
        if not isinstance(page.get("items"), list):
            raise OwnerClientError(status=200, code="invalid_task_page")
        return page

    def task_result(self, task: str) -> dict[str, Any] | None:
        """Task summary (`null` until the task is finished)."""
        envelope = self._req("GET", f"/api/tasks/{self._uuid(task, 'task_id')}/result")
        data = envelope.get("data")
        if envelope.get("schema_version") != "0.2" or not (data is None or isinstance(data, dict)):
            raise OwnerClientError(status=200, code="invalid_task_result")
        return data

    def task_tree(self, task: str) -> dict[str, Any]:
        tree = self._req("GET", f"/api/v1/royal/tasks/{self._uuid(task, 'task_id')}/tree")
        if not isinstance(tree.get("tree"), dict):
            raise OwnerClientError(status=200, code="invalid_task_tree")
        return tree

    def task_question(self, task: str) -> dict[str, Any] | None:
        """Open question of the agent to the owner (the existing approvals/questions route) or None."""
        envelope = self._req("GET", f"/api/tasks/{self._uuid(task, 'task_id')}/question")
        data = envelope.get("data")
        if not (data is None or isinstance(data, dict)):
            raise OwnerClientError(status=200, code="invalid_task_question")
        return data

    def answer_task(self, task: str, command_id: str, expected_revision: str, question_id: str, *,
                    choice_id: str | None = None, text: str | None = None) -> dict[str, Any]:
        payload = {"question_id": self._uuid(question_id, "question_id"),
                   "choice_id": None if choice_id is None else self._uuid(choice_id, "choice_id"), "text": text}
        return self._task_command(task, "answer", command_id, expected_revision, payload)

    def latest_metrics(self, node_id: str) -> dict[str, Any] | None:
        """Latest resource snapshot of the node. It says nothing about model or JEV readiness; `at` may be old."""
        envelope = self._req("GET", f"/api/roy/nodes/{self._uuid(node_id, 'node_id')}/metrics/latest")
        metrics = envelope.get("metrics")
        if envelope.get("schema_version") != "0.2" or not (metrics is None or isinstance(metrics, dict)):
            raise OwnerClientError(status=200, code="invalid_node_metrics")
        if metrics is not None:
            try:
                observation_time(metrics.get("at"))
            except ValueError:
                raise OwnerClientError(status=200, code="invalid_node_metrics") from None
        return metrics
