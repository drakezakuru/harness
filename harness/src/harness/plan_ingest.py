"""Harness plan ingestion: markdown plan docs -> deduplicated backlog packages.

The harness autopilot reads its own plan docs (and any extra "new squad" plan
roots) and turns stages/queue items into typed backlog tasks. The pipeline is
pure and deterministic: identical inputs produce byte-identical backlog JSON,
and writing it twice leaves the file untouched. Large or explicitly marked
items are routed to the owner gate instead of the automatic lane.

No network, no model calls, no imports of backend/dontdo: this module belongs
to the harness core and is safe to call from an offline controller.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

def exact_object(value: Any, keys: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise ValueError("invalid object fields")
    return value

SCHEMA_VERSION = "0.1"
MAX_PLAN_BYTES = 2 * 1024 * 1024
MAX_TITLE_CHARS = 240
DEFAULT_LARGE_TITLE_CHARS = 120
DEFAULT_OWNER_GATE_MARKERS = (
    "owner-gate", "owner_gate", "owner gate",
    "требует владельца", "решение владельца", "согласование владельца",
    "полный паритет", "полная приёмка", "итоговый сценарий",
)
_ITEM_KEYS = {
    "task_id", "source", "source_line", "section", "stage", "kind",
    "title", "detail", "state", "size", "gate", "fingerprint",
}
_DUPLICATE_KEYS = {"fingerprint", "task_id", "source", "source_line", "title"}
_SOURCE_KEYS = {"path", "sha256", "tasks", "stages"}
_SUMMARY_KEYS = {"sources", "items", "duplicates", "stages", "tasks", "auto", "owner_gate"}
_BACKLOG_KEYS = {"schema_version", "digest", "sources", "items", "duplicates", "summary"}

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_STAGE_RE = re.compile(r"^(?:Этап|этап|Stage|stage|Шаг|шаг)\s+([0-9]+[A-Za-z]?|[A-Za-z])\s*(?:[—–:-]\s*(.*))?$")
_NUMBERED_RE = re.compile(r"^\s*(\d{1,3})[.)]\s+(.+?)\s*$")
_CHECKBOX_RE = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class IngestPolicy:
    """Bounds and routing rules. Frozen so a run cannot mutate policy mid-flight."""

    large_title_chars: int = DEFAULT_LARGE_TITLE_CHARS
    owner_gate_markers: tuple[str, ...] = DEFAULT_OWNER_GATE_MARKERS
    max_title_chars: int = MAX_TITLE_CHARS
    max_plan_bytes: int = MAX_PLAN_BYTES
    gate_all: bool = False
    gate_none: bool = False

    def __post_init__(self) -> None:
        if not 8 <= self.large_title_chars <= self.max_title_chars:
            raise ValueError("invalid large_title_chars")
        if not 40 <= self.max_title_chars <= 2000:
            raise ValueError("invalid max_title_chars")
        if not 1024 <= self.max_plan_bytes <= 64 * 1024 * 1024:
            raise ValueError("invalid max_plan_bytes")
        if self.gate_all and self.gate_none:
            raise ValueError("gate_all and gate_none are mutually exclusive")
        if any(type(m) is not str or not m.strip() for m in self.owner_gate_markers):
            raise ValueError("invalid owner gate markers")


@dataclass(frozen=True)
class _Candidate:
    source: str
    source_line: int
    section: str
    stage: str
    kind: str
    title: str
    detail: str
    state: str


@dataclass(frozen=True)
class PlanTask:
    """One backlog item of the generated package."""

    task_id: str
    source: str
    source_line: int
    section: str
    stage: str
    kind: str
    title: str
    detail: str
    state: str
    size: str
    gate: str
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id, "source": self.source, "source_line": self.source_line,
            "section": self.section, "stage": self.stage, "kind": self.kind,
            "title": self.title, "detail": self.detail, "state": self.state,
            "size": self.size, "gate": self.gate, "fingerprint": self.fingerprint,
        }


@dataclass(frozen=True)
class Duplicate:
    """A plan occurrence suppressed by dedup, kept for a traceable report."""

    fingerprint: str
    task_id: str
    source: str
    source_line: int
    title: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint, "task_id": self.task_id, "source": self.source,
            "source_line": self.source_line, "title": self.title,
        }


@dataclass(frozen=True)
class IngestReport:
    """Complete backlog package with a content digest for idempotent writes."""

    digest: str
    sources: tuple[dict[str, Any], ...]
    items: tuple[PlanTask, ...]
    duplicates: tuple[Duplicate, ...]
    summary: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "digest": self.digest,
            "sources": [dict(s) for s in self.sources],
            "items": [i.to_dict() for i in self.items],
            "duplicates": [d.to_dict() for d in self.duplicates],
            "summary": dict(self.summary),
        }
        validate_backlog(payload)
        return payload

    def to_json(self) -> str:
        return canonical_json(self.to_dict())


def canonical_json(payload: dict[str, Any]) -> str:
    """Stable JSON: the same backlog always serializes to the same bytes."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def clean_title(text: str) -> str:
    """Strip markdown decoration without changing the meaning of a plan line."""
    value = _LINK_RE.sub(r"\1", text)
    value = value.replace("`", "").replace("**", "").replace("__", "")
    value = _TAG_RE.sub("", value)
    value = re.sub(r"^\s*[-*+]\s+", "", value)
    return _SPACE_RE.sub(" ", value).strip()


