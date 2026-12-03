from __future__ import annotations

import json

import pytest

from harness.findings import (
    FINDINGS_SCHEMA_V1,
    FindingsError,
    parse_findings_envelope,
    validate_typed_findings,
)


def test_typed_findings_schema_and_backward_compatibility() -> None:
    assert "SqwidixFindingsEnvelopeV1" == FINDINGS_SCHEMA_V1["title"]

    # Strict typed validation succeeds on schema-compliant JSON
    typed = validate_typed_findings(
        json.dumps(
            {
                "verdict": "fail",
                "summary": "1 typed issue",
                "findings": [
                    {
                        "finding_id": "f-sec-1",
                        "severity": "critical",
                        "category": "security",
                        "title": "Secret leak in log",
                        "reason": "Raw token printed on error",
                        "file": "src/logger.py",
                        "line_start": 42,
                        "evidence": "logger.error(token)",
                        "suggested_fix": "Use redact()",
                    }
                ],
            }
        ),
        strict=True,
    )
    assert typed.findings[0].category == "security"
    assert typed.findings[0].evidence == "logger.error(token)"
    assert typed.findings[0].suggested_fix == "Use redact()"
    assert typed.findings[0].verified_location is True

    # Strict rejects malformed legacy string, while non-strict remains backward-compatible
    with pytest.raises(FindingsError):
        validate_typed_findings("Plain string finding without JSON envelope", strict=True)

    legacy = validate_typed_findings({"summary": "legacy list", "findings": ["Old string finding"]}, strict=False)
    assert len(legacy.findings) == 1
    assert legacy.findings[0].title == "Old string finding"

    plain = parse_findings_envelope("Plain freeform reviewer summary")
    assert plain.summary == "Plain freeform reviewer summary" and plain.findings == []
