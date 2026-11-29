"""Тесты Hermes-наборов скиллов: формат, скоупы, конфликты, review и откат."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from swarmdeck.skills import (
    ChangeKind,
    ProposalAlreadyReviewed,
    ReviewRequired,
    SkillChange,
    SkillConflictError,
    SkillContext,
    SkillLoadError,
    SkillScope,
    SkillSet,
    SkillStore,
    SlugExists,
    SlugMissing,
    VersionConflict,
    conflicting_slugs,
    detect_conflicts,
    dump_skill_set,
    load_skill_set,
    load_skill_sets,
    resolve_conflicts,
)

CLOCK = "2026-01-01T00:00:00+00:00"


def make_skill(
    slug: str = "roy-lessons",
    version: str = "1.0.0",
    *,
    swarms: tuple[str, ...] = (),
    models: tuple[str, ...] = (),
    tools: tuple[str, ...] = (),
    disabled: bool = False,
    conflicts_with: tuple[str, ...] = (),
    instructions: str = "Do the careful thing.",
    origin: str | None = "test",
) -> SkillSet:
    return SkillSet(
        slug=slug,
        version=version,
        applies=SkillScope(swarms=swarms, models=models, tools=tools),
        disabled=disabled,
        conflicts_with=conflicts_with,
        instructions=instructions,
        origin=origin,
    )


def store_at(tmp_path: Path) -> SkillStore:
    return SkillStore(tmp_path / "store", clock=lambda: CLOCK)


def publish(store: SkillStore, change: SkillChange, author: str = "agent") -> None:
    proposal = store.propose(change, author)
    store.review(proposal.id, "approve", "reviewer")
    store.apply(proposal.id)


class TestSkillSetFormat:
    def test_slug_version_text_and_conditions(self) -> None:
        skill = make_skill(swarms=("roy",), models=("deepseek-v4",), tools=("browser",))
        assert skill.slug == "roy-lessons"
        assert skill.version_key == (1, 0, 0)
        assert skill.applies.swarms == ("roy",)
        assert skill.applies.models == ("deepseek-v4",)
        assert skill.applies.tools == ("browser",)
        assert skill.instructions == "Do the careful thing."

    @pytest.mark.parametrize("bad", ["Bad Slug", "-lead", "trail-", "a..b", ""])
    def test_bad_slug_rejected(self, bad: str) -> None:
        with pytest.raises(ValueError, match="slug"):
            make_skill(slug=bad)

    @pytest.mark.parametrize("bad", ["1", "v1.0", "1.0", "1.0.0.1", "beta"])
    def test_bad_version_rejected(self, bad: str) -> None:
        with pytest.raises(ValueError, match="version"):
            make_skill(version=bad)

    def test_empty_instructions_rejected(self) -> None:
        with pytest.raises(ValueError, match="instructions"):
            make_skill(instructions="   \n")

    def test_secret_like_instructions_rejected(self) -> None:
        with pytest.raises(ValueError, match="secret-like"):
            make_skill(instructions="Use api_key: abcdefghijklmnopqrstuvwxyz when calling.")

    def test_self_conflict_rejected(self) -> None:
        with pytest.raises(ValueError, match="itself"):
            make_skill(conflicts_with=("roy-lessons",))

    def test_scope_names_canonicalised(self) -> None:
        scope = SkillScope(swarms=["zeta", "alpha", "alpha"])
        assert scope.swarms == ("alpha", "zeta")

    def test_fingerprint_stable_and_sensitive(self) -> None:
        first = make_skill()
        assert first.fingerprint() == make_skill().fingerprint()
        assert first.fingerprint() != make_skill(instructions="Other text.").fingerprint()


class TestYamlLoader:
    YAML = """\
---
slug: roy-lessons
version: 2.3.1
applies:
  swarms:
    - roy
    - scout
  models: [deepseek-v4.1]
  tools: []
disabled: false
conflicts_with: [other-pack]
origin: roy-lessons
instructions: |
  Always verify key liveness.
  Never report a dead key as live.
