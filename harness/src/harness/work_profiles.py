"""Work profiles independent from model selection: Flash, Cardinal, Persistent, Crash Test.

Pure Python standard library only. Strictly A20 (no token limits).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class WorkProfile:
    id: str
    label_en: str
    label_ru: str
    description: str
    background_reviewer: bool = False
    adversarial_checks: bool = False
    skip_repo_wide_audit: bool = False
    require_root_cause: bool = False


WORK_PROFILES: dict[str, WorkProfile] = {
    "flash": WorkProfile(
        id="flash",
        label_en="Flash",
        label_ru="Flash",
        description="Minimal steps, focused edit, no unnecessary repo-wide audit.",
        skip_repo_wide_audit=True,
    ),
    "cardinal": WorkProfile(
        id="cardinal",
        label_en="Cardinal",
        label_ru="Cardinal",
        description="Deep root-cause investigation before modifying code.",
        require_root_cause=True,
    ),
    "persistent": WorkProfile(
        id="persistent",
        label_en="Persistent",
        label_ru="Persistent",
        description="Long-running execution with background read-only Reviewer before close.",
        background_reviewer=True,
    ),
    "crash_test": WorkProfile(
        id="crash_test",
        label_en="Crash Test",
        label_ru="Crash Test",
        description="Adversarial testing on local copies and edge-case inputs.",
        background_reviewer=True,
        adversarial_checks=True,
    ),
}


def resolve_work_profile(profile_id: str | None) -> WorkProfile:
    """Resolve a profile ID (case-insensitive) defaulting to `cardinal` if omitted."""
    if not profile_id:
        return WORK_PROFILES["cardinal"]
    norm = profile_id.strip().lower().replace("-", "_").replace(" ", "_")
    if norm not in WORK_PROFILES:
        valid = ", ".join(sorted(WORK_PROFILES))
        raise ValueError(f"unknown work profile {profile_id!r}; expected one of: {valid}")
    return WORK_PROFILES[norm]


__all__ = ["WORK_PROFILES", "WorkProfile", "resolve_work_profile"]
