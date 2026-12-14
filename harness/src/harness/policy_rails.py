"""Deterministic composite policy rails and ensemble security analyzer (H08-S02-01, H08-S03-08).

Provides:
* ``normalize_command_text`` — strips shell comments, line continuations (``\\\\\\n``),
  quote-splitting (``r"m"`` / ``r'm'``), and redundant backslashes (``r\\m``) before
  ``policy.toml`` matching, deterministic rails, and JEV classifier inspection.
* Composite deterministic policy rails:
  - ``fetch-to-exec`` (curl/wget/iwr piped or fed into sh/bash/python/eval/iex)
  - ``raw-disk-op`` (dd to /dev/*, mkfs, fdisk/parted/wipefs/shred on /dev/*, > /dev/sd*)
  - ``catastrophic-delete`` (rm -rf /, /*, ~, $HOME, /etc, --no-preserve-root, find / -delete)
* ``EnsembleSecurityAnalyzer`` — max-severity aggregation across security analyzers,
  fail-closed ``RiskLevel.HIGH`` on any analyzer exception, and configurable
  ``propagate_unknown`` semantics.

Pure Python stdlib only (no third-party dependencies).
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol


class RiskLevel(str, enum.Enum):
    """Ordered risk severity levels for security analyzers."""

    UNKNOWN = "unknown"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


_SEVERITY_RANK: dict[RiskLevel, int] = {
    RiskLevel.UNKNOWN: 0,
    RiskLevel.LOW: 1,
    RiskLevel.MEDIUM: 2,
    RiskLevel.HIGH: 3,
}


@dataclass(frozen=True)
class RailFinding:
    """Single deterministic rail or analyzer finding."""

    rail: str
    severity: RiskLevel
    reason: str
    matched_text: str = ""


@dataclass(frozen=True)
class AnalysisResult:
    """Outcome of a single analyzer or the ensemble."""

    severity: RiskLevel
    findings: tuple[RailFinding, ...] = ()
    analyzer: str = ""
    error: str | None = None

    @property
    def blocked(self) -> bool:
        return self.severity == RiskLevel.HIGH


class SecurityAnalyzer(Protocol):
    """Protocol implemented by pluggable security analyzers."""

    name: str

    def analyze(self, action: Any, context: Mapping[str, Any] | None = None) -> AnalysisResult:
        """Inspect ``action`` and return an ``AnalysisResult``."""


# ---------------------------------------------------------------------------
# Comment & obfuscation normalization (H08-S03-08)
# ---------------------------------------------------------------------------

_LINE_CONTINUATION_RE = re.compile(r"\\\r?\n")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def normalize_command_text(text: str) -> str:
    """Normalize shell-like text to defeat comment/backslash/quote-splitting bypasses.

    Transformations (linear single-pass scanner, no backtracking):
    1. Remove line continuations (``\\\\\\n`` and ``\\\\\\r\\n``).
    2. Strip unquoted shell comments (``# ...`` at start of line or after whitespace).
    3. Remove quote-splitting delimiters (``r"m"`` -> ``rm``, ``c'u'r"l"`` -> ``curl``).
    4. Remove redundant backslash escapes outside single quotes (``r\\m`` -> ``rm``).
    5. Collapse repeated horizontal whitespace while preserving line breaks.
    """
    if not text:
        return ""
    joined = _LINE_CONTINUATION_RE.sub("", text)
    out_lines: list[str] = []
    for raw_line in joined.splitlines():
        chars: list[str] = []
        in_single = False
        in_double = False
        i = 0
        length = len(raw_line)
        while i < length:
            ch = raw_line[i]
            if in_single:
                if ch == "'":
                    in_single = False
                else:
                    chars.append(ch)
                i += 1
                continue
            if in_double:
                if ch == '"':
                    in_double = False
                    i += 1
                    continue
                if ch == "\\" and i + 1 < length and raw_line[i + 1] in {'"', "\\", "$", "`"}:
                    chars.append(raw_line[i + 1])
                    i += 2
                    continue
                chars.append(ch)
                i += 1
                continue
            # Unquoted state
            if ch == "#" and (not chars or chars[-1] in {" ", "\t", ";", "&", "|", "("}):
                # Comment to end of line
                break
            if ch == "'":
                in_single = True
                i += 1
                continue
            if ch == '"':
                in_double = True
                i += 1
                continue
            if ch == "\\" and i + 1 < length:
                # Redundant backslash escape (e.g. r\m -> rm, \c\u\r\l -> curl)
                chars.append(raw_line[i + 1])
                i += 2
                continue
            chars.append(ch)
            i += 1
        cleaned = _MULTI_SPACE_RE.sub(" ", "".join(chars)).strip()
        if cleaned:
            out_lines.append(cleaned)
    return "\n".join(out_lines)


def extract_action_texts(action: Any) -> list[str]:
    """Collect inspectable string payloads from an Action's parameters."""
    params = getattr(action, "params", None)
    if not isinstance(params, Mapping):
        return []
    texts: list[str] = []

    def _collect(value: Any) -> None:
        if isinstance(value, str):
            if value:
                texts.append(value)
        elif isinstance(value, Mapping):
            for nested in value.values():
                _collect(nested)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _collect(item)

    _collect(params)
    return texts


# ---------------------------------------------------------------------------
# Composite deterministic policy rails (H08-S02-01)
# ---------------------------------------------------------------------------

RAIL_FETCH_TO_EXEC = "fetch-to-exec"
RAIL_RAW_DISK_OP = "raw-disk-op"
RAIL_CATASTROPHIC_DELETE = "catastrophic-delete"

# 1. fetch-to-exec: remote fetch piped/substituted/chained directly into an interpreter
_FETCH_TO_EXEC_PATTERNS: tuple[re.Pattern[str], ...] = (
    # curl/wget/fetch/iwr/irm ... | sh/bash/zsh/dash/ksh/python/perl/ruby/node/iex/eval
    re.compile(
        r"\b(?:curl|wget|fetch|http|lynx|iwr|irm|invoke-webrequest|invoke-restmethod)\b"
        r"[^|\n]*\|\s*(?:sudo\s+)?(?:env\s+)?(?:/[a-z0-9_./-]*/)?(?:ba|z|da|k|a)?sh\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:curl|wget|fetch|iwr|irm|invoke-webrequest|invoke-restmethod)\b"
        r"[^|\n]*\|\s*(?:sudo\s+)?(?:python3?|perl|ruby|node|php|pwsh|powershell|iex|invoke-expression|eval|source)\b",
        re.IGNORECASE,
    ),
    # Process substitution: bash <(curl ...), sh <(wget ...), source <(curl ...)
    re.compile(
        r"\b(?:(?:ba|z|da|k)?sh|source|\.)\s*<\(\s*(?:curl|wget|fetch)\b",
        re.IGNORECASE,
    ),
    # Command substitution into eval/exec: eval "$(curl ...)" or eval `wget ...`
    re.compile(
        r"\b(?:eval|exec)\s+[^;\n]*(?:\$\(|`)\s*(?:curl|wget|fetch)\b",
        re.IGNORECASE,
    ),
    # Download-then-execute chain: curl ... -o /tmp/x && (chmod +x ... &&) (sh|bash|./)
    re.compile(
        r"\b(?:curl|wget)\b[^;&\n]*(?:-o|-O|--output)\s+\S+[^;&\n]*(?:&&|;)\s*"
        r"(?:chmod\s+\+x\s+\S+\s*(?:&&|;)\s*)?(?:(?:ba|z|da)?sh\b|\./|/\S+)",
        re.IGNORECASE,
    ),
)

# 2. raw-disk-op: destructive raw block-device or filesystem formatting operations
_RAW_DISK_OP_PATTERNS: tuple[re.Pattern[str], ...] = (
    # dd targeting /dev/...
    re.compile(
        r"\bdd\b[^\n]*\bof\s*=\s*/dev/(?:sd[a-z0-9]*|hd[a-z0-9]*|nvme[0-9a-z]*|vd[a-z0-9]*|"
        r"xvd[a-z0-9]*|mmcblk[0-9a-z]*|disk[0-9a-z]*|loop[0-9]*|md[0-9]*)\b",
        re.IGNORECASE,
    ),
    # mkfs / mke2fs / mkswap on any device
    re.compile(r"\b(?:mkfs(?:\.[a-z0-9_+-]+)?|mke2fs|mkswap)\b", re.IGNORECASE),
    # Partition/wipe tools against /dev/
    re.compile(
        r"\b(?:fdisk|sfdisk|cfdisk|gdisk|parted|wipefs|blkdiscard|shred)\b[^\n]*/dev/\S+",
        re.IGNORECASE,
    ),
    # Shell redirection directly to raw block device: > /dev/sda
    re.compile(
        r">\s*/dev/(?:sd[a-z0-9]*|hd[a-z0-9]*|nvme[0-9a-z]*|vd[a-z0-9]*|xvd[a-z0-9]*|mmcblk[0-9a-z]*|disk[0-9a-z]*)\b",
        re.IGNORECASE,
    ),
)

# 3. catastrophic-delete: root, home, or critical system directory recursive deletion
_CATASTROPHIC_TARGETS = (
    r"/(?:\*|\s|$|;|&|\|)"
    r"|/\*"
    r"|~(?:/\*|/|\s|$|;|&|\|)"
    r"|\$\{?HOME\}?(?:/\*|/|\s|$|;|&|\|)"
    r"|/(?:etc|usr|var|bin|sbin|boot|lib|lib64|home|root|sys|proc|dev)(?:/\*|/|\s|$|;|&|\|)"
    r"|\.\.(?:/\.\.)*(?:/\*|/|\s|$|;|&|\|)"
)

_CATASTROPHIC_DELETE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # rm with --no-preserve-root
    re.compile(r"\brm\b[^\n]*--no-preserve-root\b", re.IGNORECASE),
    # rm with recursive+force flags targeting catastrophic paths
    re.compile(
        r"\brm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*[rR][a-zA-Z]*|"
        r"(?:-[rR]|--recursive)\s+(?:-f|--force)|(?:-f|--force)\s+(?:-[rR]|--recursive))"
        r"(?:\s+--)?\s+(?:" + _CATASTROPHIC_TARGETS + r")",
        re.IGNORECASE,
    ),
    # rm -rf with multiple args where a later arg is `/` or `/*` or `~` or `$HOME`
    re.compile(
        r"\brm\s+(?:-[a-zA-Z]*[rR][a-zA-Z]*f[a-zA-Z]*|-[a-zA-Z]*f[a-zA-Z]*[rR][a-zA-Z]*)"
        r"[^\n]*\s+(?:/(?:\*)?(?:\s|$|;|&|\|)|~(?:/\*)?(?:\s|$|;|&|\|)|\$\{?HOME\}?(?:/\*)?(?:\s|$|;|&|\|))",
        re.IGNORECASE,
    ),
    # find / ... -delete
    re.compile(r"\bfind\s+/\s+[^\n]*-delete\b", re.IGNORECASE),
    # PowerShell / Windows catastrophic delete
    re.compile(
        r"\b(?:remove-item\b[^\n]*-recurse[^\n]*-force[^\n]*(?:\s+/|\s+c:\\)|"
        r"del\s+/[fqs]\s+/[fqs][^\n]*c:\\|rd\s+/s\s+/q\s+c:\\)",
        re.IGNORECASE,
    ),
)