...
"""

    def test_parse_block_sequence_and_scalar(self) -> None:
        skill = load_skill_set(self.YAML)
        assert skill.slug == "roy-lessons"
        assert skill.version == "2.3.1"
        assert skill.applies.swarms == ("roy", "scout")
        assert skill.applies.models == ("deepseek-v4.1",)
        assert skill.applies.tools == ()
        assert skill.conflicts_with == ("other-pack",)
        assert skill.instructions == "Always verify key liveness.\nNever report a dead key as live."

    def test_dump_roundtrip_is_exact(self) -> None:
        skill = load_skill_set(self.YAML)
        again = load_skill_set(dump_skill_set(skill))
        assert again.fingerprint() == skill.fingerprint()
        assert again.instructions == skill.instructions

    def test_multiple_documents(self) -> None:
        text = dump_skill_set(make_skill("first")) + "---\n" + dump_skill_set(make_skill("second"))
        loaded = load_skill_sets(text)
        assert [item.slug for item in loaded] == ["first", "second"]

    def test_disabled_and_inline_instructions(self) -> None:
        text = (
            'slug: quiet\nversion: 0.0.1\ndisabled: true\napplies:\n  swarms: [roy]\n'
            'instructions: "Stay quiet."\n'
        )
        skill = load_skill_set(text)
        assert skill.disabled is True
        assert skill.instructions == "Stay quiet."
        assert skill.is_visible(SkillContext(swarm="roy")) is False

    def test_unknown_key_rejected(self) -> None:
        with pytest.raises(SkillLoadError, match="unknown key"):
            load_skill_set("slug: a\nversion: 1.0.0\ninstructions: hi\nmagic: yes\n")

    def test_malformed_line_rejected(self) -> None:
        with pytest.raises(SkillLoadError, match="expected key"):
            load_skill_set("slug: a\nversion: 1.0.0\ninstructions: hi\n- orphan\n")


class TestConflicts:
    def test_overlapping_scope_with_different_text_is_conflict(self) -> None:
        left = make_skill("alpha", swarms=("roy",), instructions="One way.")
        right = make_skill("beta", swarms=("roy",), instructions="Another way.")
        conflicts = detect_conflicts([left, right])
        assert len(conflicts) == 1
        assert conflicts[0].pair == ("alpha", "beta")
        assert conflicts[0].reason == "scope_overlap"

    def test_deterministic_under_input_permutation(self) -> None:
        skills = [
            make_skill("alpha", swarms=("roy",), instructions="One way."),
            make_skill("beta", swarms=("roy",), instructions="Another way."),
            make_skill("gamma", swarms=("scout",), instructions="Scout way."),
        ]
        expected = detect_conflicts(skills)
        for order in itertools.permutations(skills):
            assert detect_conflicts(order) == expected

    def test_disjoint_scope_no_conflict(self) -> None:
        left = make_skill("alpha", swarms=("roy",), instructions="One way.")
        right = make_skill("beta", swarms=("scout",), instructions="Another way.")
        assert detect_conflicts([left, right]) == []

    def test_identical_instructions_no_conflict(self) -> None:
        left = make_skill("alpha", swarms=("roy",), instructions="Same way.")
        right = make_skill("beta", swarms=("roy",), instructions="Same way.")
        assert detect_conflicts([left, right]) == []

    def test_explicit_conflict_disjoint_scope(self) -> None:
        left = make_skill("alpha", swarms=("roy",), conflicts_with=("beta",))
        right = make_skill("beta", swarms=("scout",), instructions="Different text.")
        conflicts = detect_conflicts([left, right])
        assert len(conflicts) == 1
        assert conflicts[0].reason == "declared_conflict"

    def test_conflicting_slugs_and_resolution(self) -> None:
        left = make_skill("alpha", "1.0.0", swarms=("roy",), instructions="One way.")
        right = make_skill("beta", "2.0.0", swarms=("roy",), instructions="Another way.")
        assert conflicting_slugs([left, right]) == frozenset({"alpha", "beta"})
        assert [item.slug for item in resolve_conflicts([left, right])] == ["beta"]
        neutral = make_skill("safe", swarms=("scout",))
        assert [item.slug for item in resolve_conflicts([left, right, neutral])] == ["beta", "safe"]


class TestScopeMatching:
    def test_swarm_model_tool_axes(self) -> None:
        by_swarm = make_skill("by-swarm", swarms=("roy",), instructions="Swarm rule.")
        by_model = make_skill("by-model", models=("deepseek-v4.1",), instructions="Model rule.")
        by_tool = make_skill("by-tool", tools=("browser",), instructions="Tool rule.")
        context = SkillContext(swarm="roy", model="deepseek-v4.1", tool="browser")
        flags = [skill.is_visible(context) for skill in (by_swarm, by_model, by_tool)]
        assert all(flags)
        assert by_swarm.is_visible(SkillContext(swarm="scout", model="deepseek-v4.1")) is False
        assert by_model.is_visible(SkillContext(swarm="roy", model="gpt-5")) is False
        assert by_tool.is_visible(SkillContext(swarm="roy", tool="shell")) is False

    def test_foreign_swarm_not_mixed_in(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="mine", skill=make_skill("mine", swarms=("roy",), instructions="MINE RULE")))
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="theirs", skill=make_skill("theirs", swarms=("scout",), instructions="THEIR RULE")))
        rendered = store.render_instructions(SkillContext(swarm="roy"))
        assert "MINE RULE" in rendered
        assert "theirs" not in rendered
        assert "THEIR RULE" not in rendered

    def test_foreign_model_and_tool_not_mixed_in(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="model-only", skill=make_skill("model-only", models=("deepseek-v4.1",), instructions="MODEL RULE")))
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="tool-only", skill=make_skill("tool-only", tools=("browser",), instructions="TOOL RULE")))
        assert "MODEL RULE" in store.render_instructions(SkillContext(model="deepseek-v4.1"))
        assert "TOOL RULE" not in store.render_instructions(SkillContext(model="deepseek-v4.1"))
        assert "TOOL RULE" in store.render_instructions(SkillContext(tool="browser"))
        assert "MODEL RULE" not in store.render_instructions(SkillContext(tool="browser"))

    def test_missing_axis_excludes_scoped_skill(self) -> None:
        skill = make_skill("needs-swarm", swarms=("roy",))
        assert skill.is_visible(SkillContext()) is False

    def test_global_skill_applies_everywhere(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="global", skill=make_skill("global", instructions="GLOBAL RULE")))
        for context in (SkillContext(), SkillContext(swarm="roy"), SkillContext(tool="browser")):
            assert "GLOBAL RULE" in store.render_instructions(context)

    def test_render_order_is_deterministic(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        for slug in ("zeta", "alpha", "middle"):
            publish(
                store,
                SkillChange(
                    kind=ChangeKind.ADD,
                    slug=slug,
                    skill=make_skill(slug, instructions="Shared rule."),
                ),
            )
        rendered = store.render_instructions(SkillContext())
        assert rendered.index("alpha") < rendered.index("middle") < rendered.index("zeta")

    def test_conflicting_instructions_fail_closed(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="one", skill=make_skill("one", swarms=("roy",), instructions="FIRST")))
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="two", skill=make_skill("two", swarms=("roy",), instructions="SECOND")))
        with pytest.raises(SkillConflictError, match="scope_overlap"):
            store.render_instructions(SkillContext(swarm="roy"))
        skipped = store.render_instructions(SkillContext(swarm="roy"), on_conflict="skip")
        assert "FIRST" in skipped
        assert "SECOND" not in skipped
        assert skipped == store.render_instructions(SkillContext(swarm="roy"), on_conflict="skip")


class TestReviewAndRollback:
    def test_pending_change_is_not_active(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        store.propose(SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x")), "agent")
        assert store.snapshot().catalog == {}

    def test_apply_requires_approval(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        proposal = store.propose(SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x")), "agent")
        with pytest.raises(ReviewRequired):
            store.apply(proposal.id)
        store.review(proposal.id, "reject", "reviewer")
        with pytest.raises(ReviewRequired):
            store.apply(proposal.id)
        assert store.snapshot().catalog == {}

    def test_approved_change_becomes_active(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        proposal = store.propose(SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x")), "agent")
        store.review(proposal.id, "approve", "reviewer")
        revision = store.apply(proposal.id)
        assert revision.id == "r0001"
        assert store.snapshot().catalog["x"].slug == "x"

    def test_propose_review_apply_idempotent(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        change = SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x"))
        first = store.propose(change, "agent")
        again = store.propose(change, "agent")
        assert first.id == again.id
        reviewed = store.review(first.id, "approve", "reviewer")
        assert store.review(first.id, "approve", "reviewer").id == reviewed.id
        with pytest.raises(ProposalAlreadyReviewed):
            store.review(first.id, "reject", "other")
        applied = store.apply(first.id)
        assert store.apply(first.id).id == applied.id
        assert len(store.snapshot().catalog) == 1

    def test_duplicate_slug_and_missing_slug(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x")))
        duplicate = store.propose(SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x")), "other-agent")
        store.review(duplicate.id, "approve", "reviewer")
        with pytest.raises(SlugExists):
            store.apply(duplicate.id)
        missing = store.propose(
            SkillChange(kind=ChangeKind.REMOVE, slug="absent", expected_version="1.0.0"), "agent"
        )
        store.review(missing.id, "approve", "reviewer")
        with pytest.raises(SlugMissing):
            store.apply(missing.id)

    def test_expected_version_guard(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x", "1.0.0")))
        stale = store.propose(
            SkillChange(
                kind=ChangeKind.UPDATE,
                slug="x",
                skill=make_skill("x", "2.0.0", instructions="New rule."),
                expected_version="0.9.0",
            ),
            "agent",
        )
        store.review(stale.id, "approve", "reviewer")
        with pytest.raises(VersionConflict):
            store.apply(stale.id)
        assert store.snapshot().catalog["x"].version == "1.0.0"

    def test_rollback_returns_previous_version_and_is_reversible(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x", "1.0.0")))
        publish(store, SkillChange(kind=ChangeKind.UPDATE, slug="x", skill=make_skill("x", "2.0.0"), expected_version="1.0.0"))
        assert store.snapshot().catalog["x"].version == "2.0.0"
        rolled = store.rollback()
        assert rolled.kind == "rollback"
        assert store.snapshot().catalog["x"].version == "1.0.0"
        again = store.rollback()
        assert again.id != rolled.id
        assert store.snapshot().catalog["x"].version == "2.0.0"

    def test_rollback_to_named_revision(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x", "1.0.0")))
        publish(store, SkillChange(kind=ChangeKind.UPDATE, slug="x", skill=make_skill("x", "2.0.0"), expected_version="1.0.0"))
        store.rollback("r0001")
        assert store.snapshot().catalog["x"].version == "1.0.0"

    def test_disable_and_enable_are_reviewed_changes(self, tmp_path: Path) -> None:
        store = store_at(tmp_path)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x", "1.0.0")))
        proposal = store.propose(SkillChange(kind=ChangeKind.DISABLE, slug="x", expected_version="1.0.0"), "agent")
        with pytest.raises(ReviewRequired):
            store.apply(proposal.id)
        store.review(proposal.id, "approve", "reviewer")
        store.apply(proposal.id)
        assert store.snapshot().catalog["x"].disabled is True
        assert store.render_instructions(SkillContext()) == "# swarmdeck skills (revision r0002)\n"
        enable = store.propose(SkillChange(kind=ChangeKind.ENABLE, slug="x", expected_version="1.0.0"), "agent")
        store.review(enable.id, "approve", "reviewer")
        store.apply(enable.id)
        assert store.snapshot().catalog["x"].disabled is False

    def test_state_survives_reload_without_temp_files(self, tmp_path: Path) -> None:
        root = tmp_path / "store"
        store = SkillStore(root, clock=lambda: CLOCK)
        publish(store, SkillChange(kind=ChangeKind.ADD, slug="x", skill=make_skill("x")))
        reloaded = SkillStore(root, clock=lambda: CLOCK)
        assert reloaded.snapshot().revision == store.snapshot().revision
        assert reloaded.snapshot().catalog["x"].fingerprint() == make_skill("x").fingerprint()
        assert not list(root.glob(".skills-*.tmp"))

    def test_corrupt_store_fails_closed(self, tmp_path: Path) -> None:
        root = tmp_path / "store"
        root.mkdir()
        (root / "skills-store.json").write_text("{broken", encoding="utf-8")
        with pytest.raises(RuntimeError, match="corrupt"):
            SkillStore(root, clock=lambda: CLOCK)
