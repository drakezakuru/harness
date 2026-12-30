"""Thin stdlib HTTP + SSE + RFC 6455 WebSocket gateway (`S138-05` + `S138-06`).

MIT-licensed pure Python standard library implementation providing:
- Host/Origin fencing and bind-host safety via ``WebAuthGate``
- One-time bootstrap URL token exchange to signed ``HttpOnly``/``SameSite=Lax``
  (and ``Secure`` on HTTPS) cookies with redirect URL scrubbing and ``Cache-Control: no-store``
- Multi-browser pairing endpoints (``/api/pair/create``, ``/api/pair/redeem``)
  with rate-limiting
- Thin read-only + bounded ``steer`` surface: ``GET /``, ``GET /api/status``,
  ``GET /api/review``, ``POST /api/steer``, ``GET /api/stream`` (SSE), and
  ``GET /api/ws`` (RFC 6455 WebSocket)
- Explicit rejection of chat, file write, and command execution surfaces.

Compatibility note for status observation (additive, opt-in):

- ``GET /api/status`` (without a query parameter) remains the legacy response
  with the exact same keys and values as before.
- ``GET /api/status?view=observed`` returns the same legacy session/auth fields
  plus an additive ``schema``/``observed_at``/``freshness``/``observation``/
  ``error`` block (schema ``sqwidix.web.status.observed.v1``).  The allowlist
  contains only ``observed``; other or repeated ``view`` values return the
  existing typed HTTP error envelope (``ok: false``, ``error``, ``code``).
- Freshness uses the existing handoff ``created_at`` when present, otherwise
  the artifact mtime, with a fixed 600 second window and no new configuration or
  file probes.  Legacy fields remain present for compatibility; callers must
  treat ``observation.state_observed == false`` or a non-fresh ``freshness`` as
  unknown/stale rather than healthy.  Redaction failures fail closed with a
  placeholder instead of returning the original marker.
"""

from __future__ import annotations

import dataclasses
import errno
import html
import http.server
import ipaddress
import json
import math
import os
import socket
import ssl
import stat
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from .web_auth import (
    DEFAULT_BOOTSTRAP_TTL_SECONDS,
    DEFAULT_COOKIE_NAME,
    DEFAULT_PAIRING_LOCKOUT_SECONDS,
    DEFAULT_PAIRING_MAX_ATTEMPTS,
    DEFAULT_PAIRING_TTL_SECONDS,
    DEFAULT_SESSION_TTL_SECONDS,
    PairingLimitError,
    PairingRateLimitedError,
    WebAuthConfig,
    WebAuthConfigError,
    WebAuthFenceError,
    WebAuthGate,
    WebAuthPairingError,
    WebAuthTokenError,
    validate_web_bind_host,
)
from .web_stream import (
    ALLOWED_WEB_SURFACES,
    DEFAULT_MAX_STEER_BYTES,
    DEFAULT_MAX_WS_PAYLOAD_BYTES,
    DEFAULT_REPLAY_CAPACITY,
    WS_OP_BINARY,
    WS_OP_CLOSE,
    WS_OP_CONTINUATION,
    WS_OP_PING,
    WS_OP_PONG,
    WS_OP_TEXT,
    StreamEvent,
    WebSocketFrameTooLarge,
    WebSocketProtocolError,
    WebStreamBroker,
    WebStreamError,
    WebSurfaceError,
    build_ws_handshake_headers,
    decode_ws_frame,
    encode_ws_close,
    encode_ws_pong,
    encode_ws_text,
    format_sse_event,
    format_sse_keepalive,
    format_sse_retry,
    parse_cursor,
    parse_ws_close,
    validate_steer_payload,
    validate_web_surfaces,
)

__all__ = [
    "WEB_CAPABILITIES",
    "WebGatewayConfig",
    "WebGatewayError",
    "WebGatewayServer",
    "build_web_gateway",
]

WEB_CAPABILITIES: tuple[str, ...] = ("status", "review", "steer")

