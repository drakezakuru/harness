"""Local server-profile values only: no enrollment, key custody, DNS or SSH.

This is an internal harness value, not a roy_nodes/API DTO. Key references are
opaque labels for a future owner-approved resolver, never secret values or paths.
"""

from __future__ import annotations

import base64
import ipaddress
import re
from dataclasses import dataclass, field, fields
from pathlib import PurePosixPath
from uuid import UUID


class ProfileError(ValueError):
    """Validation error; untrusted field values are never echoed."""


_LABEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_PROTECTED = {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "root", "run", "sbin", "sys", "usr", "var"}


def label(value: str, name: str) -> str:
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise ProfileError(f"{name}: expected an opaque identifier (1..64 ASCII characters)")
    return value


def host_address(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 253:
        raise ProfileError("host: expected an IP literal or ASCII hostname")
    if "%" in value:
        raise ProfileError("host: scoped IP literals are not supported")
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    # Numeric-looking invalid IPs must not silently become DNS names. No zone IDs,
    # brackets, URLs, SSH aliases/options, whitespace or trailing dots.
    if re.fullmatch(r"[0-9.]+", value) or ":" in value:
        raise ProfileError("host: invalid IP literal")
    parts = value.split(".")
    if any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part) for part in parts):
        raise ProfileError("host: invalid hostname")
    return value.lower()


def remote_workspace(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 1024:
        raise ProfileError("workspace: expected a dedicated absolute POSIX directory")
    parts = value[1:].split("/")
    if len(parts) < 2 or any(not _COMPONENT.fullmatch(part) or part in {".", ".."} for part in parts):
        raise ProfileError("workspace: noncanonical or unsafe directory")
    if parts[0] in _PROTECTED:
        raise ProfileError("workspace: system directory is not a project workspace")
    return str(PurePosixPath(value))


def host_fingerprint(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", value):
        raise ProfileError("fingerprint: expected an OpenSSH SHA256 host-key fingerprint")
    try:
        digest = base64.b64decode(value[7:] + "=", validate=True)
    except ValueError:
        raise ProfileError("fingerprint: invalid SHA256 encoding") from None
    if len(digest) != 32 or base64.b64encode(digest).decode().rstrip("=") != value[7:]:
        raise ProfileError("fingerprint: noncanonical SHA256 encoding")
    return value


def node_uuid(value: str) -> str:
    """Canonical lower-case UUID text of a server node; anything else is rejected, not rewritten."""
    try:
        parsed = UUID(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or str(parsed) != value:
        raise ProfileError("node_id: expected a canonical lower-case server UUID")
    return value


@dataclass(frozen=True)
class ServerProfile:
    owner_id: str
    server_id: str
    host: str
    user: str
    workspace: str
    fingerprint: str
    key_ref: str = field(repr=False)
    port: int = 22

    def __post_init__(self) -> None:
        label(self.owner_id, "owner_id")
        label(self.server_id, "server_id")
        label(self.key_ref, "key_ref")
        object.__setattr__(self, "host", host_address(self.host))
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ProfileError("port: expected an integer in 1..65535")
        if not isinstance(self.user, str) or not _USER.fullmatch(self.user):
            raise ProfileError("user: invalid SSH username")
        remote_workspace(self.workspace)
        host_fingerprint(self.fingerprint)

    def require_node_id(self) -> str:
        """Server node UUID for registry calls. A plain profile has none: a label is never converted implicitly."""
        raise ProfileError("node_id: the profile has no explicit server node UUID mapping")

    def with_node_id(self, node_id: str) -> MappedServerProfile:
        """Explicit label -> node UUID mapping. `server_id` stays the local label; the registry knows only UUIDs.

        A separate type keeps the TOML/config shape of `ServerProfile` unchanged (no new config key is invented).
        """
        values = {f.name: getattr(self, f.name) for f in fields(ServerProfile)}
        return MappedServerProfile(**values, node_id=node_uuid(node_id))

    @property
    def rsync_address(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.user}@{host}"


@dataclass(frozen=True)
class MappedServerProfile(ServerProfile):
    node_id: str = ""

    def __post_init__(self) -> None:
        ServerProfile.__post_init__(self)
        node_uuid(self.node_id)

    def require_node_id(self) -> str:
        return self.node_id