def normalize_title(title: str) -> str:
    """Dedup key: case/whitespace/punctuation insensitive, markdown already removed."""
    value = clean_title(title).casefold()
    value = re.sub(r"[^\w\u0400-\u04ff]+", " ", value, flags=re.UNICODE)
    return _SPACE_RE.sub(" ", value).strip()


def fingerprint(title: str) -> str:
    normalized = normalize_title(title)
    if not normalized:
        raise ValueError("empty fingerprint")
    return sha256_text(normalized)


def default_plan_roots(repo_root: Path | None = None) -> tuple[Path, ...]:
    """Find the harness plan directory from the checkout or the current directory."""
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.append(Path(repo_root))
    here = Path(__file__).resolve()
    candidates.extend([here.parents[2], here.parents[3], Path.cwd()])
    roots: list[Path] = []
    for base in candidates:
        try:
            plan_dir = base / "harness" / "docs" / "ПЛАНЫ"
        except (IndexError, OSError):
            continue
        if plan_dir.is_dir():
            resolved = plan_dir.resolve()
            if resolved not in roots:
                roots.append(resolved)
    return tuple(roots)


def discover_plan_files(roots: Any, *, max_bytes: int = MAX_PLAN_BYTES) -> tuple[Path, ...]:
    """Deterministic, deduplicated list of markdown plan files under given roots."""
    if isinstance(roots, (str, Path)):
        roots = [roots]
    found: dict[str, Path] = {}
    for raw in roots:
        root = Path(raw)
        if not root.exists():
            continue
        if root.is_file():
            paths = [root] if root.suffix.lower() == ".md" else []
        else:
            paths = [p for p in root.rglob("*.md") if p.is_file()]
        for path in paths:
            resolved = path.resolve()
            if any(part.startswith(".") or part == "__pycache__" for part in resolved.parts):
                continue
            if resolved.stat().st_size > max_bytes:
                continue
            found.setdefault(str(resolved), resolved)
    return tuple(sorted(found.values(), key=lambda p: str(p)))


def _source_name(path: Path, roots: Any) -> str:
    if isinstance(roots, (str, Path)):
        roots = [roots]
    for raw in roots:
        root = Path(raw).resolve()
        if root.is_dir():
            try:
                return path.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
    return path.name


