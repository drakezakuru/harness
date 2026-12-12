"""F-01: разбор WORK-плана, владение, зоны, волны и брифы без модели/git/сети."""

from __future__ import annotations

from pathlib import Path

import pytest

from sqwidix import zone_plan as zp

FIXTURES = Path(__file__).with_name("fixtures")
PLAN_TEXT = (FIXTURES / "zone-plan-worklike.md").read_text(encoding="utf-8")
ZONE_MAP = zp.load_zone_map(FIXTURES / "zone-map.toml")
CHECK_IDS = (
    "pytest_planner",
    "pytest_merge",
    "pytest_acceptance",
    "check_docs",
    "pytest_cli",
    "pytest_store",
    "pytest_wire",
)
CHECK_COMMANDS = {check_id: ("python", "-m", "pytest", check_id, "-q") for check_id in CHECK_IDS}

CONFLICT_PLAN = """
## Пункты

- [ ] **S141-01** · core · risk low · MIT · `internal: shared`
      Общий файл состояния.
      files: harness/src/harness/shared_state.py
- [ ] **S141-02** · core · risk low · MIT · `internal: shared`
      Второй пункт на тот же файл.
      files: harness/src/harness/shared_state.py
"""

UNASSIGNED_PLAN = """
## Пункты

- [ ] **S142-01** · core · risk low · MIT · `internal: lonely`
      Пункт без владения.
"""

CYCLE_PLAN = """
## Пункты

- [ ] **S143-01** · core · risk low · MIT · `internal: cycle a`
      files: harness/src/harness/cycle_a.py
      depends: S143-02
- [ ] **S143-02** · core · risk low · MIT · `internal: cycle b`
      files: harness/src/harness/cycle_b.py
      depends: S143-01
"""

UNKNOWN_FIELD_PLAN = """
## Пункты

- [ ] **S144-01** · core · risk low · MIT · `internal: unknown`
      files: harness/src/harness/x.py
      tokens: 12000
"""

SHARED_AREA_PLAN = """
## Пункты

- [ ] **S145-01** · shared · risk low · MIT · `internal: area`
      Первый пункт общей области.
- [ ] **S145-02** · shared · risk low · MIT · `internal: area`
      Второй пункт общей области.
"""


def _items() -> tuple[zp.PlanItem, ...]:
    return zp.parse_plan_items(PLAN_TEXT)


def _plan() -> zp.ZonePlan:
    return zp.build_zone_plan(_items(), ZONE_MAP)


def _brief_context(base_sha: str = "a" * 40) -> zp.BriefContext:
    return zp.BriefContext(
        base_sha=base_sha,
        branch="zones/zr-demo/z-s140-01",
        worktree="/tmp/zr-demo/z-s140-01",
        run_id="zr-demo",
        checks=CHECK_COMMANDS,
        integration_branch="zones/zr-demo/integration",
    )


def test_parse_seven_items_and_fields() -> None:
    items = _items()
    assert len(items) == 7
    assert [item.id for item in items] == [f"S140-0{index}" for index in range(1, 8)]
    first = items[0]
    assert first.area == "planner"
    assert first.risk == "low"
    assert first.license == "MIT"
    assert first.section == "Пункты"
    assert first.files == (
        "harness/src/harness/planner_route.py",
        "harness/tests/test_planner_route.py",
    )
    assert first.checks == ("pytest_planner",)
    assert first.acceptance == ("pytest_planner", "contains:zone-plan")
    last = items[-1]
    assert last.depends == ("S140-01",)
    assert last.files == (
        "harness/src/harness/planner_wire.py",
        "harness/tests/test_planner_wire.py",
    )
    mentioned = items[4]
    assert mentioned.path_mentions == ("harness/tests/test_planner_cli.py",)
    assert mentioned.files == ()