_STRICT_HTML_CSP = (
    "default-src 'none'; "
    "script-src 'none'; "
    "style-src 'unsafe-inline'; "
    "img-src 'none'; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

_FORBIDDEN_API_PREFIXES: tuple[str, ...] = (
    "/api/chat",
    "/api/write",
    "/api/edit",
    "/api/exec",
    "/api/shell",
    "/api/run",
    "/api/delete",
    "/api/files",
)

_FORBIDDEN_STEER_ACTIONS: frozenset[str] = frozenset({
    "chat",
    "write",
    "edit",
    "exec",
    "shell",
    "run",
    "delete",
    "files",
})

_MAX_HTTP_BODY_BYTES = 32768
_MAX_LOCAL_JSON_BYTES = 65536

_STATUS_OBSERVED_SCHEMA = "sqwidix.web.status.observed.v1"
_STATUS_ALLOWED_VIEWS: frozenset[str] = frozenset({"observed"})
_STATUS_STALE_AFTER_SECONDS = 600.0
_STATUS_MAX_TEXT_CHARS = 240
_STATUS_MAX_KEY_CHARS = 64
_STATUS_MAX_JSON_DEPTH = 64
_STATUS_MAX_PROVIDER_NODES = 4096
_STATUS_MAX_INT_ABS = 10 ** 100
_REDACTION_UNAVAILABLE = "[redaction unavailable]"


class WebGatewayError(ValueError):
    """Configuration or request handling error in ``web_gateway``."""


@dataclass(frozen=True)
class WebGatewayConfig:
    """Configuration for ``WebGatewayServer``."""

    host: str = "127.0.0.1"
    port: int = 0
    allow_non_loopback: bool = False
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    scheme: str = "http"
    session_id: str | None = None
    session_dir: Path | None = None
    pairing_storage_path: Path | None = None
    trusted_proxies: tuple[str, ...] = ()
    cookie_name: str = DEFAULT_COOKIE_NAME
    bootstrap_ttl_seconds: float = DEFAULT_BOOTSTRAP_TTL_SECONDS
    session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS
    pairing_ttl_seconds: float = DEFAULT_PAIRING_TTL_SECONDS
    pairing_max_attempts: int = DEFAULT_PAIRING_MAX_ATTEMPTS
    pairing_lockout_seconds: float = DEFAULT_PAIRING_LOCKOUT_SECONDS
    max_events: int = DEFAULT_REPLAY_CAPACITY
    max_steer_bytes: int = DEFAULT_MAX_STEER_BYTES
    ws_max_payload_bytes: int = DEFAULT_MAX_WS_PAYLOAD_BYTES
    sse_keepalive_seconds: float = 15.0
    sse_retry_ms: int = 3000

    def __post_init__(self) -> None:
        canonical = validate_web_bind_host(
            self.host,
            allow_non_loopback=self.allow_non_loopback,
        )
        object.__setattr__(self, "host", canonical)
        if type(self.port) is not int or not (0 <= self.port <= 65535):
            raise WebAuthConfigError("port must be an integer between 0 and 65535")
        norm_scheme = self.scheme.strip().lower()
        if norm_scheme not in ("http", "https"):
            raise WebAuthConfigError("scheme must be 'http' or 'https'")
        object.__setattr__(self, "scheme", norm_scheme)
        if self.session_dir is not None:
            object.__setattr__(self, "session_dir", Path(self.session_dir))
        if self.pairing_storage_path is not None:
            object.__setattr__(self, "pairing_storage_path", Path(self.pairing_storage_path))
        object.__setattr__(self, "allowed_hosts", tuple(self.allowed_hosts))
        object.__setattr__(self, "allowed_origins", tuple(self.allowed_origins))
        object.__setattr__(self, "trusted_proxies", tuple(self.trusted_proxies))
        if self.sse_keepalive_seconds <= 0:
            raise WebAuthConfigError("sse_keepalive_seconds must be positive")


class _StatusSanitizeError(Exception):
    """Internal bounded-validation failure carrying only a static reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class _StatusSanitizeLimits:
    max_depth: int
    max_nodes: int
    max_text_chars: int | None
    max_key_chars: int | None


_OBSERVED_SANITIZE_LIMITS = _StatusSanitizeLimits(
    max_depth=_STATUS_MAX_JSON_DEPTH,
    max_nodes=_STATUS_MAX_PROVIDER_NODES,
    max_text_chars=_STATUS_MAX_TEXT_CHARS,
    max_key_chars=_STATUS_MAX_KEY_CHARS,
)
_LEGACY_SANITIZE_LIMITS = _StatusSanitizeLimits(
    max_depth=_STATUS_MAX_JSON_DEPTH,
    max_nodes=_STATUS_MAX_PROVIDER_NODES,
    max_text_chars=None,
    max_key_chars=None,
)


def _fail_closed_redact_text(value: str, *, max_chars: int | None = None) -> tuple[str, bool]:
    """Return ``(text, failed)``; any redactor failure yields a safe placeholder."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return _REDACTION_UNAVAILABLE, True
    try:
        from sqwidix.safety import contains_secret, redact

        redacted = redact(value)
    except Exception:
        return _REDACTION_UNAVAILABLE, True
    if not isinstance(redacted, str):
        return _REDACTION_UNAVAILABLE, True
    try:
        redacted.encode("utf-8")
        still_sensitive = contains_secret(redacted)
    except Exception:
        return _REDACTION_UNAVAILABLE, True
    if still_sensitive:
        return _REDACTION_UNAVAILABLE, True
    if max_chars is not None and len(redacted) > max_chars:
        redacted = redacted[:max_chars]
        try:
            if contains_secret(redacted):
                return _REDACTION_UNAVAILABLE, True
        except Exception:
            return _REDACTION_UNAVAILABLE, True
    return redacted, False


def _redact_text(value: str) -> str:
    redacted, _ = _fail_closed_redact_text(value)
    return redacted


class _BoundedSanitizer:
    """Validate JSON-safe acyclic values and redact text/keys with collision checks."""

    def __init__(self, limits: _StatusSanitizeLimits) -> None:
        self.limits = limits
        self.nodes = 0
        self.active: set[int] = set()

    def sanitize(self, value: Any, *, depth: int = 0) -> Any:
        self.nodes += 1
        if self.nodes > self.limits.max_nodes:
            raise _StatusSanitizeError("too_many_nodes")
        if depth > self.limits.max_depth:
            raise _StatusSanitizeError("too_deep")
        if value is None or type(value) is bool:
            return value
        if type(value) is int:
            try:
                if abs(value) > _STATUS_MAX_INT_ABS:
                    raise _StatusSanitizeError("out_of_range")
            except Exception:
                raise _StatusSanitizeError("out_of_range") from None
            return value
        if type(value) is float:
            if not math.isfinite(value):
                raise _StatusSanitizeError("non_finite")
            return value
        if type(value) is str:
            return self._sanitize_text(value, max_chars=self.limits.max_text_chars)
        if isinstance(value, Mapping):
            return self._sanitize_mapping(value, depth=depth)
        if type(value) in (list, tuple):
            return self._sanitize_list(value, depth=depth)
        raise _StatusSanitizeError("unsupported_type")

    def _sanitize_text(self, value: str, *, max_chars: int | None) -> str:
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise _StatusSanitizeError("invalid_unicode") from None
        redacted, failed = _fail_closed_redact_text(value, max_chars=max_chars)
        if failed:
            raise _StatusSanitizeError("redaction_unavailable")
        return redacted

    def _sanitize_mapping(self, value: Mapping[Any, Any], *, depth: int) -> dict[str, Any]:
        obj_id = id(value)
        if obj_id in self.active:
            raise _StatusSanitizeError("cycle")
        self.active.add(obj_id)
        out: dict[str, Any] = {}
        try:
            try:
                iterator = iter(value.items())
            except Exception:
                raise _StatusSanitizeError("invalid_mapping") from None
            while True:
                try:
                    pair = next(iterator)
                except StopIteration:
                    break
                except Exception:
                    raise _StatusSanitizeError("invalid_mapping") from None
                try:
                    key, item = pair
                except Exception:
                    raise _StatusSanitizeError("invalid_mapping") from None
                self.nodes += 1
                if self.nodes > self.limits.max_nodes:
                    raise _StatusSanitizeError("too_many_nodes")
                if type(key) is not str:
                    raise _StatusSanitizeError("invalid_key")
                redacted_key = self._sanitize_text(key, max_chars=self.limits.max_key_chars)
                if redacted_key in out:
                    raise _StatusSanitizeError("redaction_collision")
                out[redacted_key] = self.sanitize(item, depth=depth + 1)
        finally:
            self.active.discard(obj_id)
        return out

    def _sanitize_list(self, value: list[Any] | tuple[Any, ...], *, depth: int) -> list[Any]:
        obj_id = id(value)
        if obj_id in self.active:
            raise _StatusSanitizeError("cycle")
        self.active.add(obj_id)
        items: list[Any] = []
        try:
            try:
                iterator = iter(value)
            except Exception:
                raise _StatusSanitizeError("invalid_mapping") from None
            while True:
                try:
                    item = next(iterator)
                except StopIteration:
                    break
                except Exception:
                    raise _StatusSanitizeError("invalid_mapping") from None
                items.append(self.sanitize(item, depth=depth + 1))
        finally:
            self.active.discard(obj_id)
        return items


def _sanitize_json_structure(
    value: Any,
    limits: _StatusSanitizeLimits,
) -> Any:
    try:
        return _BoundedSanitizer(limits).sanitize(value)
    except _StatusSanitizeError:
        raise
    except RecursionError:
        raise _StatusSanitizeError("too_deep") from None
    except Exception:
        raise _StatusSanitizeError("invalid_mapping") from None


def _sanitize_status_snapshot_values(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve internally named legacy status keys; fail closed on unsafe values."""
    out: dict[str, Any] = {}
    for key, value in snapshot.items():
        try:
            sanitized = _sanitize_json_structure(value, _LEGACY_SANITIZE_LIMITS)
        except Exception:
            sanitized = _REDACTION_UNAVAILABLE
        out[str(key)] = sanitized
    return out


def _redact_obj(obj: Any) -> Any:
    try:
        return _sanitize_json_structure(obj, _LEGACY_SANITIZE_LIMITS)
    except Exception:
        pass
    if isinstance(obj, Mapping):
        fallback: dict[str, Any] = {}
        try:
            for key, _value in obj.items():
                redacted_key, failed = _fail_closed_redact_text(str(key))
                if failed or redacted_key in fallback:
                    fallback[_REDACTION_UNAVAILABLE] = _REDACTION_UNAVAILABLE
                    continue
                fallback[redacted_key] = _REDACTION_UNAVAILABLE
        except Exception:
            return {_REDACTION_UNAVAILABLE: _REDACTION_UNAVAILABLE}
        return fallback
    return _REDACTION_UNAVAILABLE


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"unsupported JSON constant: {value}")


def _json_tree_depth_ok(value: Any, *, max_depth: int = _STATUS_MAX_JSON_DEPTH) -> bool:
    """Iteratively reject over-deep JSON containers without recursive traversal."""
    stack: list[tuple[Any, int]] = [(value, 0)]
    seen = 0
    while stack:
        item, depth = stack.pop()
        seen += 1
        if seen > _MAX_LOCAL_JSON_BYTES * 4:
            return False
        if depth > max_depth:
            return False
        if isinstance(item, Mapping):
            for node in item.values():
                stack.append((node, depth + 1))
        elif isinstance(item, (list, tuple)):
            for node in item:
                stack.append((node, depth + 1))
    return True


def _read_safe_json_file(path: Path, *, max_bytes: int = _MAX_LOCAL_JSON_BYTES) -> dict[str, Any] | None:
    if os.path.lexists(path) and path.is_symlink():
        return None
    if not path.is_file():
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        buf = bytearray()
        while len(buf) <= max_bytes:
            chunk = os.read(fd, max_bytes + 1 - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
        parsed = json.loads(bytes(buf).decode("utf-8"), parse_constant=_reject_json_constant)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(parsed, dict) or not _json_tree_depth_ok(parsed):
        return None
    return parsed


def _format_status_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_status_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 80:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _status_mtime_datetime(mtime: float | None) -> datetime | None:
    if mtime is None or not math.isfinite(mtime):
        return None
    try:
        return datetime.fromtimestamp(mtime, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


@dataclass(frozen=True)
class _StatusArtifactRead:
    state: str
    payload: dict[str, Any] | None = None
    mtime: float | None = None


_STATUS_ARTIFACT_ERRORS: dict[str, tuple[str, str, str]] = {
    "missing": ("status_artifact_missing", "unknown", "status artifact is missing"),
    "symlink": ("status_artifact_symlink", "unreadable", "status artifact symlink is rejected"),
    "not_regular": ("status_artifact_not_regular", "unreadable", "status artifact is not a regular file"),
    "too_large": ("status_artifact_too_large", "unreadable", "status artifact exceeds the size bound"),
    "unreadable": ("status_artifact_unreadable", "unreadable", "status artifact could not be read"),
    "invalid_encoding": ("status_artifact_invalid_encoding", "invalid", "status artifact is not valid UTF-8"),
    "invalid_json": ("status_artifact_invalid_json", "invalid", "status artifact is not valid JSON"),
    "invalid_type": ("status_artifact_invalid_type", "invalid", "status artifact must be a JSON object"),
    "too_deep": ("status_artifact_invalid_type", "invalid", "status artifact exceeds nesting bound"),
    "invalid_values": ("status_artifact_invalid_type", "invalid", "status artifact contains invalid values"),
}


def _make_status_error(code: str, category: str, message: str) -> dict[str, Any]:
    redacted, _ = _fail_closed_redact_text(message, max_chars=_STATUS_MAX_TEXT_CHARS)
    return {
        "type": "error",
        "code": code,
        "category": category,
        "message": redacted,
    }


def _status_artifact_error(filename: str, state: str) -> dict[str, Any]:
    code, category, base = _STATUS_ARTIFACT_ERRORS.get(
        state,
        ("status_artifact_unreadable", "unreadable", "status artifact could not be read"),
    )
    return _make_status_error(code, category, f"{filename}: {base}")


_PROVIDER_SANITIZE_FAILURES: dict[str, tuple[str, str, str, str]] = {
    "redaction_unavailable": (
        "status_redaction_unavailable",
        "unreadable",
        "status response redaction unavailable",
        "redaction_unavailable",
    ),
    "redaction_collision": (
        "status_redaction_collision",
        "invalid",
        "status response redaction collision",
        "redaction_collision",
    ),
    "too_deep": (
        "status_provider_invalid",
        "invalid",
        "status provider exceeds nesting bound",
        "provider_invalid",
    ),
    "too_many_nodes": (
        "status_provider_invalid",
        "invalid",
        "status provider exceeds size bound",
        "provider_invalid",
    ),
    "cycle": (
        "status_provider_invalid",
        "invalid",
        "status provider contains cyclic values",
        "provider_invalid",
    ),
    "non_finite": (
        "status_provider_invalid",
        "invalid",
        "status provider contains non-finite numbers",
        "provider_invalid",
    ),
    "out_of_range": (
        "status_provider_invalid",
        "invalid",
        "status provider contains out-of-range numbers",
        "provider_invalid",
    ),
    "invalid_unicode": (
        "status_provider_invalid",
        "invalid",
        "status provider contains invalid text",
        "provider_invalid",
    ),
    "invalid_key": (
        "status_provider_invalid",
        "invalid",
        "status provider contains non-string keys",
        "provider_invalid",
    ),
    "invalid_mapping": (
        "status_provider_invalid",
        "invalid",
        "status provider contains invalid mapping values",
        "provider_invalid",
    ),
    "unsupported_type": (
        "status_provider_invalid",
        "invalid",
        "status provider contains unsupported values",
        "provider_invalid",
    ),
}


def _provider_sanitize_failure(reason: str) -> tuple[str, str, str, str]:
    return _PROVIDER_SANITIZE_FAILURES.get(
        reason,
        (
            "status_provider_invalid",
            "invalid",
            "status provider contains invalid values",
            "provider_invalid",
        ),
    )


def _base_status_snapshot(
    session_id: str | None,
    broker: WebStreamBroker,
    *,
    state: str = "unknown",
) -> dict[str, Any]:
    ring = broker.ring
    return {
        "session_id": session_id,
        "state": state,
        "epoch": ring.epoch,
        "seq": ring.seq,
        "cursor": ring.cursor,
        "truncation_watermark": ring.truncation_watermark,
        "available_from_seq": ring.available_from_seq,
        "capabilities": list(WEB_CAPABILITIES),
    }


def _safe_base_status_snapshot(
    session_id: str | None,
    broker: WebStreamBroker,
    *,
    state: str = "unknown",
    limits: _StatusSanitizeLimits = _OBSERVED_SANITIZE_LIMITS,
) -> dict[str, Any]:
    raw = _base_status_snapshot(session_id, broker, state=state)
    try:
        sanitized = _sanitize_json_structure(raw, limits)
        if isinstance(sanitized, dict):
            return sanitized
    except Exception:
        pass
    raw["session_id"] = None
    raw["capabilities"] = list(WEB_CAPABILITIES)
    return raw


def _legacy_status_failure_snapshot(
    session_id: str | None,
    broker: WebStreamBroker,
    code: str,
    category: str,
    message: str,
) -> dict[str, Any]:
    base = _safe_base_status_snapshot(
        session_id,
        broker,
        state="unknown",
        limits=_LEGACY_SANITIZE_LIMITS,
    )
    base["error"] = _make_status_error(code, category, message)
    return base


def _provider_observed_failure_response(
    session_id: str | None,
    broker: WebStreamBroker,
    *,
    code: str,
    category: str,
    message: str,
    freshness_reason: str,
    source: str = "status_provider",
    now: datetime | None = None,
) -> dict[str, Any]:
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    base = _safe_base_status_snapshot(session_id, broker, state="unknown")
    observation = {
        "source": source,
        "status": "unknown",
        "state_observed": False,
        "artifact_mtime": None,
        "timestamp_source": None,
        "age_seconds": None,
        "stale_after_seconds": _STATUS_STALE_AFTER_SECONDS,
        "freshness_reason": freshness_reason,
    }
    error = _make_status_error(code, category, message)
    return {
        **base,
        "ok": True,
        "schema": _STATUS_OBSERVED_SCHEMA,
        "observed_at": _format_status_utc(now_dt),
        "freshness": "unknown",
        "observation": observation,
        "error": error,
    }


def _read_status_artifact(
    path: Path,
    *,
    max_bytes: int = _MAX_LOCAL_JSON_BYTES,
) -> _StatusArtifactRead:
    """Read one status artifact while preserving failure distinctions.

    This reads only the existing ``handoff.json``/``checkpoint.json`` locations
    and deliberately performs no directory enumeration or host probing.
    """
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return _StatusArtifactRead("missing")
    except OSError:
        return _StatusArtifactRead("unreadable")
    if stat.S_ISLNK(lst.st_mode):
        return _StatusArtifactRead("symlink")
    if not stat.S_ISREG(lst.st_mode):
        return _StatusArtifactRead("not_regular")
    if lst.st_size > max_bytes:
        return _StatusArtifactRead("too_large")

    fd = -1
    mtime = lst.st_mtime
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return _StatusArtifactRead("not_regular")
        if fst.st_size > max_bytes:
            return _StatusArtifactRead("too_large")
        mtime = fst.st_mtime
        buf = bytearray()
        while len(buf) <= max_bytes:
            chunk = os.read(fd, max_bytes + 1 - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            return _StatusArtifactRead("too_large")
    except FileNotFoundError:
        return _StatusArtifactRead("missing")
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.ELOOP:
            return _StatusArtifactRead("symlink")
        return _StatusArtifactRead("unreadable")
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        text = bytes(buf).decode("utf-8")
    except UnicodeDecodeError:
        return _StatusArtifactRead("invalid_encoding")
    try:
        parsed = json.loads(text, parse_constant=_reject_json_constant)
    except RecursionError:
        return _StatusArtifactRead("too_deep")
    except ValueError:
        return _StatusArtifactRead("invalid_json")
    if not isinstance(parsed, dict):
        return _StatusArtifactRead("invalid_type")
    if not _json_tree_depth_ok(parsed):
        return _StatusArtifactRead("too_deep")
    return _StatusArtifactRead("ok", payload=parsed, mtime=mtime)


def _validate_handoff_fields(payload: Mapping[str, Any]) -> str | None:
    status = payload.get("status")
    outcome = payload.get("outcome")
    if status is not None and (not isinstance(status, str) or not status.strip()):
        return "status_artifact_invalid_type"
    if outcome is not None and (not isinstance(outcome, str) or not outcome.strip()):
        return "status_artifact_invalid_type"
    if not ((isinstance(status, str) and status.strip()) or (isinstance(outcome, str) and outcome.strip())):
        return "status_artifact_invalid_type"
    if payload.get("stop_reason") is not None and not isinstance(payload.get("stop_reason"), str):
        return "status_artifact_invalid_type"
    steps = payload.get("steps")
    if steps is not None and (type(steps) is not int or steps < 0):
        return "status_artifact_invalid_type"
    created_at = payload.get("created_at")
    if created_at is not None and _parse_status_timestamp(created_at) is None:
        return "status_artifact_invalid_timestamp"
    return None


def _validate_checkpoint_fields(payload: Mapping[str, Any]) -> str | None:
    if not payload:
        return "status_artifact_invalid_type"
    version = payload.get("version")
    if version is not None and (type(version) is not int or version < 1):
        return "status_artifact_invalid_type"
    step = payload.get("step")
    if step is not None and (type(step) is not int or step < 0):
        return "status_artifact_invalid_type"
    finished = payload.get("finished")
    if finished is not None and not isinstance(finished, bool):
        return "status_artifact_invalid_type"
    status = payload.get("status")
    if status is not None and not isinstance(status, str):
        return "status_artifact_invalid_type"
    role = payload.get("role")
    if role is not None and not isinstance(role, str):
        return "status_artifact_invalid_type"
    stage = payload.get("stage")
    if stage is not None and not isinstance(stage, (str, Mapping)):
        return "status_artifact_invalid_type"
    return None


def _status_attempt_id(value: Any) -> str | None:
    """Return a normalized non-empty attempt identity, otherwise ``None``."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    return text


def _handoff_superseded_by_checkpoint(
    handoff: Mapping[str, Any] | None,
    checkpoint: Mapping[str, Any] | None,
) -> bool:
    """Return True only for a definite receipt/checkpoint attempt mismatch.

    Missing, untyped, empty, or unreadable identities keep the existing
    handoff-first precedence so legacy artifacts are not invalidated.
    """
    if not isinstance(handoff, Mapping) or not isinstance(checkpoint, Mapping):
        return False
    receipt_id = _status_attempt_id(handoff.get("receipt_id"))
    attempt_id = _status_attempt_id(checkpoint.get("handoff_attempt_id"))
    if receipt_id is None or attempt_id is None:
        return False
    return receipt_id != attempt_id


def _is_forbidden_api_path(path: str) -> bool:
    for prefix in _FORBIDDEN_API_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _is_explicit_forbidden_steer(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    for key in ("surface", "action", "cmd", "kind"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip().lower() in _FORBIDDEN_STEER_ACTIONS:
            return True
    for key in ("messages", "command", "shell", "file_path", "content", "patch"):
        if key in payload:
            return True
    return False


def _format_url_host(host: str) -> str:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(ip, ipaddress.IPv6Address):
        return f"[{ip}]"
    return str(ip)


def _address_family_for_host(host: str) -> socket.AddressFamily:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return socket.AF_INET
    return socket.AF_INET6 if isinstance(ip, ipaddress.IPv6Address) else socket.AF_INET


def _deliver_steer(handler: Any, validated: dict[str, Any]) -> None:
    if handler is None:
        return
    if callable(handler):
        handler(dict(validated))
        return
    override_id = str(validated.get("request_id") or f"web-{uuid.uuid4().hex[:12]}")
    if hasattr(handler, "submit") and callable(handler.submit):
        handler.submit(override_id, validated["kind"], validated["text"])
        return
    store = getattr(handler, "store", None)
    if store is not None and hasattr(store, "submit") and callable(store.submit):
        store.submit(override_id, validated["kind"], validated["text"])
        return
    raise TypeError("steer_handler must be callable, SteerStore, or LocalSteerTransport")


def _default_status_snapshot(
    session_id: str | None,
    session_dir: Path | None,
    broker: WebStreamBroker,
) -> dict[str, Any]:
    ring = broker.ring
    snapshot: dict[str, Any] = {
        "session_id": session_id,
        "state": "idle",
        "epoch": ring.epoch,
        "seq": ring.seq,
        "cursor": ring.cursor,
        "truncation_watermark": ring.truncation_watermark,
        "available_from_seq": ring.available_from_seq,
        "capabilities": list(WEB_CAPABILITIES),
    }
    if session_dir is not None:
        handoff = _read_safe_json_file(session_dir / "handoff.json")
        ckpt: dict[str, Any] | None = None
        supersede_handoff = False
        if handoff and _status_attempt_id(handoff.get("receipt_id")) is not None:
            ckpt = _read_safe_json_file(session_dir / "checkpoint.json")
            supersede_handoff = _handoff_superseded_by_checkpoint(handoff, ckpt)
        if handoff and not supersede_handoff:
            snapshot["state"] = str(handoff.get("status") or handoff.get("outcome") or "finished")
            if handoff.get("stop_reason") is not None:
                snapshot["stop_reason"] = handoff.get("stop_reason")
            if handoff.get("steps") is not None:
                snapshot["steps"] = handoff.get("steps")
        else:
            if ckpt is None:
                ckpt = _read_safe_json_file(session_dir / "checkpoint.json")
            if ckpt:
                checkpoint_valid = _validate_checkpoint_fields(ckpt) is None
                snapshot["state"] = (
                    "finished" if checkpoint_valid and ckpt.get("finished") is True else "active"
                )
                if ckpt.get("step") is not None:
                    snapshot["step"] = ckpt.get("step")
                if ckpt.get("stage") is not None:
                    snapshot["stage"] = ckpt.get("stage")
                if ckpt.get("role") is not None:
                    snapshot["role"] = ckpt.get("role")
    return _sanitize_status_snapshot_values(snapshot)


def _build_observed_status_response(
    session_id: str | None,
    session_dir: Path | None,
    broker: WebStreamBroker,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the additive ``view=observed`` response without altering legacy fields.

    Legacy ``state`` is populated with the same fallback rules as the default
    snapshot; truthfulness is carried by ``observed_at``/``freshness``/
    ``observation``/``error``.  No extra files are read: only the existing
    ``handoff.json``/``checkpoint.json`` paths are inspected, once each.
    """
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    observed_at = _format_status_utc(now_dt)
    ring = broker.ring
    raw_snapshot: dict[str, Any] = {
        "session_id": session_id,
        "state": "idle",
        "epoch": ring.epoch,
        "seq": ring.seq,
        "cursor": ring.cursor,
        "truncation_watermark": ring.truncation_watermark,
        "available_from_seq": ring.available_from_seq,
        "capabilities": list(WEB_CAPABILITIES),
    }

    source = "none"
    status_label = "unknown"
    freshness = "unknown"
    freshness_reason = "session_dir_not_configured"
    state_observed = False
    artifact_mtime_iso: str | None = None
    timestamp_source: str | None = None
    age_seconds: float | None = None
    error: dict[str, Any] | None = None
    if session_dir is None:
        error = _make_status_error(
            "status_source_unconfigured",
            "unknown",
            "status session directory is not configured",
        )

    if session_dir is not None:
        handoff = _read_status_artifact(session_dir / "handoff.json")
        handoff_payload = handoff.payload if handoff.state == "ok" and handoff.payload else None
        checkpoint: _StatusArtifactRead | None = None
        checkpoint_payload: dict[str, Any] | None = None
        supersede_handoff = False
        if handoff_payload and _status_attempt_id(handoff_payload.get("receipt_id")) is not None:
            checkpoint = _read_status_artifact(session_dir / "checkpoint.json")
            checkpoint_payload = (
                checkpoint.payload if checkpoint.state == "ok" and checkpoint.payload else None
            )
            supersede_handoff = _handoff_superseded_by_checkpoint(handoff_payload, checkpoint_payload)
            if not supersede_handoff:
                checkpoint = None
                checkpoint_payload = None
        if handoff_payload and not supersede_handoff:
            raw_snapshot["state"] = str(
                handoff_payload.get("status") or handoff_payload.get("outcome") or "finished"
            )
            if handoff_payload.get("stop_reason") is not None:
                raw_snapshot["stop_reason"] = handoff_payload.get("stop_reason")
            if handoff_payload.get("steps") is not None:
                raw_snapshot["steps"] = handoff_payload.get("steps")
        else:
            if checkpoint is None:
                checkpoint = _read_status_artifact(session_dir / "checkpoint.json")
                checkpoint_payload = (
                    checkpoint.payload if checkpoint.state == "ok" and checkpoint.payload else None
                )
            if checkpoint_payload:
                checkpoint_valid = _validate_checkpoint_fields(checkpoint_payload) is None
                raw_snapshot["state"] = (
                    "finished"
                    if checkpoint_valid and checkpoint_payload.get("finished") is True
                    else "active"
                )
                if checkpoint_payload.get("step") is not None:
                    raw_snapshot["step"] = checkpoint_payload.get("step")
                if checkpoint_payload.get("stage") is not None:
                    raw_snapshot["stage"] = checkpoint_payload.get("stage")
                if checkpoint_payload.get("role") is not None:
                    raw_snapshot["role"] = checkpoint_payload.get("role")

        if handoff.state != "missing" and not supersede_handoff:
            source = "handoff.json"
            if handoff.mtime is not None:
                mtime_dt = _status_mtime_datetime(handoff.mtime)
                if mtime_dt is not None:
                    artifact_mtime_iso = _format_status_utc(mtime_dt)
            if handoff.state != "ok":
                status_label = "unreadable"
                freshness_reason = "artifact_unreadable"
                error = _status_artifact_error(source, handoff.state)
            elif not handoff_payload:
                status_label = "unreadable"
                freshness_reason = "artifact_invalid"
                error = _make_status_error(
                    "status_artifact_invalid_type",
                    "invalid",
                    f"{source}: status artifact must be a non-empty object",
                )
            else:
                invalid_code = _validate_handoff_fields(handoff_payload)
                if invalid_code is not None:
                    status_label = "unreadable"
                    freshness_reason = "artifact_invalid"
                    error = _make_status_error(
                        invalid_code,
                        "invalid",
                        f"{source}: status artifact has invalid fields",
                    )
                else:
                    if handoff_payload.get("created_at") is not None:
                        timestamp = _parse_status_timestamp(handoff_payload.get("created_at"))
                        timestamp_source = "created_at"
                    else:
                        timestamp = _status_mtime_datetime(handoff.mtime)
                        timestamp_source = "mtime" if timestamp is not None else None
                    if timestamp is None:
                        freshness_reason = "timestamp_unavailable"
                        error = _make_status_error(
                            "status_observation_timestamp_unavailable",
                            "unknown",
                            f"{source}: status artifact timestamp is unavailable",
                        )
                    else:
                        age = now_dt.timestamp() - timestamp.timestamp()
                        if not math.isfinite(age):
                            freshness_reason = "timestamp_unavailable"
                            error = _make_status_error(
                                "status_observation_timestamp_unavailable",
                                "unknown",
                                f"{source}: status artifact timestamp is unavailable",
                            )
                        elif age < 0:
                            freshness_reason = "artifact_timestamp_in_future"
                            error = _make_status_error(
                                "status_observation_clock_skew",
                                "unknown",
                                f"{source}: status artifact timestamp is in the future",
                            )
                        elif age > _STATUS_STALE_AFTER_SECONDS:
                            freshness = "stale"
                            status_label = "stale"
                            freshness_reason = "artifact_older_than_freshness_window"
                            state_observed = True
                            age_seconds = round(age, 3)
                            error = _make_status_error(
                                "status_observation_stale",
                                "stale",
                                f"{source}: status artifact is older than {int(_STATUS_STALE_AFTER_SECONDS)} seconds",
                            )
                        else:
                            freshness = "fresh"
                            status_label = "observed"
                            freshness_reason = "within_freshness_window"
                            state_observed = True
                            age_seconds = round(age, 3)
        elif checkpoint is not None and checkpoint.state != "missing":
            source = "checkpoint.json"
            if checkpoint.mtime is not None:
                mtime_dt = _status_mtime_datetime(checkpoint.mtime)
                if mtime_dt is not None:
                    artifact_mtime_iso = _format_status_utc(mtime_dt)
            if checkpoint.state != "ok":
                status_label = "unreadable"
                freshness_reason = "artifact_unreadable"
                error = _status_artifact_error(source, checkpoint.state)
            elif not checkpoint_payload:
                status_label = "unreadable"
                freshness_reason = "artifact_invalid"
                error = _make_status_error(
                    "status_artifact_invalid_type",
                    "invalid",
                    f"{source}: status artifact must be a non-empty object",
                )
            else:
                invalid_code = _validate_checkpoint_fields(checkpoint_payload)
                if invalid_code is not None:
                    status_label = "unreadable"
                    freshness_reason = "artifact_invalid"
                    error = _make_status_error(
                        invalid_code,
                        "invalid",
                        f"{source}: status artifact has invalid fields",
                    )
                else:
                    timestamp = _status_mtime_datetime(checkpoint.mtime)
                    timestamp_source = "mtime" if timestamp is not None else None
                    if timestamp is None:
                        freshness_reason = "timestamp_unavailable"
                        error = _make_status_error(
                            "status_observation_timestamp_unavailable",
                            "unknown",
                            f"{source}: status artifact timestamp is unavailable",
                        )
                    else:
                        age = now_dt.timestamp() - timestamp.timestamp()
                        if not math.isfinite(age):
                            freshness_reason = "timestamp_unavailable"
                            error = _make_status_error(
                                "status_observation_timestamp_unavailable",
                                "unknown",
                                f"{source}: status artifact timestamp is unavailable",
                            )
                        elif age < 0:
                            freshness_reason = "artifact_timestamp_in_future"
                            error = _make_status_error(
                                "status_observation_clock_skew",
                                "unknown",
                                f"{source}: status artifact timestamp is in the future",
                            )
                        elif age > _STATUS_STALE_AFTER_SECONDS:
                            freshness = "stale"
                            status_label = "stale"
                            freshness_reason = "artifact_older_than_freshness_window"
                            state_observed = True
                            age_seconds = round(age, 3)
                            error = _make_status_error(
                                "status_observation_stale",
                                "stale",
                                f"{source}: status artifact is older than {int(_STATUS_STALE_AFTER_SECONDS)} seconds",
                            )
                        else:
                            freshness = "fresh"
                            status_label = "observed"
                            freshness_reason = "within_freshness_window"
                            state_observed = True
                            age_seconds = round(age, 3)
        else:
            freshness_reason = "status_artifact_missing"
            error = _make_status_error(
                "status_artifact_missing",
                "unknown",
                "status artifacts handoff.json and checkpoint.json are missing",
            )

    try:
        safe_snapshot = _sanitize_json_structure(raw_snapshot, _OBSERVED_SANITIZE_LIMITS)
        if not isinstance(safe_snapshot, dict):
            raise _StatusSanitizeError("unsupported_type")
        redacted_snapshot = safe_snapshot
    except _StatusSanitizeError as exc:
        if exc.reason == "redaction_collision":
            status_label = "unknown"
            freshness = "unknown"
            freshness_reason = "redaction_collision"
            state_observed = False
            age_seconds = None
            error = _make_status_error(
                "status_redaction_collision",
                "invalid",
                "status response redaction collision",
            )
        elif exc.reason == "redaction_unavailable":
            status_label = "unknown"
            freshness = "unknown"
            freshness_reason = "redaction_unavailable"
            state_observed = False
            age_seconds = None
            error = _make_status_error(
                "status_redaction_unavailable",
                "unreadable",
                "status response redaction unavailable",
            )
        else:
            status_label = "unreadable"
            freshness = "unknown"
            freshness_reason = "artifact_invalid"
            state_observed = False
            age_seconds = None
            error = _make_status_error(
                "status_artifact_invalid_type",
                "invalid",
                f"{source}: status artifact contains invalid values",
            )
        try:
            fallback_snapshot = _default_status_snapshot(session_id, session_dir, broker)
            if not isinstance(fallback_snapshot, dict):
                raise _StatusSanitizeError("unsupported_type")
            try:
                safe_fallback = _sanitize_json_structure(fallback_snapshot, _OBSERVED_SANITIZE_LIMITS)
                redacted_snapshot = safe_fallback if isinstance(safe_fallback, dict) else fallback_snapshot
            except Exception:
                # _default_status_snapshot already fails closed with safe placeholders.
                redacted_snapshot = fallback_snapshot
        except Exception:
            redacted_snapshot = _safe_base_status_snapshot(session_id, broker)
    except Exception:
        status_label = "unreadable"
        freshness = "unknown"
        freshness_reason = "artifact_invalid"
        state_observed = False
        age_seconds = None
        error = _make_status_error(
            "status_artifact_invalid_type",
            "invalid",
            f"{source}: status artifact contains invalid values",
        )
        redacted_snapshot = _safe_base_status_snapshot(session_id, broker)

    observation: dict[str, Any] = {
        "source": source,
        "status": status_label,
        "state_observed": state_observed,
        "artifact_mtime": artifact_mtime_iso,
        "timestamp_source": timestamp_source,
        "age_seconds": age_seconds,
        "stale_after_seconds": _STATUS_STALE_AFTER_SECONDS,
        "freshness_reason": freshness_reason,
    }
    return {
        **redacted_snapshot,
        "ok": True,
        "schema": _STATUS_OBSERVED_SCHEMA,
        "observed_at": observed_at,
        "freshness": freshness,
        "observation": observation,
        "error": error,
    }


def _build_provider_observed_status_response(
    custom: Mapping[str, Any],
    broker: WebStreamBroker,
    *,
    session_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    now_dt = (now or datetime.now(UTC)).astimezone(UTC)
    sanitized_provider = _sanitize_json_structure(custom, _OBSERVED_SANITIZE_LIMITS)
    if not isinstance(sanitized_provider, dict):
        raise _StatusSanitizeError("invalid_mapping")
    raw_snapshot = dict(sanitized_provider)
    ring = broker.ring
    raw_snapshot.setdefault("session_id", session_id)
    raw_snapshot.setdefault("epoch", ring.epoch)
    raw_snapshot.setdefault("seq", ring.seq)
    raw_snapshot.setdefault("cursor", ring.cursor)
    raw_snapshot.setdefault("truncation_watermark", ring.truncation_watermark)
    raw_snapshot.setdefault("available_from_seq", ring.available_from_seq)
    raw_snapshot["capabilities"] = list(WEB_CAPABILITIES)
    redacted_snapshot = _sanitize_json_structure(raw_snapshot, _OBSERVED_SANITIZE_LIMITS)
    if not isinstance(redacted_snapshot, dict):
        raise _StatusSanitizeError("invalid_mapping")
    observation = {
        "source": "status_provider",
        "status": "observed",
        "state_observed": True,
        "artifact_mtime": None,
        "timestamp_source": None,
        "age_seconds": None,
        "stale_after_seconds": _STATUS_STALE_AFTER_SECONDS,
        "freshness_reason": "provider_has_no_artifact_timestamp",
    }
    return {
        **redacted_snapshot,
        "ok": True,
        "schema": _STATUS_OBSERVED_SCHEMA,
        "observed_at": _format_status_utc(now_dt),
        "freshness": "unknown",
        "observation": observation,
        "error": None,
    }


def _default_review_snapshot(
    session_id: str | None,
    session_dir: Path | None,
) -> dict[str, Any] | None:
    if session_dir is None:
        return None
    card = _read_safe_json_file(session_dir / "summary-card.json")
    if card is not None:
        return _redact_obj(card)
    handoff = _read_safe_json_file(session_dir / "handoff.json")
    if handoff is not None:
        return _redact_obj({
            "version": 1,
            "session": session_id or handoff.get("session_id") or "",
            "status": str(handoff.get("status") or "finish"),
            "summary": str(handoff.get("summary") or ""),
            "changes": [],
            "evidence": [],
            "limitations": [],
            "assumptions": [],
            "kpis": [],
        })
    return None


def _render_passive_html(
    *,
    status_payload: Mapping[str, Any],
    review_card: Mapping[str, Any] | None,
) -> str:
    esc = html.escape
    sid = status_payload.get("session_id") or "default"
    state = status_payload.get("state") or "idle"
    cursor = status_payload.get("cursor") or f"{status_payload.get('epoch', 1)}:{status_payload.get('seq', 0)}"
    watermark = status_payload.get("truncation_watermark", 0)
    caps = ", ".join(str(c) for c in status_payload.get("capabilities", WEB_CAPABILITIES))

    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f'<meta http-equiv="Content-Security-Policy" content="{esc(_STRICT_HTML_CSP, quote=True)}">',
        "<title>Sqwidix Web View</title>",
        "<style>",
        "body{font:1rem/1.5 system-ui,sans-serif;margin:1.5rem auto;max-width:50rem;padding:0 1rem}",
        "section{border:1px solid #8884;border-radius:8px;padding:1rem;margin:1rem 0}",
        "h1,h2{margin:0 0 .5rem} dl{display:grid;grid-template-columns:max-content 1fr;gap:.35rem 1rem}",
        "dt{font-weight:600} dd{margin:0} textarea,select,button{font:inherit}",
        "textarea{width:100%;box-sizing:border-box;margin:.5rem 0}",
        "</style></head><body>",
        "<main>",
        "<h1>Sqwidix Web (Read-Only + Steer)</h1>",
        "<section><h2>Status</h2><dl>",
        f"<dt>Session</dt><dd>{esc(str(sid), quote=True)}</dd>",
        f"<dt>State</dt><dd>{esc(str(state), quote=True)}</dd>",
        f"<dt>Cursor</dt><dd>{esc(str(cursor), quote=True)}</dd>",
        f"<dt>Truncation Watermark</dt><dd>{esc(str(watermark), quote=True)}</dd>",
        f"<dt>Capabilities</dt><dd>{esc(caps, quote=True)}</dd>",
        "</dl></section>",
        "<section><h2>Review</h2>",
    ]
    if review_card:
        card_status = review_card.get("status", "")
        summary = review_card.get("summary", "")
        parts.append(f"<p><strong>Card Status:</strong> {esc(str(card_status), quote=True)}</p>")
        parts.append(f"<p>{esc(str(summary), quote=True)}</p>")
        changes = review_card.get("changes")
        if isinstance(changes, list) and changes:
            parts.append("<h3>Changes</h3><ul>")
            for item in changes[:32]:
                parts.append(f"<li>{esc(str(item), quote=True)}</li>")
            parts.append("</ul>")
        evidence = review_card.get("evidence")
        if isinstance(evidence, list) and evidence:
            parts.append("<h3>Evidence</h3><ul>")
            for item in evidence[:32]:
                parts.append(f"<li>{esc(str(item), quote=True)}</li>")
            parts.append("</ul>")
    else:
        parts.append("<p>No summary card recorded yet.</p>")
    parts.extend([
        "</section>",
        "<section><h2>Steer</h2>",
        '<form method="post" action="/api/steer">',
        '<label for="steer-kind">Kind</label> ',
        '<select id="steer-kind" name="kind">',
        '<option value="steer">steer</option>',
        '<option value="note">note</option>',
        '<option value="goal">goal</option>',
        "</select>",
        '<textarea id="steer-text" name="text" rows="3" maxlength="4096" '
        'placeholder="Lightweight steer note (chat/write/exec disabled)"></textarea>',
        '<button type="submit">Send Steer</button>',
        "</form></section>",
        "</main></body></html>",
    ])
    return "\n".join(parts)


def _render_review_html(card: Mapping[str, Any] | None) -> str:
    if card:
        try:
            from sqwidix.summary_cards import render_html

            return render_html(card)
        except Exception:
            pass
    return _render_passive_html(
        status_payload={"session_id": "", "state": "review", "capabilities": WEB_CAPABILITIES},
        review_card=card,
    )


class _WebGatewayHandler(http.server.BaseHTTPRequestHandler):
    """HTTP/SSE/WebSocket request handler for ``WebGatewayServer``."""

    protocol_version = "HTTP/1.1"
    server: WebGatewayServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if self.server.verbose:
            super().log_message(format, *args)

    def _collect_headers(self) -> tuple[dict[str, str] | None, tuple[int, str, str] | None]:
        for hname in ("Host", "Origin"):
            values = self.headers.get_all(hname) or []
            if len(values) > 1:
                return None, (403, "duplicate_header", f"duplicate {hname} header")
        for hname in ("Cookie", "X-Forwarded-Proto"):
            values = self.headers.get_all(hname) or []
            if len(values) > 1:
                return None, (400, "duplicate_header", f"duplicate {hname} header")
        return {k: v for k, v in self.headers.items()}, None

    def _remote_addr(self) -> str:
        if self.client_address:
            return str(self.client_address[0])
        return ""

    def _pairing_client_id(self, headers: Mapping[str, str]) -> str:
        remote = self._remote_addr() or "unknown"
        if self.server.gate.config.trusted_proxies:
            from .web_auth import is_trusted_proxy

            if is_trusted_proxy(remote, self.server.gate.config.trusted_proxies):
                xff = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                if xff:
                    return f"{remote}:{xff}"
        return remote

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
        extra_headers: Mapping[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)
        self.wfile.flush()

    def _send_json(
        self,
        status: int,
        payload: Mapping[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            status,
            body,
            content_type="application/json; charset=utf-8",
            extra_headers=extra_headers,
            head_only=head_only,
        )

    def _send_error_json(
        self,
        status: int,
        code: str,
        message: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self._send_json(
            status,
            {"ok": False, "error": message, "code": code},
            extra_headers=extra_headers,
            head_only=head_only,
        )

    def _fence_and_auth(
        self,
        headers: Mapping[str, str],
        *,
        require_session: bool,
        is_websocket: bool = False,
    ):
        return self.server.gate.authorize_request(
            method=self.command,
            headers=headers,
            remote_addr=self._remote_addr(),
            is_websocket=is_websocket,
            is_https=self.server.is_tls,
            require_session=require_session,
        )

    def _read_body_bytes(self) -> tuple[bytes | None, tuple[int, str, str] | None]:
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None:
            return b"", None
        try:
            length = int(raw_cl.strip())
        except ValueError:
            return None, (400, "invalid_content_length", "invalid Content-Length")
        if length < 0:
            return None, (400, "invalid_content_length", "negative Content-Length")
        if length > _MAX_HTTP_BODY_BYTES:
            return None, (413, "payload_too_large", "request body too large")
        if length == 0:
            return b"", None
        data = self.rfile.read(length)
        if len(data) != length:
            return None, (400, "incomplete_body", "incomplete request body")
        return data, None

    def _parse_json_body(self) -> tuple[dict[str, Any] | None, tuple[int, str, str] | None]:
        raw, err = self._read_body_bytes()
        if err is not None:
            return None, err
        assert raw is not None
        if not raw.strip():
            return {}, None
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError):
            return None, (400, "invalid_json", "request body must be valid JSON")
        if not isinstance(parsed, dict):
            return None, (400, "invalid_json", "JSON body must be an object")
        return parsed, None

    def _parse_steer_body(self) -> tuple[Any, tuple[int, str, str] | None]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype == "application/x-www-form-urlencoded":
            raw, err = self._read_body_bytes()
            if err is not None:
                return None, err
            assert raw is not None
            try:
                form = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            except UnicodeDecodeError:
                return None, (400, "invalid_form", "invalid UTF-8 in form body")
            payload: dict[str, Any] = {}
            for key, values in form.items():
                payload[key] = values[0] if len(values) == 1 else values
            return payload, None
        return self._parse_json_body()

    def _clean_redirect_location(self, path: str, query_params: dict[str, list[str]]) -> str:
        clean_path = "/" + path.lstrip("/") if path else "/"
        filtered = {k: v for k, v in query_params.items() if k != "token"}
        if not filtered:
            return clean_path
        return f"{clean_path}?{urlencode(filtered, doseq=True)}"

    def _parse_stream_params(
        self,
        headers: Mapping[str, str],
        query_params: dict[str, list[str]],
    ) -> tuple[int | None, int, frozenset[str] | None, tuple[int, str, str] | None]:
        last_event_id = headers.get("Last-Event-ID")
        if last_event_id is None:
            for k, v in headers.items():
                if k.lower() == "last-event-id":
                    last_event_id = v
                    break
        raw_after = query_params.get("after", [None])[-1]
        cursor_raw = last_event_id if (last_event_id is not None and last_event_id.strip()) else raw_after
        try:
            after_epoch, after_seq = parse_cursor(cursor_raw)
        except WebStreamError as exc:
            return None, 0, None, (400, "invalid_cursor", str(exc))

        raw_surfaces: list[str] = []
        for val in query_params.get("surface", []):
            if val:
                raw_surfaces.append(val)
        for val in query_params.get("surfaces", []):
            for item in val.split(","):
                stripped = item.strip()
                if stripped:
                    raw_surfaces.append(stripped)
        surfaces: frozenset[str] | None = None
        if raw_surfaces:
            try:
                surfaces = validate_web_surfaces(raw_surfaces)
            except WebSurfaceError as exc:
                return None, 0, None, (403, "disallowed_surface", str(exc))
        return after_epoch, after_seq, surfaces, None

    def _handle_bootstrap_exchange(
        self,
        *,
        path: str,
        query_params: dict[str, list[str]],
        headers: Mapping[str, str],
        head_only: bool,
    ) -> None:
        tokens = query_params.get("token", [])
        if len(tokens) != 1 or not tokens[0]:
            self._send_error_json(401, "invalid_token", "invalid or expired bootstrap token", head_only=head_only)
            return
        try:
            issued = self.server.gate.exchange_bootstrap_token(
                tokens[0],
                headers=headers,
                remote_addr=self._remote_addr(),
                is_https=self.server.is_tls,
            )
        except WebAuthTokenError as exc:
            self._send_error_json(401, exc.code, str(exc), head_only=head_only)
            return

        location = self._clean_redirect_location(path, query_params)
        extra = dict(issued.headers)
        extra["Location"] = location
        extra["Referrer-Policy"] = "no-referrer"
        extra["Pragma"] = "no-cache"
        self._send_bytes(
            302,
            b"",
            content_type="text/plain; charset=utf-8",
            extra_headers=extra,
            head_only=head_only,
        )

    def _handle_sse(
        self,
        *,
        after_epoch: int | None,
        after_seq: int,
        surfaces: frozenset[str] | None,
    ) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        broker = self.server.broker
        try:
            self.wfile.write(format_sse_retry(self.server.config.sse_retry_ms))
            replay_slice = broker.replay(
                after_epoch=after_epoch,
                after_seq=after_seq,
                surfaces=surfaces,
            )
            for ev in replay_slice.with_control_events:
                self.wfile.write(format_sse_event(ev))
            self.wfile.flush()

            cur_epoch = replay_slice.epoch
            cur_seq = replay_slice.seq
            last_keepalive = 0.0
            keepalive_interval = self.server.config.sse_keepalive_seconds

            while not self.server.is_stopping:
                step = min(0.25, keepalive_interval)
                live = broker.wait_for_events(
                    after_epoch=cur_epoch,
                    after_seq=cur_seq,
                    timeout=step,
                    surfaces=surfaces,
                )
                if self.server.is_stopping:
                    break
                if live.resync_required or live.events:
                    for ev in live.with_control_events:
                        self.wfile.write(format_sse_event(ev))
                    self.wfile.flush()
                    cur_epoch = live.epoch
                    cur_seq = live.seq
                    last_keepalive = 0.0
                else:
                    last_keepalive += step
                    if last_keepalive >= keepalive_interval:
                        self.wfile.write(format_sse_keepalive())
                        self.wfile.flush()
                        last_keepalive = 0.0
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
            return

    def _handle_websocket(
        self,
        *,
        headers: Mapping[str, str],
        after_epoch: int | None,
        after_seq: int,
        surfaces: frozenset[str] | None,
    ) -> None:
        try:
            ws_headers = build_ws_handshake_headers(headers)
        except WebSocketProtocolError as exc:
            self._send_error_json(400, "websocket_handshake_error", str(exc))
            return

        self.close_connection = True
        self.send_response_only(101, "Switching Protocols")
        for key, value in ws_headers.items():
            self.send_header(key, value)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.flush()

        broker = self.server.broker
        write_lock = threading.Lock()
        ws_closed = threading.Event()
        direct_ack_cursors: set[tuple[int, int]] = set()
        direct_lock = threading.Lock()

        def send_frame(raw: bytes) -> bool:
            with write_lock:
                try:
                    self.wfile.write(raw)
                    self.wfile.flush()
                    return True
                except (OSError, ValueError):
                    ws_closed.set()
                    return False

        def send_event(ev: StreamEvent) -> bool:
            return send_frame(encode_ws_text(json.dumps(ev.to_dict(), ensure_ascii=False, separators=(",", ":"))))

        self.server._register_ws(self.connection)
        try:
            replay_slice = broker.replay(
                after_epoch=after_epoch,
                after_seq=after_seq,
                surfaces=surfaces,
            )
            for ev in replay_slice.with_control_events:
                if not send_event(ev):
                    return

            cursor_state = [replay_slice.epoch, replay_slice.seq]

            def _writer_loop() -> None:
                while not ws_closed.is_set() and not self.server.is_stopping:
                    live = broker.wait_for_events(
                        after_epoch=cursor_state[0],
                        after_seq=cursor_state[1],
                        timeout=0.25,
                        surfaces=surfaces,
                    )
                    if ws_closed.is_set() or self.server.is_stopping:
                        break
                    if live.control_event is not None:
                        if not send_event(live.control_event):
                            break
                    for ev in live.events:
                        with direct_lock:
                            already_acked = (ev.epoch, ev.seq) in direct_ack_cursors
                            if already_acked:
                                direct_ack_cursors.discard((ev.epoch, ev.seq))
                        if already_acked:
                            continue
                        if not send_event(ev):
                            return
                    cursor_state[0] = live.epoch
                    cursor_state[1] = live.seq

            writer_thread = threading.Thread(target=_writer_loop, daemon=True)
            writer_thread.start()

            max_ws = self.server.config.ws_max_payload_bytes
            frag_opcode: int | None = None
            frag_chunks: list[bytes] = []
            frag_bytes = 0

            while not ws_closed.is_set() and not self.server.is_stopping:
                try:
                    frame = decode_ws_frame(self.rfile, max_payload_bytes=max_ws, require_mask=True)
                except WebSocketFrameTooLarge:
                    if not self.server.is_stopping:
                        send_frame(encode_ws_close(1009, "frame too large"))
                    break
                except WebSocketProtocolError:
                    if not self.server.is_stopping:
                        send_frame(encode_ws_close(1002, "protocol error"))
                    break
                except (OSError, ValueError):
                    break

                op = frame.opcode
                if op == WS_OP_PING:
                    send_frame(encode_ws_pong(frame.payload))
                    continue
                if op == WS_OP_PONG:
                    continue
                if op == WS_OP_CLOSE:
                    try:
                        parse_ws_close(frame.payload)
                    except WebSocketProtocolError:
                        send_frame(encode_ws_close(1002, "invalid close"))
                    else:
                        send_frame(encode_ws_close(1000, ""))
                    break

                if op == WS_OP_CONTINUATION:
                    if frag_opcode is None:
                        send_frame(encode_ws_close(1002, "unexpected continuation"))
                        break
                    frag_bytes += len(frame.payload)
                    if frag_bytes > max_ws:
                        send_frame(encode_ws_close(1009, "message too large"))
                        break
                    frag_chunks.append(frame.payload)
                    if not frame.fin:
                        continue
                    op = frag_opcode
                    payload_bytes = b"".join(frag_chunks)
                    frag_opcode = None
                    frag_chunks.clear()
                    frag_bytes = 0
                elif not frame.fin:
                    if frag_opcode is not None:
                        send_frame(encode_ws_close(1002, "nested fragment"))
                        break
                    frag_opcode = op
                    frag_chunks = [frame.payload]
                    frag_bytes = len(frame.payload)
                    continue
                else:
                    if frag_opcode is not None:
                        send_frame(encode_ws_close(1002, "interleaved data frame"))
                        break
                    payload_bytes = frame.payload

                if op == WS_OP_BINARY:
                    send_frame(encode_ws_close(1003, "binary frames unsupported"))
                    break

                if op != WS_OP_TEXT:
                    continue

                try:
                    text_msg = payload_bytes.decode("utf-8")
                    msg_obj = json.loads(text_msg, parse_constant=_reject_json_constant)
                except (UnicodeDecodeError, ValueError):
                    send_frame(encode_ws_text(json.dumps({
                        "type": "error",
                        "ok": False,
                        "accepted": False,
                        "code": "invalid_json",
                        "error": "websocket text frame must be valid JSON",
                    })))
                    continue

                if _is_explicit_forbidden_steer(msg_obj):
                    send_frame(encode_ws_text(json.dumps({
                        "type": "error",
                        "ok": False,
                        "accepted": False,
                        "code": "disallowed_surface",
                        "error": "chat/write/exec actions are forbidden on the web surface",
                    })))
                    continue

                try:
                    ev, ack_payload = self.server.accept_steer(
                        msg_obj,
                        before_publish=lambda seq_key: _record_ack_cursor(direct_lock, direct_ack_cursors, seq_key),
                    )
                except WebSurfaceError as exc:
                    send_frame(encode_ws_text(json.dumps({
                        "type": "error",
                        "ok": False,
                        "accepted": False,
                        "code": "invalid_steer",
                        "error": str(exc),
                    })))
                    continue
                except Exception as exc:
                    code = "steer_queue_full" if type(exc).__name__ == "SteerQueueFullError" else "steer_rejected"
                    send_frame(encode_ws_text(json.dumps({
                        "type": "error",
                        "ok": False,
                        "accepted": False,
                        "code": code,
                        "error": str(exc),
                    })))
                    continue

                ack_frame = {
                    "type": "steer.ack",
                    "ok": True,
                    "accepted": True,
                    "epoch": ev.epoch,
                    "seq": ev.seq,
                    "cursor": ev.cursor,
                    "surface": ev.surface,
                    "kind": ev.kind,
                    "data": ev.data,
                    **({"request_id": ack_payload["request_id"]} if "request_id" in ack_payload else {}),
                }
                send_frame(encode_ws_text(json.dumps(ack_frame, ensure_ascii=False, separators=(",", ":"))))

            ws_closed.set()
            writer_thread.join(timeout=1.0)
        finally:
            ws_closed.set()
            self.server._unregister_ws(self.connection)

    def _dispatch_get(self, *, head_only: bool = False) -> None:
        headers, hdr_err = self._collect_headers()
        if hdr_err is not None:
            self._send_error_json(*hdr_err, head_only=head_only)
            return
        assert headers is not None

        parsed = urlsplit(self.path)
        path = parsed.path or "/"
        query_params = parse_qs(parsed.query, keep_blank_values=True)

        fence = self._fence_and_auth(headers, require_session=False)
        if not fence.allowed:
            self._send_error_json(fence.status_code, fence.error_code or "fence_rejected", fence.reason, head_only=head_only)
            return

        if _is_forbidden_api_path(path):
            self._send_error_json(403, "disallowed_surface", "surface is forbidden on thin web gateway", head_only=head_only)
            return

        if not head_only and "token" in query_params:
            self._handle_bootstrap_exchange(
                path=path,
                query_params=query_params,
                headers=headers,
                head_only=head_only,
            )
            return

        is_ws_route = path == "/api/ws"
        decision = self._fence_and_auth(headers, require_session=True, is_websocket=is_ws_route)
        if not decision.allowed:
            self._send_error_json(
                decision.status_code,
                decision.error_code or "unauthorized",
                decision.reason,
                head_only=head_only,
            )
            return

        if path == "/":
            status_payload = self.server.get_status_snapshot()
            review_card = self.server.get_review_snapshot()
            page = _render_passive_html(status_payload=status_payload, review_card=review_card)
            self._send_bytes(
                200,
                page.encode("utf-8"),
                content_type="text/html; charset=utf-8",
                extra_headers={
                    "Content-Security-Policy": _STRICT_HTML_CSP,
                    "X-Frame-Options": "DENY",
                    "Referrer-Policy": "no-referrer",
                },
                head_only=head_only,
            )
            return

        if path == "/api/status":
            view_values = query_params.get("view")
            if view_values is None:
                try:
                    snapshot = self.server.get_status_snapshot()
                    if not isinstance(snapshot, dict):
                        raise TypeError("invalid snapshot")
                except Exception:
                    snapshot = _legacy_status_failure_snapshot(
                        self.server.config.session_id,
                        self.server.broker,
                        "status_artifact_unreadable",
                        "unreadable",
                        "status snapshot could not be read",
                    )
                self._send_json(200, {**snapshot, "ok": True}, head_only=head_only)
                return
            if len(view_values) != 1 or view_values[0] not in _STATUS_ALLOWED_VIEWS:
                self._send_error_json(
                    400,
                    "invalid_view",
                    "status view must be 'observed'",
                    head_only=head_only,
                )
                return
            try:
                observed_payload = self.server.get_observed_status_response()
                if not isinstance(observed_payload, dict):
                    raise TypeError("invalid observed payload")
            except Exception:
                observed_payload = _provider_observed_failure_response(
                    self.server.config.session_id,
                    self.server.broker,
                    code="status_provider_invalid",
                    category="invalid",
                    message="status observation could not be produced",
                    freshness_reason="provider_invalid",
                    source="status_provider" if self.server._status_provider is not None else "none",
                )
            self._send_json(200, observed_payload, head_only=head_only)
            return

        if path == "/api/review":
            card = self.server.get_review_snapshot()
            fmt = query_params.get("format", [""])[-1].strip().lower()
            if fmt == "html":
                doc = _render_review_html(card)
                self._send_bytes(
                    200,
                    doc.encode("utf-8"),
                    content_type="text/html; charset=utf-8",
                    extra_headers={
                        "Content-Security-Policy": _STRICT_HTML_CSP,
                        "X-Frame-Options": "DENY",
                        "Referrer-Policy": "no-referrer",
                    },
                    head_only=head_only,
                )
                return
            ring = self.server.broker.ring
            self._send_json(
                200,
                {
                    "ok": True,
                    "session_id": self.server.config.session_id,
                    "epoch": ring.epoch,
                    "seq": ring.seq,
                    "cursor": ring.cursor,
                    "capabilities": list(WEB_CAPABILITIES),
                    "summary_card": card,
                },
                head_only=head_only,
            )
            return

        if path == "/api/stream":
            after_epoch, after_seq, surfaces, param_err = self._parse_stream_params(headers, query_params)
            if param_err is not None:
                self._send_error_json(*param_err, head_only=head_only)
                return
            if head_only:
                self._send_bytes(200, b"", content_type="text/event-stream; charset=utf-8", head_only=True)
                return
            self._handle_sse(after_epoch=after_epoch, after_seq=after_seq, surfaces=surfaces)
            return

        if path == "/api/ws":
            if head_only:
                self._send_error_json(405, "method_not_allowed", "GET required for websocket", extra_headers={"Allow": "GET"}, head_only=True)
                return
            after_epoch, after_seq, surfaces, param_err = self._parse_stream_params(headers, query_params)
            if param_err is not None:
                self._send_error_json(*param_err)
                return
            self._handle_websocket(
                headers=headers,
                after_epoch=after_epoch,
                after_seq=after_seq,
                surfaces=surfaces,
            )
            return

        if path in ("/api/steer", "/api/pair/create", "/api/pair/redeem"):
            self._send_error_json(
                405,
                "method_not_allowed",
                f"{self.command} is not allowed on {path}",
                extra_headers={"Allow": "POST"},
                head_only=head_only,
            )
            return

        self._send_error_json(404, "not_found", "route not found", head_only=head_only)

    def do_GET(self) -> None:
        self._dispatch_get(head_only=False)

    def do_HEAD(self) -> None:
        self._dispatch_get(head_only=True)

    def do_POST(self) -> None:
        headers, hdr_err = self._collect_headers()
        if hdr_err is not None:
            self._send_error_json(*hdr_err)
            return
        assert headers is not None

        path = urlsplit(self.path).path or "/"

        fence = self._fence_and_auth(headers, require_session=False)
        if not fence.allowed:
            self._send_error_json(fence.status_code, fence.error_code or "fence_rejected", fence.reason)
            return

        if _is_forbidden_api_path(path):
            self._send_error_json(403, "disallowed_surface", "surface is forbidden on thin web gateway")
            return

        if path == "/api/pair/redeem":
            body, body_err = self._parse_json_body()
            if body_err is not None:
                self._send_error_json(*body_err)
                return
            assert body is not None
            code = body.get("code")
            if not isinstance(code, str) or not code.strip():
                self._send_error_json(400, "invalid_pairing_code", "pairing code must be a non-empty string")
                return
            client_id = self._pairing_client_id(headers)
            try:
                issued = self.server.gate.redeem_pairing_code(
                    code,
                    client_id=client_id,
                    headers=headers,
                    remote_addr=self._remote_addr(),
                    is_https=self.server.is_tls,
                )
            except PairingRateLimitedError as exc:
                retry_secs = max(1, int(math.ceil(exc.retry_after)))
                self._send_json(
                    429,
                    {
                        "ok": False,
                        "error": str(exc),
                        "code": exc.code,
                        "retry_after": exc.retry_after,
                    },
                    extra_headers={"Retry-After": str(retry_secs)},
                )
                return
            except WebAuthPairingError as exc:
                self._send_error_json(401, exc.code, str(exc))
                return

            self._send_json(
                200,
                {
                    "ok": True,
                    "session_id": issued.session_id,
                    "subject": issued.subject,
                    "expires_at": issued.expires_at,
                },
                extra_headers=issued.headers,
            )
            return

        decision = self._fence_and_auth(headers, require_session=True)
        if not decision.allowed:
            self._send_error_json(decision.status_code, decision.error_code or "unauthorized", decision.reason)
            return

        if path == "/api/pair/create":
            body, body_err = self._parse_json_body()
            if body_err is not None:
                self._send_error_json(*body_err)
                return
            assert body is not None
            label = body.get("label")
            ttl = body.get("ttl_seconds")
            if ttl is not None:
                if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(float(ttl)) or float(ttl) <= 0:
                    self._send_error_json(400, "invalid_config", "ttl_seconds must be a positive number")
                    return
                ttl = float(ttl)
            try:
                info = self.server.gate.create_pairing_code(ttl_seconds=ttl, label=label)
            except PairingLimitError as exc:
                self._send_error_json(429, exc.code, str(exc))
                return
            except WebAuthConfigError as exc:
                self._send_error_json(400, exc.code, str(exc))
                return

            self._send_json(
                200,
                {
                    "ok": True,
                    "code_id": info.code_id,
                    "code": info.code,
                    "created_at": info.created_at,
                    "expires_at": info.expires_at,
                    "ttl_seconds": info.ttl_seconds,
                    "label": info.label,
                },
            )
            return

        if path == "/api/steer":
            payload, body_err = self._parse_steer_body()
            if body_err is not None:
                self._send_error_json(*body_err)
                return
            if _is_explicit_forbidden_steer(payload):
                self._send_error_json(
                    403,
                    "disallowed_surface",
                    "chat/write/exec actions are forbidden on the web surface",
                )
                return
            try:
                ev, validated = self.server.accept_steer(payload)
            except WebSurfaceError as exc:
                self._send_error_json(400, "invalid_steer", str(exc))
                return
            except Exception as exc:
                cls_name = type(exc).__name__
                status = 429 if cls_name == "SteerQueueFullError" else 409 if cls_name == "SteerConflictError" else 400
                self._send_error_json(status, cls_name, str(exc))
                return

            self._send_json(
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "epoch": ev.epoch,
                    "seq": ev.seq,
                    "cursor": ev.cursor,
                    "kind": validated["kind"],
                    "event": ev.to_dict(),
                    **({"request_id": validated["request_id"]} if "request_id" in validated else {}),
                },
            )
            return

        if path in ("/", "/api/status", "/api/review", "/api/stream", "/api/ws"):
            self._send_error_json(
                405,
                "method_not_allowed",
                f"POST is not allowed on {path}",
                extra_headers={"Allow": "GET"},
            )
            return

        self._send_error_json(404, "not_found", "route not found")

    def _reject_unsupported_method(self) -> None:
        headers, hdr_err = self._collect_headers()
        if hdr_err is not None:
            self._send_error_json(*hdr_err)
            return
        assert headers is not None
        path = urlsplit(self.path).path or "/"
        decision = self._fence_and_auth(headers, require_session=False)
        if not decision.allowed:
            self._send_error_json(decision.status_code, decision.error_code or "fence_rejected", decision.reason)
            return
        if _is_forbidden_api_path(path):
            self._send_error_json(403, "disallowed_surface", "surface is forbidden on thin web gateway")
            return
        self._send_error_json(405, "method_not_allowed", f"{self.command} is not allowed")

    do_PUT = _reject_unsupported_method
    do_PATCH = _reject_unsupported_method
    do_DELETE = _reject_unsupported_method
    do_OPTIONS = _reject_unsupported_method


def _record_ack_cursor(
    lock: threading.Lock,
    bucket: set[tuple[int, int]],
    cursor_pair: tuple[int, int],
) -> None:
    with lock:
        bucket.add(cursor_pair)


class WebGatewayServer(http.server.ThreadingHTTPServer):
    """Loopback-first threaded HTTP + SSE + RFC 6455 WebSocket gateway."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        config: WebGatewayConfig,
        *,
        gate: WebAuthGate | None = None,
        broker: WebStreamBroker | None = None,
        steer_handler: Any = None,
        status_provider: Callable[[], Mapping[str, Any]] | None = None,
        review_provider: Callable[[], Mapping[str, Any] | None] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        signing_key: bytes | str | None = None,
        verbose: bool = False,
    ) -> None:
        canonical_host = validate_web_bind_host(
            config.host,
            allow_non_loopback=config.allow_non_loopback,
        )
        self.address_family = _address_family_for_host(canonical_host)
        self.config = config
        self.verbose = verbose
        self.is_tls = ssl_context is not None or config.scheme == "https"
        self._ssl_context = ssl_context
        self._stop_event = threading.Event()
        self._serving = False
        self._thread: threading.Thread | None = None
        self._ws_lock = threading.Lock()
        self._ws_conns: set[socket.socket] = set()
        self._steer_lock = threading.Lock()

        if gate is not None:
            validate_web_bind_host(
                gate.config.bind_host,
                allow_non_loopback=gate.config.allow_non_loopback,
            )
            self.gate = gate
        else:
            auth_cfg = WebAuthConfig(
                bind_host=canonical_host,
                port=config.port if config.port > 0 else None,
                allow_non_loopback=config.allow_non_loopback,
                allowed_hosts=config.allowed_hosts,
                allowed_origins=config.allowed_origins,
                scheme="https" if self.is_tls else config.scheme,
                cookie_name=config.cookie_name,
                bootstrap_ttl_seconds=config.bootstrap_ttl_seconds,
                session_ttl_seconds=config.session_ttl_seconds,
                pairing_ttl_seconds=config.pairing_ttl_seconds,
                pairing_max_attempts=config.pairing_max_attempts,
                pairing_lockout_seconds=config.pairing_lockout_seconds,
                pairing_storage_path=config.pairing_storage_path,
                trusted_proxies=config.trusted_proxies,
            )
            self.gate = WebAuthGate(auth_cfg, signing_key=signing_key)

        self._steer_handler = steer_handler
        if self._steer_handler is None and config.session_dir is not None:
            try:
                from sqwidix.steer_store import SteerStore

                self._steer_handler = SteerStore(config.session_dir)
            except Exception:
                self._steer_handler = None

        self.broker = broker or WebStreamBroker(
            max_events=config.max_events,
            max_steer_bytes=config.max_steer_bytes,
        )
        self._status_provider = status_provider
        self._review_provider = review_provider

        super().__init__((canonical_host, config.port), _WebGatewayHandler)

        actual_port = int(self.server_address[1])
        if self.gate.config.port is None:
            self.gate.config = dataclasses.replace(self.gate.config, port=actual_port)

    def server_bind(self) -> None:
        super().server_bind()
        if self._ssl_context is not None:
            self.socket = self._ssl_context.wrap_socket(self.socket, server_side=True)

    @property
    def bind_host(self) -> str:
        return self.config.host

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        scheme = "https" if self.is_tls else self.gate.config.scheme
        host = _format_url_host(self.bind_host)
        return f"{scheme}://{host}:{self.port}"

    @property
    def is_stopping(self) -> bool:
        return self._stop_event.is_set()

    def issue_bootstrap_token(self, ttl_seconds: float | None = None) -> str:
        return self.gate.issue_bootstrap_token(ttl_seconds=ttl_seconds)

    def bootstrap_url(self, token: str | None = None) -> str:
        tok = token if token is not None else self.issue_bootstrap_token()
        return f"{self.base_url}/?{urlencode({'token': tok})}"

    def accept_steer(
        self,
        payload: Any,
        *,
        before_publish: Callable[[tuple[int, int]], None] | None = None,
    ) -> tuple[StreamEvent, dict[str, Any]]:
        validated = validate_steer_payload(payload, max_bytes=self.config.max_steer_bytes)
        with self._steer_lock:
            _deliver_steer(self._steer_handler, validated)
            if before_publish is not None:
                ring = self.broker.ring
                with ring._lock:
                    next_cursor = (ring.epoch, ring.seq + 1)
                before_publish(next_cursor)
            event = self.broker.submit_steer(validated)
        return event, validated

    def get_status_snapshot(self) -> dict[str, Any]:
        if self._status_provider is not None:
            try:
                custom = self._status_provider()
            except Exception:
                return _legacy_status_failure_snapshot(
                    self.config.session_id,
                    self.broker,
                    "status_provider_unavailable",
                    "unreadable",
                    "status provider unavailable",
                )
            if not isinstance(custom, Mapping):
                return _legacy_status_failure_snapshot(
                    self.config.session_id,
                    self.broker,
                    "status_provider_invalid",
                    "invalid",
                    "status provider must return a mapping",
                )
            try:
                sanitized_provider = _sanitize_json_structure(custom, _LEGACY_SANITIZE_LIMITS)
                if not isinstance(sanitized_provider, dict):
                    raise _StatusSanitizeError("invalid_mapping")
                snapshot = dict(sanitized_provider)
                ring = self.broker.ring
                snapshot.setdefault("session_id", self.config.session_id)
                snapshot.setdefault("epoch", ring.epoch)
                snapshot.setdefault("seq", ring.seq)
                snapshot.setdefault("cursor", ring.cursor)
                snapshot.setdefault("truncation_watermark", ring.truncation_watermark)
                snapshot.setdefault("available_from_seq", ring.available_from_seq)
                snapshot["capabilities"] = list(WEB_CAPABILITIES)
                sanitized_snapshot = _sanitize_json_structure(snapshot, _LEGACY_SANITIZE_LIMITS)
                if isinstance(sanitized_snapshot, dict):
                    return sanitized_snapshot
                raise _StatusSanitizeError("invalid_mapping")
            except _StatusSanitizeError as exc:
                code, category, message, _ = _provider_sanitize_failure(exc.reason)
                return _legacy_status_failure_snapshot(
                    self.config.session_id,
                    self.broker,
                    code,
                    category,
                    message,
                )
            except Exception:
                return _legacy_status_failure_snapshot(
                    self.config.session_id,
                    self.broker,
                    "status_provider_invalid",
                    "invalid",
                    "status provider is invalid",
                )
        try:
            return _default_status_snapshot(self.config.session_id, self.config.session_dir, self.broker)
        except Exception:
            return _legacy_status_failure_snapshot(
                self.config.session_id,
                self.broker,
                "status_artifact_unreadable",
                "unreadable",
                "status snapshot could not be read",
            )

    def get_observed_status_response(self) -> dict[str, Any]:
        if self._status_provider is not None:
            try:
                raw = self._status_provider()
            except Exception:
                return _provider_observed_failure_response(
                    self.config.session_id,
                    self.broker,
                    code="status_provider_unavailable",
                    category="unreadable",
                    message="status provider unavailable",
                    freshness_reason="provider_unavailable",
                )
            if not isinstance(raw, Mapping):
                return _provider_observed_failure_response(
                    self.config.session_id,
                    self.broker,
                    code="status_provider_invalid",
                    category="invalid",
                    message="status provider must return a mapping",
                    freshness_reason="provider_invalid",
                )
            try:
                return _build_provider_observed_status_response(
                    raw,
                    self.broker,
                    session_id=self.config.session_id,
                )
            except _StatusSanitizeError as exc:
                code, category, message, freshness_reason = _provider_sanitize_failure(exc.reason)
                return _provider_observed_failure_response(
                    self.config.session_id,
                    self.broker,
                    code=code,
                    category=category,
                    message=message,
                    freshness_reason=freshness_reason,
                )
            except Exception:
                return _provider_observed_failure_response(
                    self.config.session_id,
                    self.broker,
                    code="status_provider_invalid",
                    category="invalid",
                    message="status provider contains invalid values",
                    freshness_reason="provider_invalid",
                )
        try:
            return _build_observed_status_response(
                self.config.session_id,
                self.config.session_dir,
                self.broker,
            )
        except Exception:
            return _provider_observed_failure_response(
                self.config.session_id,
                self.broker,
                code="status_artifact_invalid_type",
                category="invalid",
                message="status observation could not be read",
                freshness_reason="artifact_invalid",
                source="none",
            )

    def get_review_snapshot(self) -> dict[str, Any] | None:
        if self._review_provider is not None:
            raw = self._review_provider()
            return _redact_obj(dict(raw)) if raw is not None else None
        return _default_review_snapshot(self.config.session_id, self.config.session_dir)

    def _register_ws(self, conn: socket.socket) -> None:
        with self._ws_lock:
            self._ws_conns.add(conn)

    def _unregister_ws(self, conn: socket.socket) -> None:
        with self._ws_lock:
            self._ws_conns.discard(conn)

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        self._serving = True
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            self._serving = False

    def start(self) -> WebGatewayServer:
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop_event.clear()
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        with self.broker.ring._cond:
            self.broker.ring._cond.notify_all()
        with self._ws_lock:
            conns = list(self._ws_conns)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._serving or (self._thread is not None and self._thread.is_alive()):
            try:
                self.shutdown()
            except Exception:
                pass
        try:
            self.server_close()
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def close(self) -> None:
        self.stop()

    def __enter__(self) -> WebGatewayServer:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def build_web_gateway(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    allow_non_loopback: bool = False,
    allowed_hosts: Sequence[str] = (),
    allowed_origins: Sequence[str] = (),
    scheme: str = "http",
    session_id: str | None = None,
    session_dir: Path | str | None = None,
    pairing_storage_path: Path | str | None = None,
    trusted_proxies: Sequence[str] = (),
    cookie_name: str = DEFAULT_COOKIE_NAME,
    signing_key: bytes | str | None = None,
    bootstrap_ttl_seconds: float = DEFAULT_BOOTSTRAP_TTL_SECONDS,
    session_ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
    pairing_ttl_seconds: float = DEFAULT_PAIRING_TTL_SECONDS,
    pairing_max_attempts: int = DEFAULT_PAIRING_MAX_ATTEMPTS,
    pairing_lockout_seconds: float = DEFAULT_PAIRING_LOCKOUT_SECONDS,
    max_events: int = DEFAULT_REPLAY_CAPACITY,
    max_steer_bytes: int = DEFAULT_MAX_STEER_BYTES,
    ws_max_payload_bytes: int = DEFAULT_MAX_WS_PAYLOAD_BYTES,
    sse_keepalive_seconds: float = 15.0,
    gate: WebAuthGate | None = None,
    broker: WebStreamBroker | None = None,
    steer_handler: Any = None,
    steer_transport: Any = None,
    status_provider: Callable[[], Mapping[str, Any]] | None = None,
    review_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    ssl_context: ssl.SSLContext | None = None,
    verbose: bool = False,
) -> WebGatewayServer:
    """Validate configuration (refusing wildcards before bind) and build ``WebGatewayServer``."""
    cfg = WebGatewayConfig(
        host=host,
        port=port,
        allow_non_loopback=allow_non_loopback,
        allowed_hosts=tuple(allowed_hosts),
        allowed_origins=tuple(allowed_origins),
        scheme=scheme,
        session_id=session_id,
        session_dir=Path(session_dir) if session_dir is not None else None,
        pairing_storage_path=Path(pairing_storage_path) if pairing_storage_path is not None else None,
        trusted_proxies=tuple(trusted_proxies),
        cookie_name=cookie_name,
        bootstrap_ttl_seconds=bootstrap_ttl_seconds,
        session_ttl_seconds=session_ttl_seconds,
        pairing_ttl_seconds=pairing_ttl_seconds,
        pairing_max_attempts=pairing_max_attempts,
        pairing_lockout_seconds=pairing_lockout_seconds,
        max_events=max_events,
        max_steer_bytes=max_steer_bytes,
        ws_max_payload_bytes=ws_max_payload_bytes,
        sse_keepalive_seconds=sse_keepalive_seconds,
    )
    resolved_steer = steer_handler if steer_handler is not None else steer_transport
    return WebGatewayServer(
        cfg,
        gate=gate,
        broker=broker,
        steer_handler=resolved_steer,
        status_provider=status_provider,
        review_provider=review_provider,
        ssl_context=ssl_context,
        signing_key=signing_key,
        verbose=verbose,
    )