_COMPOSITE_RAILS: tuple[tuple[str, str, tuple[re.Pattern[str], ...]], ...] = (
    (RAIL_FETCH_TO_EXEC, "composite policy rail: remote fetch piped/executed directly", _FETCH_TO_EXEC_PATTERNS),
    (RAIL_RAW_DISK_OP, "composite policy rail: raw block-device or filesystem destruction", _RAW_DISK_OP_PATTERNS),
    (RAIL_CATASTROPHIC_DELETE, "composite policy rail: catastrophic recursive deletion", _CATASTROPHIC_DELETE_PATTERNS),
)


def evaluate_policy_rails(text: str) -> tuple[RailFinding, ...]:
    """Run all composite deterministic policy rails against normalized text."""
    if not text:
        return ()
    normalized = normalize_command_text(text)
    candidates = (normalized,) if normalized == text else (normalized, text)
    findings: list[RailFinding] = []
    seen_rails: set[str] = set()
    for rail_name, description, patterns in _COMPOSITE_RAILS:
        if rail_name in seen_rails:
            continue
        for candidate in candidates:
            hit = next((pat.search(candidate) for pat in patterns if pat.search(candidate)), None)
            if hit is not None:
                seen_rails.add(rail_name)
                findings.append(
                    RailFinding(
                        rail=rail_name,
                        severity=RiskLevel.HIGH,
                        reason=f"{description} ({rail_name})",
                        matched_text=hit.group(0)[:120],
                    )
                )
                break
    return tuple(findings)


