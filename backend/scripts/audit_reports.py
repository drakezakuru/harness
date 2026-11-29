#!/usr/bin/env python3
"""Read-only audit of frozen harness-autopilot reports (P0-2).

Parses COMPLETION markers without modifying state.json or report files,
and verifies SHA-256 hashes before and after the audit.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

_FENCED_BLOCK_RE = re.compile(r"```.*?```", re.S)
_COMPLETION_RE = re.compile(
    r"(?:^|(?<=[\s.(]))COMPLETION\s*:\s*([^\n]+)",
    re.M,
)
_CLAUSE_RE = re.compile(r"\b(DONE|PARTIAL|BLOCKED)\s+(\d+)/(\d+)\b", re.I)


@dataclass(frozen=True)
class CompletionResult:
    raw: str
    done: int
    total: int
    partial: int
    blocked: int
    pass_by_volume: bool
    pass_strict: bool
    extra_clauses: list[str]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_completion(text: str) -> CompletionResult | None:
    """Extract the first standalone COMPLETION marker from a report."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _FENCED_BLOCK_RE.sub("", cleaned)
    cleaned = cleaned.replace("**", "").replace("`", "")
    # Join multiline `COMPLETION:\nPARTIAL 9/10`
    cleaned = re.sub(r"COMPLETION\s*:\s*\n\s*", "COMPLETION: ", cleaned)

    for match in _COMPLETION_RE.finditer(cleaned):
        payload = match.group(1).strip()
        clauses = _CLAUSE_RE.findall(payload)
        if not clauses:
            continue

        primary_kind, primary_a_s, primary_n_s = clauses[0]
        primary_kind = primary_kind.upper()
        primary_a, primary_n = int(primary_a_s), int(primary_n_s)

        if primary_kind == "DONE":
            done = primary_a
            partial = 0
            blocked = 0
            for kind, a_s, _ in clauses[1:]:
                k = kind.upper()
                val = int(a_s)
                if k == "PARTIAL":
                    partial += val
                elif k == "BLOCKED":
                    blocked += val
        elif primary_kind == "PARTIAL":
            done = primary_a
            partial = max(0, primary_n - primary_a)
            blocked = 0
            for kind, a_s, _ in clauses[1:]:
                if kind.upper() == "BLOCKED":
                    blocked += int(a_s)
                    partial = max(0, primary_n - done - blocked)
        else:  # BLOCKED
            done = 0
            partial = 0
            blocked = primary_a

        extra = [
            f"{k.upper()} {a}/{n}"
            for k, a, n in clauses[1:]
            if k.upper() in ("PARTIAL", "BLOCKED") and int(n) != primary_n
        ]
        # Volume PASS: primary clause is DONE n/n with no PARTIAL/BLOCKED in the primary n
        pass_by_volume = (
            primary_kind == "DONE"
            and primary_a == primary_n
            and not any(
                k.upper() in ("PARTIAL", "BLOCKED") and int(n) == primary_n
                for k, _, n in clauses[1:]
            )
        )
        # Strict PASS: primary is DONE n/n AND no PARTIAL/BLOCKED anywhere in the marker
        pass_strict = (
            primary_kind == "DONE"
            and primary_a == primary_n
            and not any(k.upper() in ("PARTIAL", "BLOCKED") for k, _, _ in clauses[1:])
        )
        return CompletionResult(
            raw=payload,
            done=done,
            total=primary_n,
            partial=partial,
            blocked=blocked,
            pass_by_volume=pass_by_volume,
            pass_strict=pass_strict,
            extra_clauses=extra,
        )
    return None


def audit_directory(reports_dir: Path, state_path: Path | None = None) -> dict:
    report_files = sorted(reports_dir.glob("*.md"))
    before_hashes = {p.name: sha256_file(p) for p in report_files}
    state_hash_before = sha256_file(state_path) if state_path and state_path.is_file() else None
    state_packages = {}
    if state_path and state_path.is_file():
        state_data = json.loads(state_path.read_text(encoding="utf-8"))
        state_packages = state_data.get("packages", {})

    items = []
    for p in report_files:
        pkg_id = p.stem
        txt = p.read_text(encoding="utf-8", errors="replace")
        comp = parse_completion(txt)
        st = state_packages.get(pkg_id, {}).get("status", "unknown")
        items.append(
            {
                "package": pkg_id,
                "state_status": st,
                "completion": asdict(comp) if comp else None,
                "honest_volume": "PASS" if (comp and comp.pass_by_volume) else "NOT_PASS",
                "honest_strict": "PASS" if (comp and comp.pass_strict) else "NOT_PASS",
            }
        )

    after_hashes = {p.name: sha256_file(p) for p in report_files}
    state_hash_after = sha256_file(state_path) if state_path and state_path.is_file() else None
    if before_hashes != after_hashes or state_hash_before != state_hash_after:
        raise RuntimeError("Hash mismatch detected during read-only audit!")

    not_pass_volume = [i["package"] for i in items if i["honest_volume"] != "PASS"]
    not_pass_strict = [i["package"] for i in items if i["honest_strict"] != "PASS"]
    return {
        "total_reports": len(items),
        "pass_volume_count": len(items) - len(not_pass_volume),
        "not_pass_volume_count": len(not_pass_volume),
        "not_pass_volume": not_pass_volume,
        "pass_strict_count": len(items) - len(not_pass_strict),
        "not_pass_strict_count": len(not_pass_strict),
        "not_pass_strict": not_pass_strict,
        "hashes_unchanged": True,
        "state_sha256": state_hash_after,
        "items": items,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only audit of frozen harness reports")
    parser.add_argument("--reports", type=Path, default=Path("/srv/harness-autopilot/reports"))
    parser.add_argument("--state", type=Path, default=Path("/srv/harness-autopilot/state.json"))
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args(argv)

    result = audit_directory(args.reports, args.state)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"Total: {result['total_reports']} | "
            f"Volume PASS: {result['pass_volume_count']}, NOT_PASS: {result['not_pass_volume_count']} | "
            f"Strict PASS: {result['pass_strict_count']}, NOT_PASS: {result['not_pass_strict_count']} | "
            f"Hashes unchanged: {result['hashes_unchanged']}"
        )
        print("NOT_PASS (volume):", ", ".join(result["not_pass_volume"]))
        extra_strict = set(result["not_pass_strict"]) - set(result["not_pass_volume"])
        if extra_strict:
            print("Extra NOT_PASS (strict):", ", ".join(sorted(extra_strict)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
