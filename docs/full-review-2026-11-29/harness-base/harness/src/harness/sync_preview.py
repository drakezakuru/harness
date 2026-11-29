"""Read-only, metadata-only offline upload preview. Never execute these templates.

No file contents, keys, subprocesses or network are used. There is no remote diff,
revision/hash, free-space check, known_hosts verification or activation here.
"""

from __future__ import annotations

import fnmatch
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from harness.config import Config
from harness.profile import ServerProfile, label


class PreviewError(ValueError):
    """Fail closed without echoing untrusted paths or contents."""


# Match each component, at every depth. Intentionally broader than .gitignore:
# all dotfiles are omitted; no user-supplied filter can weaken the policy.
EXCLUDES = (
    ".*", "*secret*", "*credential*", "*cookie*", "*token*", "*password*",
    "*key*", "id_*", "*.pem", "*.p12", "*.pfx", "*.session*", "*.env", "*.env.*",
    "sessions", "artifacts", "runtime", "node_modules", "venv", "__pycache__",
    "reference", "postman", "logs", "*.log", "checkpoint*", "transcript*", "session.jsonl",
)
_SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_. -]{0,254}")
LIMITATIONS = (
    "Offline preview only; no rsync dry-run or remote comparison was performed.",
    "Manifest contains candidate regular files, not a coherent snapshot or content hash.",
    "Named exclusions cannot detect secrets inside otherwise ordinary source files.",
    "Remote symlinks, existing files, capacity and ownership are unknown; no activation is authorized.",
    "Host fingerprint is supplied metadata, not verified; key_ref is not resolved.",
    "Templates are deliberately non-executable; transport/key custody and conflicts remain undecided.",
    "Revalidate paths and build an immutable staging snapshot before any separately authorized upload.",
    "An upload never skips existing remote files; every new upload targets its own server-issued staging.",
)


@dataclass(frozen=True)
class OfflinePreview:
    source: str
    destination: str
    files: tuple[str, ...]
    excluded_count: int
    rsync_argv_template: tuple[str, ...]
    ssh_argv_template: tuple[str, ...]
    exclusions: tuple[str, ...] = EXCLUDES
    limitations: tuple[str, ...] = LIMITATIONS
    direction: str = "upload"
    mode: str = "offline preview"
    executable: bool = False

    @property
    def files_from_bytes(self) -> bytes:
        """Proposed --from0 manifest, not sent to a process or written to disk."""
        return b"".join(name.encode("utf-8") + b"\0" for name in self.files)


def _root(value: str) -> Path:
    if not isinstance(value, str) or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise PreviewError("source: invalid local folder")
    raw = Path(value)
    if ".." in raw.parts:
        raise PreviewError("source: traversal is not accepted")
    absolute = Path(os.path.abspath(raw))
    if any(not re.fullmatch(r"[A-Za-z0-9_. -]+", part) for part in absolute.parts[1:]):
        raise PreviewError("source: unsafe directory characters")
    # Reject symlink components, not merely symlinks which currently escape.
    for component in (*reversed(absolute.parents), absolute):
        if component.is_symlink():
            raise PreviewError("source: symlink component is not accepted")
    try:
        root = absolute.resolve(strict=True)
    except (OSError, RuntimeError):
        raise PreviewError("source: folder is unavailable") from None
    if not root.is_dir() or root == Path(root.anchor):
        raise PreviewError("source: expected a dedicated project folder")
    return root


def offline_upload_preview(cfg: Config, *, owner_id: str, staging_id: str) -> OfflinePreview:
    """Use the existing workspace/session config; no execution or direction switch.

    owner_id must come from an already authorized caller, not an HTTP request field.
    The staging label is not a revision and no remote directory is created.
    """
    profile: ServerProfile | None = cfg.server
    if profile is None:
        raise PreviewError("server: a validated profile is required")
    if owner_id != profile.owner_id:
        raise PreviewError("server: owner mismatch")
    try:
        label(staging_id, "staging_id")
    except ValueError:
        raise PreviewError("staging: invalid identifier") from None
    root = _root(cfg.workspace.root)
    session = Path(os.path.abspath(cfg.session.dir))
    if session == root or session in root.parents:
        raise PreviewError("source: overlaps the session boundary")
    blocked = [session]
    for secret in (cfg.model.key_file, cfg.notify.key_file if cfg.notify else None):
        if secret:
            # Lexical paths only: never open, stat or resolve real key files.
            blocked.append(Path(os.path.abspath(secret)))
    files: list[str] = []
    excluded = 0

    def visit(directory: Path) -> None:
        nonlocal excluded
        try:
            entries = sorted(directory.iterdir(), key=lambda path: path.name)
            for entry in entries:
                name = entry.name
                if any(fnmatch.fnmatchcase(name.lower(), pattern) for pattern in EXCLUDES) or entry in blocked:
                    excluded += 1
                    continue
                if not _SAFE_NAME.fullmatch(name):
                    raise PreviewError("source: unsafe filename in candidate tree")
                info = entry.lstat()
                if stat.S_ISLNK(info.st_mode):
                    raise PreviewError("source: symlinks are not supported")
                if stat.S_ISDIR(info.st_mode):
                    if info.st_dev != root.stat().st_dev:
                        raise PreviewError("source: mounted subtree is not supported")
                    visit(entry)
                elif stat.S_ISREG(info.st_mode):
                    if info.st_nlink != 1:
                        raise PreviewError("source: hardlinked files are not supported")
                    files.append(entry.relative_to(root).as_posix())
                else:
                    raise PreviewError("source: special files are not supported")
        except OSError:
            raise PreviewError("source: metadata unavailable; preview aborted") from None

    visit(root)
    destination = f"{profile.rsync_address}:{profile.workspace}/staging/{staging_id}/"
    # Deliberately invalid executable/transport: this is a description, not a
    # runnable command. No SSH default config, agent or real key can be used.
    ssh = (
        "<OFFLINE-SSH-NOT-EXECUTABLE>", "-F", "/dev/null", "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none", "-o", "UserKnownHostsFile=<VERIFIED-PIN-REQUIRED>",
        "-o", "GlobalKnownHostsFile=/dev/null", "-i", "<KEY-RESOLVER-REQUIRED>",
        "-p", str(profile.port),
    )
    argv = (
        "<OFFLINE-RSYNC-NOT-EXECUTABLE>", "--dry-run", "--itemize-changes",
        "--recursive", "--checksum", "--perms", "--mkpath", "--safe-links", "--protect-args",
        "--from0", "--files-from=-", "--rsh=<OFFLINE-TRANSPORT-REQUIRED>",
        *(f"--exclude={pattern}" for pattern in EXCLUDES),
        "--", str(root) + "/", destination,
    )
    return OfflinePreview(str(root), destination, tuple(files), excluded, argv, ssh)