def extract_tasks(markdown: str, *, source: str = "", policy: IngestPolicy | None = None) -> tuple[_Candidate, ...]:
    """Extract stage headings, numbered queue items and checkboxes from a plan doc.

    Fenced code is ignored: examples inside ``` blocks are not tasks. Stages are
    recognized in Russian and English (`Этап 3b — ...`, `Stage A: ...`, `Шаг 2 ...`).
    """
    rules = policy or IngestPolicy()
    candidates: list[_Candidate] = []
    headings: list[tuple[int, str]] = []
    stage_stack: list[str] = []
    fence: str | None = None
    for line_no, raw in enumerate(markdown.splitlines(), 1):
        fence_match = _FENCE_RE.match(raw)
        if fence_match is not None:
            marker = fence_match.group(1)[0] * 3
            if fence is None:
                fence = marker
            elif marker == fence:
                fence = None
            continue
        if fence is not None:
            continue
        heading = _HEADING_RE.match(raw)
        if heading is not None:
            level, text = len(heading.group(1)), clean_title(heading.group(2))
            headings = [(lv, t) for lv, t in headings if lv < level]
            headings.append((level, text))
            stage = _STAGE_RE.match(text)
            if stage is not None:
                stage_id, tail = stage.group(1), clean_title(stage.group(2) or "")
                stage_stack = [(sid, ttl) for sid, ttl in stage_stack if ttl != text]
                stage_stack.append((stage_id, text))
                title = f"{stage_id}: {tail}" if tail else text
                if len(title) <= rules.max_title_chars:
                    candidates.append(_Candidate(source, line_no, text, stage_id, "stage", title, tail, "todo"))
            else:
                stage_stack = [(sid, ttl) for sid, ttl in stage_stack if ttl in [h[1] for h in headings]]
            continue
        numbered = _NUMBERED_RE.match(raw)
        checkbox = _CHECKBOX_RE.match(raw)
        if numbered is None and checkbox is None:
            continue
        if checkbox is not None:
            title, state = clean_title(checkbox.group(2)), ("done" if checkbox.group(1).lower() == "x" else "todo")
        else:
            assert numbered is not None
            title, state = clean_title(numbered.group(2)), "todo"
        if not 3 <= len(title) <= rules.max_title_chars or not normalize_title(title):
            continue
        section = headings[-1][1] if headings else ""
        stage = stage_stack[-1][0] if stage_stack else ""
        candidates.append(_Candidate(source, line_no, section, stage, "task", title, "", state))
    return tuple(candidates)


def _size(title: str, detail: str, policy: IngestPolicy) -> str:
    measure = max(len(title), len(detail))
    if measure >= policy.large_title_chars:
        return "large"
    if measure >= policy.large_title_chars // 2:
        return "medium"
    return "small"


def _gate(title: str, detail: str, size: str, policy: IngestPolicy) -> str:
    if policy.gate_all:
        return "owner_gate"
    if policy.gate_none:
        return "auto"
    haystack = f"{title} {detail}".casefold()
    if any(marker.casefold() in haystack for marker in policy.owner_gate_markers):
        return "owner_gate"
    return "owner_gate" if size == "large" else "auto"


