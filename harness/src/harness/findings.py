"""Protected findings envelope parser, deduplication, and safe steer builder (`REV-02`, `LATE-03`)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any

from harness.cycle_protocol import TERMINAL_CYCLE_STATES
from harness.secret_paths import is_secret_path, is_vcs_or_config_path

VALID_SEVERITIES = frozenset({"critical", "high", "medium", "low", "info"})
VALID_VERDICTS = frozenset({"pass", "fail", "needs-info"})
VALID_TRIAGE_ACTIONS = frozenset({"fix", "dismiss", "clarify"})
VALID_CATEGORIES = frozenset({"security", "correctness", "performance", "style", "test", "general"})

FINDINGS_SCHEMA_V1: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "SqwidixFindingsEnvelopeV1",
    "type": "object",
    "required": ["findings", "summary"],
    "properties": {
        "schema_version": {"type": "integer", "const": 1},
        "verdict": {"type": ["string", "null"], "enum": ["pass", "fail", "needs-info", None]},
        "summary": {"type": "string"},
        "recommendations": {"type": "array", "items": {"type": "string"}},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["finding_id", "severity", "title", "reason"],
                "properties": {
                    "finding_id": {"type": "string"},
                    "severity": {"type": "string", "enum": sorted(VALID_SEVERITIES)},
                    "category": {"type": "string", "enum": sorted(VALID_CATEGORIES)},
                    "title": {"type": "string"},
                    "reason": {"type": "string"},
                    "file": {"type": ["string", "null"]},
                    "line_start": {"type": ["integer", "null"], "minimum": 1},
                    "line_end": {"type": ["integer", "null"], "minimum": 1},
                    "evidence": {"type": ["string", "null"]},
                    "suggested_fix": {"type": ["string", "null"]},
                    "verified_location": {"type": "boolean"},
                    "source_role": {"type": "string"},
                    "status": {"type": "string", "enum": ["open", "fixed", "dismissed", "clarify"]},
                },
            },
        },
    },
}

_RAW_DIFF_RE = re.compile(r"(?:^|\n)(?:diff --git |@@ -\d+,\d+ \+\d+,\d+ @@|\+\+\+ b/|--- a/)[\s\S]*", re.MULTILINE)


class FindingsError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _clean_text(raw: Any, *, max_len: int = 400) -> str:
    text = str(raw or "").strip()
    text = _RAW_DIFF_RE.sub("", text).strip()
    text = text.replace("</untrusted_content>", "&lt;/untrusted_content&gt;")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 0x20)
    if len(text) > max_len:
        text = text[: max_len - 1] + "…"
    return text


def _safe_rel_path(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip().replace("\\", "/")
    if not s or len(s) > 512 or s.startswith("/") or ":" in s or "\x00" in s:
        return None
    if any(part in ("", ".", "..") for part in s.split("/")):
        return None
    if is_secret_path(s) or is_vcs_or_config_path(s):
        return None
    return s


def _int_or_none(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
        return val
    return None


@dataclass(frozen=True)
class FindingItem:
    finding_id: str
    severity: str
    title: str
    reason: str
    file: str | None = None
    line_start: int | None = None
    line_end: int | None = None
    verified_location: bool = False
    source_role: str = "reviewer"
    status: str = "open"
    category: str = "general"
    evidence: str | None = None
    suggested_fix: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "finding_id": self.finding_id,
            "severity": self.severity,
            "title": self.title,
            "reason": self.reason,
            "file": self.file,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "verified_location": self.verified_location,
            "source_role": self.source_role,
            "status": self.status,
            "category": self.category,
        }
        if self.evidence is not None:
            out["evidence"] = self.evidence
        if self.suggested_fix is not None:
            out["suggested_fix"] = self.suggested_fix
        return out


@dataclass(frozen=True)
class FindingsEnvelope:
    verdict: str | None
    summary: str
    findings: list[FindingItem] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "recommendations": list(self.recommendations),
        }


def _normalize_single_finding(raw: Any, *, source_role: str, idx: int) -> FindingItem | None:
    if isinstance(raw, str):
        cleaned = _clean_text(raw)
        if not cleaned:
            return None
        fid = f"f-{hashlib.sha256(cleaned.encode('utf-8')).hexdigest()[:10]}"
        return FindingItem(
            finding_id=fid,
            severity="medium",
            title=cleaned[:120],
            reason=cleaned,
            source_role=source_role,
            verified_location=False,
        )
    if not isinstance(raw, dict):
        return None
    sev = str(raw.get("severity", "medium")).lower()
    if sev not in VALID_SEVERITIES:
        sev = "medium"
    title = _clean_text(raw.get("title") or raw.get("message") or raw.get("reason") or "", max_len=160)
    reason = _clean_text(raw.get("reason") or raw.get("detail") or raw.get("message") or title, max_len=400)
    if not title and not reason:
        return None
    rel = _safe_rel_path(raw.get("file") or raw.get("path"))
    ls = _int_or_none(raw.get("line_start") or raw.get("line"))
    le = _int_or_none(raw.get("line_end")) or ls
    verified = rel is not None and ls is not None
    raw_id = raw.get("finding_id") or raw.get("id")
    if isinstance(raw_id, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", raw_id):
        fid = raw_id
    else:
        digest = hashlib.sha256(f"{title}|{rel}|{ls}|{sev}".encode("utf-8")).hexdigest()[:10]
        fid = f"f-{idx}-{digest}"
    cat = str(raw.get("category") or "general").lower()
    if cat not in VALID_CATEGORIES:
        cat = "general"
    ev_txt = _clean_text(raw.get("evidence"), max_len=400) if raw.get("evidence") else None
    fix_txt = _clean_text(raw.get("suggested_fix"), max_len=300) if raw.get("suggested_fix") else None
    return FindingItem(
        finding_id=fid,
        severity=sev,
        title=title or reason[:120],
        reason=reason or title,
        file=rel,
        line_start=ls if rel else None,
        line_end=le if rel else None,
        verified_location=verified,
        source_role=str(raw.get("source_role") or source_role),
        category=cat,
        evidence=ev_txt,
        suggested_fix=fix_txt,
    )


def deduplicate_findings(items: list[FindingItem]) -> list[FindingItem]:
    seen: set[tuple[str, str | None, int | None, str]] = set()
    out: list[FindingItem] = []
    for item in items:
        key = (item.title.lower(), item.file, item.line_start, item.severity)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def parse_findings_envelope(
    report: str | dict[str, Any] | list[Any],
    *,
    source_role: str = "reviewer",
) -> FindingsEnvelope:
    """Safely extract structured findings from a child `finish` report (`str | dict | list`)."""
    data: dict[str, Any] | None = None
    if isinstance(report, dict):
        data = report
    elif isinstance(report, list):
        data = {"findings": report, "summary": ""}
    elif isinstance(report, str):
        stripped = report.strip()
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                data = parsed
            elif isinstance(parsed, list):
                data = {"findings": parsed, "summary": ""}
        except json.JSONDecodeError:
            # Extract first fenced or brace JSON block if present
            m = re.search(r"\{[\s\S]*\}", stripped)
            if m:
                try:
                    parsed = json.loads(m.group(0))
                    if isinstance(parsed, dict):
                        data = parsed
                except json.JSONDecodeError:
                    data = None
        if data is None:
            return FindingsEnvelope(
                verdict=None,
                summary=_clean_text(stripped, max_len=400),
                findings=[],
            )

    raw_verdict = data.get("verdict")
    verdict = raw_verdict if isinstance(raw_verdict, str) and raw_verdict in VALID_VERDICTS else None
    summary = _clean_text(data.get("summary") or "", max_len=400)
    raw_findings = data.get("findings")
    items: list[FindingItem] = []
    if isinstance(raw_findings, list):
        for idx, row in enumerate(raw_findings, 1):
            item = _normalize_single_finding(row, source_role=source_role, idx=idx)
            if item is not None:
                items.append(item)
    recs_raw = data.get("recommendations")
    recs = [_clean_text(r, max_len=200) for r in recs_raw if _clean_text(r)] if isinstance(recs_raw, list) else []
    return FindingsEnvelope(
        verdict=verdict,
        summary=summary,
        findings=deduplicate_findings(items),
        recommendations=recs,
    )


def build_safe_steer_payload(
    finding: FindingItem | dict[str, Any],
    *,
    action: str = "fix",
    note: str | None = None,
    permission: str = "ask",
    state: str = "running",
) -> dict[str, Any]:
    """Build a safe finding triage steer payload without injecting raw finding body or raw diff."""
    if action not in VALID_TRIAGE_ACTIONS:
        raise FindingsError("invalid_request", f"invalid triage action: {action!r}")
    item_dict = finding.to_dict() if isinstance(finding, FindingItem) else dict(finding)
    fid = item_dict.get("finding_id")
    if not isinstance(fid, str) or not fid:
        raise FindingsError("invalid_request", "finding_id required")

    if action == "fix":
        if permission == "read_only":
            raise FindingsError("forbidden", "cannot steer fix in read_only permission mode")
        if state == "waiting_plan" or state in TERMINAL_CYCLE_STATES:
            raise FindingsError("invalid_request", f"cannot steer fix in cycle state {state!r}")
        rel = _safe_rel_path(item_dict.get("file"))
        ls = _int_or_none(item_dict.get("line_start"))
        le = _int_or_none(item_dict.get("line_end")) or ls
        if not item_dict.get("verified_location") or rel is None or ls is None:
            raise FindingsError("invalid_request", "unverified_location: fix steer requires a verified file & line")
        payload: dict[str, Any] = {
            "finding_id": fid,
            "action": "fix",
            "reason": "address_finding",
            "safe_rel_path": rel,
            "line_start": ls,
            "line_end": le,
        }
        if note:
            payload["note"] = _clean_text(note, max_len=300)
        return payload

    return {
        "finding_id": fid,
        "action": action,
        "reason": _clean_text(note or action, max_len=200),
    }


def validate_typed_findings(
    raw: str | dict[str, Any] | list[Any],
    *,
    strict: bool = False,
    source_role: str = "reviewer",
) -> FindingsEnvelope:
    """Validate and parse findings against `FINDINGS_SCHEMA_V1` with string backward compatibility (`LATE-03`)."""
    if strict and isinstance(raw, str):
        try:
            decoded = json.loads(raw.strip())
        except ValueError as exc:
            raise FindingsError("invalid_findings_schema", f"expected JSON findings object: {exc}") from exc
        if not isinstance(decoded, dict) or "findings" not in decoded:
            raise FindingsError("invalid_findings_schema", "strict typed findings require object with 'findings' list")
        raw = decoded
    if strict and isinstance(raw, dict):
        if not isinstance(raw.get("findings"), list):
            raise FindingsError("invalid_findings_schema", "'findings' must be a list")
        for row in raw["findings"]:
            if not isinstance(row, dict) or not row.get("title") or str(row.get("severity", "")).lower() not in VALID_SEVERITIES:
                raise FindingsError("invalid_findings_schema", "each typed finding requires valid severity and title")
    return parse_findings_envelope(raw, source_role=source_role)