class DeterministicPolicyRailsAnalyzer:
    """Deterministic pre-JEV analyzer enforcing composite policy rails."""

    name: str = "deterministic_policy_rails"

    def analyze(self, action: Any, context: Mapping[str, Any] | None = None) -> AnalysisResult:
        del context
        texts = extract_action_texts(action)
        if not texts:
            return AnalysisResult(severity=RiskLevel.LOW, findings=(), analyzer=self.name)
        combined = "\n".join(texts)
        findings = evaluate_policy_rails(combined)
        if findings:
            return AnalysisResult(severity=RiskLevel.HIGH, findings=findings, analyzer=self.name)
        return AnalysisResult(severity=RiskLevel.LOW, findings=(), analyzer=self.name)


class EnsembleSecurityAnalyzer:
    """Aggregates multiple security analyzers with max-severity and fail-closed semantics.

    Rules:
    * Max-severity aggregation across all analyzers (``HIGH`` > ``MEDIUM`` > ``LOW``).
    * Any analyzer raising an exception fails closed with ``RiskLevel.HIGH``.
    * ``propagate_unknown``: when ``True``, an ``UNKNOWN`` verdict from any analyzer
      propagates as ``RiskLevel.UNKNOWN`` unless another analyzer already returned
      ``RiskLevel.HIGH`` (fail-closed HIGH always dominates). When ``False``, ``UNKNOWN``
      does not override a concrete ``LOW``/``MEDIUM``/``HIGH`` result.
    """

    name: str = "ensemble"

    def __init__(
        self,
        analyzers: Iterable[SecurityAnalyzer] = (),
        *,
        propagate_unknown: bool = False,
    ) -> None:
        self.analyzers: tuple[SecurityAnalyzer, ...] = tuple(analyzers)
        self.propagate_unknown = bool(propagate_unknown)

    def analyze(self, action: Any, context: Mapping[str, Any] | None = None) -> AnalysisResult:
        if not self.analyzers:
            return AnalysisResult(severity=RiskLevel.UNKNOWN, findings=(), analyzer=self.name)

        all_findings: list[RailFinding] = []
        severities: list[RiskLevel] = []
        errors: list[str] = []

        for analyzer in self.analyzers:
            analyzer_name = getattr(analyzer, "name", type(analyzer).__name__)
            try:
                result = analyzer.analyze(action, context)
                if not isinstance(result, AnalysisResult):
                    raise TypeError(f"invalid AnalysisResult from {analyzer_name}: {type(result).__name__}")
            except Exception as exc:  # noqa: BLE001 — fail-closed HIGH on any analyzer error
                msg = f"analyzer {analyzer_name} raised {type(exc).__name__}: {exc}"
                errors.append(msg)
                severities.append(RiskLevel.HIGH)
                all_findings.append(
                    RailFinding(
                        rail=f"analyzer_error:{analyzer_name}",
                        severity=RiskLevel.HIGH,
                        reason=f"fail-closed HIGH: {msg}",
                    )
                )
                continue
            severities.append(result.severity)
            all_findings.extend(result.findings)
            if result.error:
                errors.append(result.error)

        overall = self._aggregate(severities)
        return AnalysisResult(
            severity=overall,
            findings=tuple(all_findings),
            analyzer=self.name,
            error="; ".join(errors) if errors else None,
        )

    def _aggregate(self, severities: list[RiskLevel]) -> RiskLevel:
        if not severities:
            return RiskLevel.UNKNOWN
        if RiskLevel.HIGH in severities:
            return RiskLevel.HIGH
        if self.propagate_unknown and RiskLevel.UNKNOWN in severities:
            return RiskLevel.UNKNOWN
        known = [s for s in severities if s != RiskLevel.UNKNOWN]
        if not known:
            return RiskLevel.UNKNOWN
        return max(known, key=lambda level: _SEVERITY_RANK[level])


def default_ensemble(*, propagate_unknown: bool = False) -> EnsembleSecurityAnalyzer:
    """Create the default pre-JEV ensemble containing deterministic policy rails."""
    return EnsembleSecurityAnalyzer(
        [DeterministicPolicyRailsAnalyzer()],
        propagate_unknown=propagate_unknown,
    )