def ingest(roots: Any, *, policy: IngestPolicy | None = None) -> IngestReport:
    """Build a backlog package from plan docs, deduplicating by normalized title."""
    rules = policy or IngestPolicy()
    paths = discover_plan_files(roots, max_bytes=rules.max_plan_bytes)
    tasks: list[PlanTask] = []
    duplicates: list[Duplicate] = []
    sources: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for path in paths:
        raw = path.read_bytes()
        if len(raw) > rules.max_plan_bytes:
            continue
        text = raw.decode("utf-8", errors="replace")
        source = _source_name(path, roots)
        candidates = extract_tasks(text, source=source, policy=rules)
        counts = {"stages": 0, "tasks": 0}
        for candidate in candidates:
            counts["stages" if candidate.kind == "stage" else "tasks"] += 1
            key = fingerprint(candidate.title)
            task_id = f"plan-{sha256_text(source + '|' + key)[:16]}"
            if key in seen:
                duplicates.append(Duplicate(key, seen[key], source, candidate.source_line, candidate.title))
                continue
            seen[key] = task_id
            size = _size(candidate.title, candidate.detail, rules)
            tasks.append(PlanTask(
                task_id=task_id, source=source, source_line=candidate.source_line,
                section=candidate.section, stage=candidate.stage, kind=candidate.kind,
                title=candidate.title, detail=candidate.detail, state=candidate.state,
                size=size, gate=_gate(candidate.title, candidate.detail, size, rules), fingerprint=key,
            ))
        sources.append({"path": source, "sha256": hashlib.sha256(raw).hexdigest(),
                        "tasks": counts["tasks"], "stages": counts["stages"]})
    tasks.sort(key=lambda t: (t.source, t.source_line, t.task_id))
    duplicates.sort(key=lambda d: (d.source, d.source_line, d.fingerprint))
    sources.sort(key=lambda s: s["path"])
    items = [t.to_dict() for t in tasks]
    digest_payload = {"schema_version": SCHEMA_VERSION, "items": items,
                      "sources": sources, "duplicates": [d.to_dict() for d in duplicates]}
    digest = sha256_text(json.dumps(digest_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    summary = {
        "sources": len(sources), "items": len(tasks), "duplicates": len(duplicates),
        "stages": sum(1 for t in tasks if t.kind == "stage"),
        "tasks": sum(1 for t in tasks if t.kind == "task"),
        "auto": sum(1 for t in tasks if t.gate == "auto"),
        "owner_gate": sum(1 for t in tasks if t.gate == "owner_gate"),
    }
    return IngestReport(digest, tuple(sources), tuple(tasks), tuple(duplicates), summary)


def validate_backlog(value: Any) -> dict[str, Any]:
    """Fail-closed schema check for a backlog package (no partial objects leak)."""
    exact_object(value, _BACKLOG_KEYS)
    if value["schema_version"] != SCHEMA_VERSION:
        raise ValueError("invalid backlog schema version")
    if type(value["digest"]) is not str or re.fullmatch(r"[0-9a-f]{64}", value["digest"]) is None:
        raise ValueError("invalid backlog digest")
    if any(type(value[k]) is not list for k in ("sources", "items", "duplicates")):
        raise ValueError("invalid backlog collections")
    exact_object(value["summary"], _SUMMARY_KEYS)
    for key, count in value["summary"].items():
        if type(count) is not int or count < 0:
            raise ValueError("invalid summary count")
    for source in value["sources"]:
        exact_object(source, _SOURCE_KEYS)
        if (type(source["path"]) is not str or type(source["sha256"]) is not str
                or re.fullmatch(r"[0-9a-f]{64}", source["sha256"]) is None):
            raise ValueError("invalid source entry")
        for key in ("tasks", "stages"):
            if type(source[key]) is not int or source[key] < 0:
                raise ValueError("invalid source counters")
    for item in value["items"]:
        _validate_item(item)
    for dup in value["duplicates"]:
        exact_object(dup, _DUPLICATE_KEYS)
        if (type(dup["fingerprint"]) is not str or type(dup["task_id"]) is not str
                or type(dup["source"]) is not str or type(dup["source_line"]) is not int
                or dup["source_line"] < 1 or type(dup["title"]) is not str):
            raise ValueError("invalid duplicate entry")
    summary = value["summary"]
    if summary["items"] != len(value["items"]) or summary["duplicates"] != len(value["duplicates"]):
        raise ValueError("summary does not match collections")
    if summary["sources"] != len(value["sources"]):
        raise ValueError("summary sources mismatch")
    if summary["auto"] + summary["owner_gate"] != len(value["items"]):
        raise ValueError("summary gates mismatch")
    if summary["stages"] + summary["tasks"] != len(value["items"]):
        raise ValueError("summary kinds mismatch")
    ids = [item["task_id"] for item in value["items"]]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate task ids")
    return value


def _validate_item(item: Any) -> None:
    exact_object(item, _ITEM_KEYS)
    if (type(item["task_id"]) is not str or re.fullmatch(r"plan-[0-9a-f]{16}", item["task_id"]) is None
            or type(item["source"]) is not str or type(item["section"]) is not str
            or type(item["stage"]) is not str or type(item["title"]) is not str
            or type(item["detail"]) is not str):
        raise ValueError("invalid item identity")
    if (type(item["source_line"]) is not int or item["source_line"] < 1
            or type(item["fingerprint"]) is not str or re.fullmatch(r"[0-9a-f]{64}", item["fingerprint"]) is None):
        raise ValueError("invalid item provenance")
    if item["kind"] not in ("stage", "task") or item["state"] not in ("todo", "done"):
        raise ValueError("invalid item kind/state")
    if item["size"] not in ("small", "medium", "large") or item["gate"] not in ("auto", "owner_gate"):
        raise ValueError("invalid item size/gate")
    if not item["title"].strip() or len(item["title"]) > MAX_TITLE_CHARS * 2:
        raise ValueError("invalid item title")


def write_backlog_if_changed(path: Any, report: IngestReport) -> bool:
    """Atomically persist the package; return True only when bytes actually changed.

    Re-running ingestion with unchanged plan docs leaves both content and mtime
    untouched, which makes controller retries harmless.
    """
    destination = Path(path)
    data = report.to_json().encode("utf-8")
    if destination.exists():
        if not destination.is_file():
            raise ValueError("backlog path is not a regular file")
        if destination.read_bytes() == data:
            return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, destination)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return True


def owner_gate_items(report: IngestReport) -> tuple[PlanTask, ...]:
    return tuple(item for item in report.items if item.gate == "owner_gate")


def auto_items(report: IngestReport) -> tuple[PlanTask, ...]:
    return tuple(item for item in report.items if item.gate == "auto")


def with_forced_gate(policy: IngestPolicy, *, gate_all: bool = False, gate_none: bool = False) -> IngestPolicy:
    return replace(policy, gate_all=gate_all, gate_none=gate_none)
