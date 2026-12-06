from __future__ import annotations

from harness.limits import Budget, Limits
from harness.server_children import ChildOutcome, ServerChildren, SpawnReceipt, WaitResult


class _Transport:
    def __init__(self) -> None:
        self.cancelled: list[str] = []
        self._outcomes: tuple[ChildOutcome, ...] = ()

    def spawn(self, key: str, role: str, goal: str) -> SpawnReceipt:
        return SpawnReceipt(child_id=f"c-{key}", key=key, role=role, goal=goal, existing=False)

    def wait(self, child_ids, *, handles=None) -> WaitResult:
        return WaitResult(suspended=False, outcomes=self._outcomes)

    def collect(self, child_ids, *, handles=None):
        return self._outcomes

    def cancel(self, child_id: str) -> None:
        self.cancelled.append(child_id)


def test_server_children_rolls_up_tokens_usd_unknown_and_profile() -> None:
    t = _Transport()
    budget = Budget()
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"read"}), budget=budget)
    sc.spawn("researcher", "read files")
    sc.spawn("coder", "edit files")
    t._outcomes = (
        ChildOutcome(
            child_id="c-root.1", key="root.1", role="researcher", terminal=True, outcome="completed",
            summary="read done", tokens_in=100, tokens_out=50, usd=0.01, model_profile="mini",
        ),
        ChildOutcome(
            child_id="c-root.2", key="root.2", role="coder", terminal=True, outcome="completed",
            summary="edit done", unknown_usage=True,
        ),
    )
    res = sc.wait_children()
    assert "[mini]" in res
    assert "(150 tok)" in res
    assert "(расход неизвестен)" in res
    assert budget.tokens_in == 100
    assert budget.tokens_out == 50
    assert budget.usd == 0.01
    assert budget.unknown_calls == 1


def test_server_children_cancel_propagates_to_transport() -> None:
    t = _Transport()
    sc = ServerChildren(t, Limits(), depth=0, parent_rights=frozenset({"read"}))
    sc.spawn("researcher", "read files")
    cancelled = sc.cancel_children()
    assert cancelled == ["c-root.1"]
    assert t.cancelled == ["c-root.1"]
