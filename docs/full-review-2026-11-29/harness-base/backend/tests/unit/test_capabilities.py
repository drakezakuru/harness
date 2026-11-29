"""AGENT-02: матрица capabilities по ролям, подроли, пересечение с потолком родителя."""

import pytest

from swarmdeck.services import capabilities as caps
from swarmdeck.wire.errors import ErrorCode, SwarmError


def test_roles_get_only_their_capabilities_and_free_llm_by_default():
    coder = caps.grant_for("coder")
    assert "sandbox.exec" in coder and "patch.propose" in coder and "tools.fetch" not in coder
    researcher = caps.grant_for("researcher")
    assert "sandbox.exec" not in researcher and "llm.free" in researcher and "llm.paid" not in researcher
    assert caps.grant_for("auto") == researcher


def test_important_only_adds_the_paid_hint_and_nothing_else():
    assert set(caps.grant_for("finder", important=True)) - set(caps.grant_for("finder")) == {"llm.paid"}


def test_claim_verify_and_unknown_roles_get_nothing():
    for role in ("claim", "verify", "root", ""):
        with pytest.raises(SwarmError) as caught:
            caps.grant_for(role)
        assert caught.value.code is ErrorCode.forbidden


def test_unknown_or_foreign_subrole_is_rejected_and_known_one_changes_nothing():
    with pytest.raises(SwarmError) as caught:
        caps.grant_for("coder", subrole="source-review")
    assert caught.value.code is ErrorCode.validation_error
    assert caps.grant_for("coder", subrole="patch-author") == caps.grant_for("coder")


def test_a_child_never_exceeds_the_parent_ceiling():
    parent = {"task.control", "llm.free", "artifact.read"}
    child = caps.grant_for("browser", parent_capabilities=parent)
    assert set(child) <= parent and "browser.act" not in child


def test_the_browser_is_a_leaf_role_it_cannot_spawn_but_researchers_and_finders_can():
    from swarmdeck.services import capabilities

    assert "children.spawn" not in capabilities.grant_for("browser")
    assert "children.spawn" in capabilities.grant_for("researcher") and "children.spawn" in capabilities.grant_for("finder")


def test_the_designer_is_a_leaf_role_with_artifacts_and_without_network_or_sandbox():
    from swarmdeck.services import capabilities

    granted = set(capabilities.grant_for("designer"))
    assert {"task.control", "artifact.read", "artifact.write", "journal.read", "llm.free"} <= granted
    assert "children.spawn" not in granted
    assert not {cap for cap in granted if cap.startswith(("tools.", "browser.", "feeds.", "sandbox."))}
    assert "patch.propose" not in granted and "llm.paid" not in granted
    assert capabilities.grant_for("designer", subrole="mockup") == capabilities.grant_for("designer")
    with pytest.raises(SwarmError) as caught:
        capabilities.grant_for("designer", subrole="page-reader")
    assert caught.value.code is ErrorCode.validation_error