def test_unknown_item_field_is_error() -> None:
    with pytest.raises(zp.ZonePlanError) as error:
        zp.parse_plan_items(UNKNOWN_FIELD_PLAN)
    assert error.value.code == "unknown_item_field"
    assert error.value.details["field"] == "tokens"


def test_seven_zones_with_manifest_and_roles() -> None:
    plan = _plan()
    assert len(plan.zones) == 7
    assert [zone.id for zone in plan.zones] == [f"z-s140-0{index}" for index in range(1, 8)]
    assert all(zone.role == "implementer" for zone in plan.zones)
    assert all(zone.items for zone in plan.zones)
    assert set(plan.ownership) == {zone.id for zone in plan.zones}
    for zone in plan.zones:
        assert zone.files == plan.ownership[zone.id]
        assert zone.files == tuple(sorted(zone.files))
    # Упоминание пути в тексте и area из zone-map тоже дают владение.
    assert "harness/tests/test_planner_cli.py" in plan.zone("z-s140-05").files
    assert "docs/harness/PLAN-SPLIT.md" in plan.zone("z-s140-04").files
    # Ни один путь не принадлежит двум зонам.
    owned: list[str] = []
    for zone in plan.zones:
        for path in zone.files:
            assert path not in owned
            owned.append(path)


def test_unassigned_item_is_error_before_spawn() -> None:
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(zp.parse_plan_items(UNASSIGNED_PLAN))
    assert error.value.code == "unassigned_item"
    assert error.value.details["item"] == "S142-01"


def test_file_overlap_is_error_before_spawn() -> None:
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(zp.parse_plan_items(CONFLICT_PLAN))
    assert error.value.code == "file_overlap"
    assert set(error.value.details["items"]) == {"S141-01", "S141-02"}
    assert error.value.details["paths"] == (
        "harness/src/harness/shared_state.py",
        "harness/src/harness/shared_state.py",
    )


def test_inferred_overlap_merges_items_into_one_zone() -> None:
    map_text = """
[areas]
shared = ["harness/src/harness/shared_area.py"]
"""
    plan = zp.build_zone_plan(
        zp.parse_plan_items(SHARED_AREA_PLAN), zp.parse_zone_map(map_text)
    )
    assert len(plan.zones) == 1
    zone = plan.zones[0]
    assert zone.id == "z-s145-01"
    assert zone.items == ("S145-01", "S145-02")
    assert zone.files == ("harness/src/harness/shared_area.py",)


def test_dependency_cycle_is_error() -> None:
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(zp.parse_plan_items(CYCLE_PLAN))
    assert error.value.code == "dependency_cycle"
    assert set(error.value.details["zones"]) == {"z-s143-01", "z-s143-02"}


def test_plan_is_deterministic_for_different_item_order() -> None:
    items = _items()
    first = zp.build_zone_plan(items, ZONE_MAP)
    second = zp.build_zone_plan(tuple(reversed(items)), ZONE_MAP)
    assert first.to_dict() == second.to_dict()
    assert first.plan_sha256 == second.plan_sha256
    assert [zone.id for zone in first.zones] == sorted(zone.id for zone in first.zones)
    assert [batch for wave in first.waves for batch in wave.batches] == sorted(
        [batch for wave in first.waves for batch in wave.batches]
    )
    for wave in first.waves:
        assert all(len(batch) <= first.parallel for batch in wave.batches)


def test_two_waves_and_batches_use_explicit_dependency() -> None:
    plan = _plan()
    assert len(plan.waves) == 2
    assert plan.waves[0].batches == (
        ("z-s140-01", "z-s140-02", "z-s140-03"),
        ("z-s140-04", "z-s140-05", "z-s140-06"),
    )
    assert plan.waves[1].batches == (("z-s140-07",),)
    dependent = plan.zone("z-s140-07")
    assert dependent.wave == 1
    assert dependent.depends == ("z-s140-01",)


