import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.stop import (
    DEGRADED,
    IN_PROGRESS,
    REQUESTED,
    STOPPED,
    barrier_state,
    pending_participants,
    require_resumable,
)

REQ = ["gateway", "sandbox_actuator", "agent_runtime"]


def test_stopped_only_when_every_required_participant_confirmed_stopped():
    acks = {p: "stopped" for p in REQ}
    assert barrier_state(REQ, acks, past_deadline=False) == STOPPED
    assert barrier_state(REQ, {**acks, "extra": "degraded"}, past_deadline=False) == STOPPED


def test_one_degraded_ack_makes_the_result_degraded_even_before_the_deadline():
    acks = {"gateway": "stopped", "sandbox_actuator": "degraded", "agent_runtime": "stopped"}
    assert barrier_state(REQ, acks, past_deadline=False) == DEGRADED


def test_missing_acks_keep_the_barrier_open_until_the_deadline_then_degrade():
    assert barrier_state(REQ, {}, past_deadline=False) == REQUESTED
    assert barrier_state(REQ, {"gateway": "stopped"}, past_deadline=False) == IN_PROGRESS
    assert barrier_state(REQ, {"gateway": "stopped"}, past_deadline=True) == DEGRADED
    assert barrier_state(REQ, {}, past_deadline=True) == DEGRADED


def test_empty_registry_is_never_a_green_status():
    assert barrier_state([], {}, past_deadline=False) == DEGRADED
    assert barrier_state([], {"gateway": "stopped"}, past_deadline=True) == DEGRADED


def test_acks_from_non_required_participants_do_not_count():
    assert barrier_state(REQ, {"browser_broker": "stopped"}, past_deadline=False) == REQUESTED


def test_pending_list_is_sorted_and_exact():
    assert pending_participants(REQ, {"gateway": "stopped"}) == ["agent_runtime", "sandbox_actuator"]
    assert pending_participants(REQ, {p: "stopped" for p in REQ}) == []


@pytest.mark.parametrize("state", [REQUESTED, IN_PROGRESS, DEGRADED])
def test_only_a_confirmed_stop_can_be_resumed(state):
    with pytest.raises(GuardViolation) as caught:
        require_resumable(state)
    assert caught.value.rule == "B16" and caught.value.code == "state_conflict"
    require_resumable(STOPPED)
