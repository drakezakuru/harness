"""Clean-context isolated reviewer session wired with `VerificationRunner` (`REV-01`, `REV-04`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from harness.findings import FindingsEnvelope, parse_findings_envelope, VALID_VERDICTS
from harness.safety import READ_ONLY_TOOLS
from harness.secret_paths import is_secret_path, is_vcs_or_config_path
from harness.verification import VerificationOutcome, VerificationRunner


class ReviewerModel(Protocol):
    def __call__(self, *, messages: list[dict[str, str]], allowed_tools: frozenset[str], read_only: bool) -> str | dict[str, Any]:
        ...


@dataclass(frozen=True)
class ReviewResult:
    verdict: str  # "pass" | "fail" | "needs-info"
    envelope: FindingsEnvelope
    verifications: list[VerificationOutcome]
    read_only: bool
    allowed_tools: frozenset[str]
    isolated_messages_count: int


def _filter_changed_files(files: list[str]) -> list[str]:
    clean: list[str] = []
    for f in files:
        s = str(f).strip().replace("\\", "/")
        if not s or s.startswith("/") or ".." in s.split("/") or is_secret_path(s) or is_vcs_or_config_path(s):
            continue
        clean.append(s)
    return clean


class ReviewerSession:
    """
    Runs code review in an isolated subsession with:
    - clean fresh `messages` list (NEVER receives implementer's chain of thought);
    - forced `read_only=True` & `allowed_tools = READ_ONLY_TOOLS` (cannot write/edit/spawn);
    - explicit `verdict` (`pass | fail | needs-info`) + structured `findings`;
    - automatic downgrade from `pass` -> `fail` if required verification commands fail.
    """

    def __init__(
        self,
        *,
        workspace: Path,
        model: ReviewerModel,
        verification_runner: VerificationRunner | None = None,
        verification_check_ids: list[str] | None = None,
    ) -> None:
        self.workspace = workspace
        self.model = model
        self.verification_runner = verification_runner
        self.verification_check_ids = verification_check_ids or []

    def run(
        self,
        *,
        goal: str,
        changed_files: list[str],
        diff_summary: str = "",
    ) -> ReviewResult:
        safe_files = _filter_changed_files(changed_files)
        # Fresh clean context: strictly goal, safe changed file paths, and compact diff summary.
        messages: list[dict[str, str]] = [
            {
                "role": "system",
                "content": (
                    "ROLE (reviewer): Clean-context read-only code reviewer. "
                    "Inspect files safely, never write, and return JSON {verdict: pass|fail|needs-info, summary, findings[]}."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Goal: {goal[:1000]}\n"
                    f"Changed files: {', '.join(safe_files) if safe_files else '(none)'}\n"
                    f"Diff summary: {diff_summary[:2000]}"
                ),
            },
        ]

        raw_reply = self.model(
            messages=messages,
            allowed_tools=READ_ONLY_TOOLS,
            read_only=True,
        )
        envelope = parse_findings_envelope(raw_reply, source_role="reviewer")
        verdict = envelope.verdict if envelope.verdict in VALID_VERDICTS else "needs-info"

        verifications: list[VerificationOutcome] = []
        if self.verification_runner is not None and self.verification_check_ids:
            for check_id in self.verification_check_ids:
                outcome = self.verification_runner.run(check_id)
                verifications.append(outcome)
            if verdict == "pass" and any(v.status != "pass" for v in verifications):
                verdict = "fail"
                envelope = FindingsEnvelope(
                    verdict="fail",
                    summary=f"{envelope.summary} (downgraded: verification failed)".strip(),
                    findings=envelope.findings,
                    recommendations=envelope.recommendations,
                )
        elif envelope.verdict != verdict:
            envelope = FindingsEnvelope(
                verdict=verdict,
                summary=envelope.summary,
                findings=envelope.findings,
                recommendations=envelope.recommendations,
            )

        return ReviewResult(
            verdict=verdict,
            envelope=envelope,
            verifications=verifications,
            read_only=True,
            allowed_tools=READ_ONLY_TOOLS,
            isolated_messages_count=len(messages),
        )