def test_parallel_two_changes_batch_shape() -> None:
    plan = zp.build_zone_plan(_items(), ZONE_MAP, parallel=2)
    assert plan.parallel == 2
    assert plan.waves[0].batches == (
        ("z-s140-01", "z-s140-02"),
        ("z-s140-03", "z-s140-04"),
        ("z-s140-05", "z-s140-06"),
    )


def test_brief_contains_all_required_sections_and_is_stable() -> None:
    plan = _plan()
    zone = plan.zone("z-s140-05")
    context = _brief_context()
    brief = zp.render_brief(zone, plan, context)
    for section in zp.REQUIRED_BRIEF_SECTIONS:
        assert section in brief
    assert brief.startswith("# Бриф зоны z-s140-05")
    assert "не пушить" in brief
    assert "A20" in brief
    assert "полный сьют" in brief
    assert "pytest_cli" in brief
    assert "python -m pytest pytest_cli -q" in brief
    assert "S140-05/1" in brief
    assert "harness/tests/test_planner_cli.py" in brief
    digest = zp.brief_sha256(brief)
    assert len(digest) == 64
    assert digest == zp.brief_sha256(zp.render_brief(zone, plan, _brief_context()))
    other = zp.render_brief(zone, plan, _brief_context(base_sha="b" * 40))
    assert other != brief
    assert zp.brief_sha256(other) != digest


def test_every_zone_has_self_contained_brief() -> None:
    plan = _plan()
    for zone in plan.zones:
        brief = zp.render_brief(zone, plan, _brief_context())
        for item_id in zone.items:
            assert item_id in brief
        for path in zone.files:
            assert path in brief
        for check in zone.checks:
            assert check in brief
        for spec in zone.acceptance:
            assert spec.id in brief


def test_check_unavailable_is_rejected() -> None:
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(_items(), ZONE_MAP, allowlist=("pytest_planner",))
    assert error.value.code == "check_unavailable"
    assert "pytest_merge" in error.value.details["checks"]


def test_invalid_parallel_and_max_zones() -> None:
    for parallel in (1, 4, 0, "3"):
        with pytest.raises(zp.ZonePlanError) as error:
            zp.build_zone_plan(_items(), ZONE_MAP, parallel=parallel)  # type: ignore[arg-type]
        assert error.value.code == "invalid_parallel"
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(_items(), ZONE_MAP, max_zones=3)
    assert error.value.code == "max_zones"
    assert error.value.details == {"zones": 7, "max_zones": 3}


def test_secret_and_escaping_paths_are_rejected() -> None:
    secret_plan = """
- [ ] **S146-01** · core · risk low · MIT · `internal: secret`
      files: .env
"""
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(zp.parse_plan_items(secret_plan))
    assert error.value.code == "secret_path"
    escape_plan = """
- [ ] **S146-02** · core · risk low · MIT · `internal: escape`
      files: ../outside.py
"""
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(zp.parse_plan_items(escape_plan))
    assert error.value.code == "invalid_path"


def test_paths_overlap_conservative_glob_rules() -> None:
    assert zp.paths_overlap("harness/src/a.py", "harness/src/a.py")
    assert zp.paths_overlap("harness/src", "harness/src/a/b.py")
    assert zp.paths_overlap("harness/src/*.py", "harness/src/a.py")
    assert zp.paths_overlap("harness/**", "harness/src/a.py")
    assert not zp.paths_overlap("harness/src/*.py", "harness/src/a.md")
    assert not zp.paths_overlap("harness/src/a.py", "docs/a.py")


def test_unknown_dependency_is_error() -> None:
    plan_text = """
- [ ] **S147-01** · core · risk low · MIT · `internal: dep`
      files: harness/src/harness/dep.py
      depends: S199-99
"""
    with pytest.raises(zp.ZonePlanError) as error:
        zp.build_zone_plan(zp.parse_plan_items(plan_text))
    assert error.value.code == "unknown_dependency"
    assert error.value.details["dependency"] == "S199-99"
