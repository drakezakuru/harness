from __future__ import annotations

from pathlib import Path

import pytest

from sqwidix.zone_worktree import ZoneWorktreeError, plan_variant_tournament

_BASE_SHA = "0123456789abcdef0123456789abcdef01234567"


def test_plan_variant_tournament_builds_isolated_non_merge_worktrees(tmp_path: Path) -> None:
    plan = plan_variant_tournament(_BASE_SHA, "car-physics", ("arcade", "sim", "drift"), tmp_path)

    assert plan.run_id == "car-physics"
    assert plan.base_sha == _BASE_SHA
    assert plan.merge_allowed is False
    assert len(plan.variants) == 3

    branches = [v.branch for v in plan.variants]
    assert branches == [
        "variants/car-physics/arcade",
        "variants/car-physics/sim",
        "variants/car-physics/drift",
    ]
    for vid, v in zip(("arcade", "sim", "drift"), plan.variants):
        assert v.directory == vid
        assert v.commands == (("git", "worktree", "add", "-b", f"variants/car-physics/{vid}", str(tmp_path / vid), _BASE_SHA),)

    payload = plan.as_dict()
    assert payload["merge_allowed"] is False
    assert len(payload["variants"]) == 3


@pytest.mark.parametrize(
    ("base_sha", "run_id", "variant_ids", "expected_code"),
    [
        ("not-a-sha", "run1", ("a", "b"), "base_sha"),
        (_BASE_SHA, "bad/run", ("a", "b"), "run_id"),
        (_BASE_SHA, "run1", ("only-one",), "variant_ids_min_2"),
        (_BASE_SHA, "run1", (), "variant_ids_min_2"),
        (_BASE_SHA, "run1", ("dup", "dup"), "duplicate_variant_id:dup"),
        (_BASE_SHA, "run1", ("ok", "../escape"), "variant_id"),
    ],
)
def test_plan_variant_tournament_rejects_invalid_inputs(
    tmp_path: Path,
    base_sha: str,
    run_id: str,
    variant_ids: tuple[str, ...],
    expected_code: str,
) -> None:
    with pytest.raises(ZoneWorktreeError) as exc_info:
        plan_variant_tournament(base_sha, run_id, variant_ids, tmp_path)
    assert str(exc_info.value) == expected_code
