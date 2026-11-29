import pytest

from dontdo.guards.approvals import ActionRequest, ApprovalFacts, require_consumable, rule_for
from dontdo.guards.base import GuardViolation

HASH = "sha256:" + "a" * 64


def pair(kind="patch_accept", **override):
    facts = {"status": "approved", "action_kind": kind, "target_type": "offer_revision",
             "target_id": "t", "target_revision": 3, "payload_hash": HASH, **override}
    request = {k: v for k, v in facts.items() if k != "status"}
    return ApprovalFacts(**facts), ActionRequest(**request)


def test_exact_match_of_an_approved_approval_passes():
    require_consumable(*pair())


@pytest.mark.parametrize("status", ["pending", "rejected", "expired", "revoked", "consumed"])
def test_only_approved_status_counts(status):
    facts, request = pair(status=status)
    with pytest.raises(GuardViolation) as caught:
        require_consumable(facts, request)
    assert caught.value.rule == "B41" and caught.value.code == "approval_required"


@pytest.mark.parametrize(
    "field, value",
    [("action_kind", "deploy"), ("target_type", "release"), ("target_id", "other"),
     ("target_revision", 4), ("payload_hash", "sha256:" + "b" * 64)],
)
def test_any_difference_between_approval_and_action_denies(field, value):
    facts, request = pair()
    request = ActionRequest(**{**request.__dict__, field: value})
    with pytest.raises(GuardViolation) as caught:
        require_consumable(facts, request)
    assert caught.value.code == "approval_required" and "нов" in caught.value.message


def test_rule_numbers_follow_the_kind_of_action():
    # claim с 2026-10-15 автоматический: своего правила нет, общий B31
    assert rule_for("claim") == "B31"
    assert rule_for("patch_accept") == rule_for("deploy") == "B41"
    for kind in ("verify_run", "revert", "journal_export", "secret_export", "restore_resume"):
        assert rule_for(kind) == "B31"


def test_patch_acceptance_does_not_authorize_deploy():
    facts, request = pair("patch_accept", target_type="patch")
    deploy = ActionRequest("deploy", "patch", "t", 3, HASH)
    require_consumable(facts, request)
    with pytest.raises(GuardViolation) as caught:
        require_consumable(facts, deploy)
    assert caught.value.rule == "B41"
