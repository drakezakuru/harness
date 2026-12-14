"""Reviewable memory inbox: the agent may only propose, a human approves, rejects or dry-runs.

Cross-session memory is opt-in (off by default). Candidates are stored as `.patch`
files (facts) or draft `SKILL.md` files (skills) in a 0700 directory with 0600 files;
secrets are redacted before anything touches the disk.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .memory import MemoryDB, normalize
from .safety import redact

_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ID = re.compile(r"^[a-z0-9]{6,32}$")
_RESERVED_DIRS = frozenset({"approved", "rejected"})
_HEADER = "# sqwidix-memory-proposal"
KIND_FACT = "fact"
KIND_SKILL = "skill"


class InboxError(ValueError):
    """Inbox misuse (disabled, unknown id, bad input)."""


class InboxDisabled(InboxError):
    """Cross-session memory is opt-in and currently off."""


@dataclass(frozen=True)
class Proposal:
    id: str
    kind: str
    title: str
    body: str
    path: Path
    status: str = "pending"


@dataclass(frozen=True)
class DryRun:
    id: str
    kind: str
    would_change: bool
    description: str


def _mkdir_private(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def _write_private(path: Path, text: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(path, 0o600)


def _clean(text: str) -> str:
    return redact(text).strip()


class AgentInbox:
    """The only memory surface exposed to the agent: propose, nothing else."""

    __slots__ = ("_inbox",)

    def __init__(self, inbox: MemoryInbox) -> None:
        self._inbox = inbox

    def propose(self, text: str, *, reason: str = "") -> str:
        return self._inbox._propose_fact(text, reason)

    def propose_skill(self, name: str, description: str, body: str) -> str:
        return self._inbox._propose_skill(name, description, body)


class MemoryInbox:
    """Human-facing review queue. Hand `agent_api()` (not this object) to the agent."""

    def __init__(self, root: str | Path, db: MemoryDB | None = None, *, user_id: str = "default",
                 skills_dir: str | Path | None = None, enabled: bool = False) -> None:
        self.root = Path(root)
        self.db = db
        self.user_id = user_id
        self.skills_dir = Path(skills_dir) if skills_dir is not None else None
        self.enabled = enabled

    # -- agent side -------------------------------------------------------
    def agent_api(self) -> AgentInbox:
        return AgentInbox(self)

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise InboxDisabled("cross-session memory is off (opt-in)")

    def _new_id(self) -> str:
        return f"{int(time.time()):x}{secrets.token_hex(3)}"

    def _prepare(self) -> None:
        _mkdir_private(self.root)

    def _propose_fact(self, text: str, reason: str) -> str:
        self._require_enabled()
        clean = " ".join(_clean(text).split())
        if len(clean) < 2:
            raise InboxError("empty proposal")
        why = " ".join(_clean(reason).split())
        pid = self._new_id()
        self._prepare()
        patch = (
            f"{_HEADER} id={pid} kind={KIND_FACT}\n"
            f"# reason: {why}\n"
            "--- a/memory/facts\n+++ b/memory/facts\n@@ -0,0 +1 @@\n"
            f"+{clean}\n"
        )
        _write_private(self.root / f"{pid}.patch", patch)
        return pid

    def _propose_skill(self, name: str, description: str, body: str) -> str:
        self._require_enabled()
        slug = name.strip().lower()
        if not _SLUG.match(slug):
            raise InboxError("invalid skill name")
        desc = " ".join(_clean(description).split())
        clean_body = _clean(body)
        if not clean_body:
            raise InboxError("empty skill body")
        pid = self._new_id()
        self._prepare()
        d = self.root / pid
        _mkdir_private(d)
        doc = f"---\nname: {slug}\ndescription: {desc}\n---\n\n{clean_body}\n"
        _write_private(d / "SKILL.md", doc)
        return pid

    # -- human side -------------------------------------------------------
    def _load(self, pid: str, *, status: str = "pending") -> Proposal:
        if not _ID.match(pid) or pid in _RESERVED_DIRS:
            raise InboxError("invalid proposal id")
        if status not in ("pending", "approved", "rejected"):
            raise InboxError(f"invalid status: {status}")
        base = self.root if status == "pending" else self.root / status
        patch, skill = base / f"{pid}.patch", base / pid / "SKILL.md"
        if patch.is_file() and not patch.is_symlink():
            lines = [ln[1:] for ln in patch.read_text(encoding="utf-8").splitlines()
                     if ln.startswith("+") and not ln.startswith("+++")]
            body = "\n".join(lines)
            return Proposal(pid, KIND_FACT, body[:60], body, patch, status)
        if skill.is_file() and not skill.is_symlink():
            text = skill.read_text(encoding="utf-8")
            m = re.search(r"^name: (.+)$", text, re.M)
            return Proposal(pid, KIND_SKILL, m.group(1) if m else pid, text, skill, status)
        raise InboxError(f"no such proposal: {pid}")

    def list(self, *, status: str = "pending") -> list[Proposal]:
        if status not in ("pending", "approved", "rejected"):
            raise InboxError(f"invalid status: {status}")
        base = self.root if status == "pending" else self.root / status
        if not base.is_dir():
            return []
        out = []
        for entry in sorted(base.iterdir()):
            if entry.is_symlink() or entry.name in _RESERVED_DIRS:
                continue
            if entry.name.endswith(".patch") and entry.is_file():
                pid = entry.name[:-6]
                if _ID.match(pid) and pid not in _RESERVED_DIRS:
                    out.append(self._load(pid, status=status))
            elif entry.is_dir() and (entry / "SKILL.md").is_file():
                pid = entry.name
                if _ID.match(pid) and pid not in _RESERVED_DIRS:
                    out.append(self._load(pid, status=status))
        return out

    def show(self, pid: str) -> Proposal:
        return self._load(pid)

    def dry_run(self, pid: str) -> DryRun:
        p = self._load(pid)
        if p.kind == KIND_FACT:
            if self.db is None:
                return DryRun(pid, p.kind, True, f"would add fact: {p.body}")
            known = {normalize(f.text) for f in self.db.facts(self.user_id)}
            if normalize(p.body) in known:
                return DryRun(pid, p.kind, False, f"fact already present: {p.body}")
            return DryRun(pid, p.kind, True, f"would add fact: {p.body}")
        target = self._skill_target(p)
        if target.exists():
            return DryRun(pid, p.kind, False, f"skill already exists: {target}")
        return DryRun(pid, p.kind, True, f"would install skill {p.title} at {target}")

    def _skill_target(self, p: Proposal) -> Path:
        if self.skills_dir is None:
            raise InboxError("skills_dir is not configured")
        if not _SLUG.match(p.title):
            raise InboxError("invalid skill name")
        return self.skills_dir / p.title / "SKILL.md"

    def approve(self, pid: str) -> str:
        p = self._load(pid)
        if p.kind == KIND_FACT:
            if self.db is None:
                raise InboxError("no memory database configured")
            self.db.add_fact(self.user_id, p.body, source="inbox")
            result = f"added fact: {p.body}"
        else:
            target = self._skill_target(p)
            if target.exists():
                raise InboxError(f"skill already exists: {target}")
            _mkdir_private(target.parent)
            _write_private(target, p.body)
            result = f"installed skill {p.title}"
        self._archive(p, "approved")
        return result

    def reject(self, pid: str) -> str:
        p = self._load(pid)
        self._archive(p, "rejected")
        return f"rejected {pid}"

    def _archive(self, p: Proposal, status: str) -> None:
        dest = self.root / status
        _mkdir_private(dest)
        src = p.path if p.kind == KIND_FACT else p.path.parent
        shutil.move(str(src), str(dest / src.name))


def handle_memory_inbox_command(inbox: MemoryInbox, args: str) -> str:
    """`/memory inbox [list|show ID|dry-run ID|approve ID|reject ID]` (human-facing)."""
    parts = args.split()
    cmd = parts[0] if parts else "list"
    try:
        if cmd == "list":
            items = inbox.list()
            return "\n".join(f"{p.id}  {p.kind}  {p.title}" for p in items) or "inbox is empty"
        if len(parts) < 2:
            return "usage: /memory inbox [list|show|dry-run|approve|reject] ID"
        pid = parts[1]
        if cmd == "show":
            return inbox.show(pid).body
        if cmd in ("dry-run", "dry_run"):
            return inbox.dry_run(pid).description
        if cmd == "approve":
            return inbox.approve(pid)
        if cmd == "reject":
            return inbox.reject(pid)
    except InboxError as exc:
        return f"error: {exc}"
    return "usage: /memory inbox [list|show|dry-run|approve|reject] ID"
