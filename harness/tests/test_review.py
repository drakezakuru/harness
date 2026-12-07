"""Тесты review-потока (§6): 1 разработчик + 2 независимых клиента, интеграция отзывов, идемпотентность."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from sqwidix.review import (
    CLIENT_IDS,
    DEVELOPER,
    FeedbackItem,
    ReviewError,
    ReviewFlow,
    ReviewStatus,
    digest,
    integrate_feedback,
    load_review,
    normalize_client,
)

CODE = 'def fmt(name):\n    return "Hello, " + name  # old-style\n'


def item(target: str, verdict: str = "dislike", replacement: str = "") -> FeedbackItem:
    return FeedbackItem(target, verdict, replacement)


def standard_feedbacks() -> dict[str, tuple[FeedbackItem, ...]]:
    return {
        "client-1": (item("old-style", "dislike", "f-string"), item("def fmt", "like")),
        "client-2": (item("old-style", "dislike", "f-string"), item("return", "like")),
    }


def prepared(flow: ReviewFlow, review_id: str = "r-1") -> ReviewFlow:
    flow.start(review_id, CODE)
    for client in CLIENT_IDS:
        flow.feedback(review_id, client, standard_feedbacks()[client])
    return flow


def test_start_is_developer_authored_and_idempotent():
    flow = ReviewFlow()
    first = flow.start("r-1", CODE)
    assert first.developer == DEVELOPER
    assert first.code_digest == digest(CODE)
    assert first.status is ReviewStatus.awaiting_feedback
    assert first.revision == 0
    assert flow.start("r-1", CODE, key="retry-after-unknown-outcome").to_dict() == first.to_dict()
    assert len(flow.history()) == 1


@pytest.mark.parametrize("review_id", ["", "   ", "a|b"])
def test_start_rejects_bad_id(review_id):
    with pytest.raises(ReviewError):
        ReviewFlow().start(review_id, CODE)


def test_start_with_different_code_is_conflict_not_overwrite():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    with pytest.raises(ReviewError, match="другим кодом"):
        flow.start("r-1", CODE + "\n# позже")
    assert flow.final_code("r-1") == CODE


def test_exactly_two_client_slots_and_aliases():
    assert normalize_client("a") == "client-1"
    assert normalize_client("client-2") == "client-2"
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    with pytest.raises(ReviewError, match="неизвестный клиент"):
        flow.feedback("r-1", "client-3", [item("old-style", "dislike", "x")])
    flow.feedback("r-1", "a", [item("old-style", "dislike", "f-string")])
    assert "client-1" in flow.state("r-1").feedbacks
    assert len(flow.state("r-1").feedbacks) == 1


def test_integration_requires_both_independent_clients():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    flow.feedback("r-1", "client-1", standard_feedbacks()["client-1"])
    assert not flow.can_integrate("r-1")
    with pytest.raises(ReviewError, match="client-2"):
        flow.integrate("r-1")
    assert flow.result("r-1") is None


def test_other_client_feedback_is_invisible_until_integrated():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    flow.feedback("r-1", "client-1", standard_feedbacks()["client-1"])
    assert flow.feedback_for("r-1", "client-2") is None
    assert "client-1" not in flow.client_view("r-1", "client-2")["feedbacks"]
    assert "client-1" in flow.client_view("r-1", "client-1")["feedbacks"]
    with pytest.raises(ReviewError, match="независимы"):
        flow.aggregated_feedback("r-1")

    prepared(flow, "r-1")
    flow.integrate("r-1")
    assert len(flow.aggregated_feedback("r-1")) == 2
    assert "client-1" in flow.client_view("r-1", "client-2")["feedbacks"]


def test_agreed_dislike_improves_code_and_keeps_likes():
    flow = prepared(ReviewFlow())
    state = flow.integrate("r-1")
    assert state.status is ReviewStatus.integrated
    assert state.revision == 1
    result = state.integration
    assert result is not None and result.improved
    assert "f-string" in result.code and "old-style" not in result.code
    assert "def fmt" in result.code and "return" in result.code
    assert len(result.applied) == 1
    assert result.applied[0].agreed is True
    assert result.applied[0].clients == CLIENT_IDS
    assert set(result.likes_kept) == {"def fmt", "return"}
    assert result.digest == digest(result.code)


def test_single_client_dislike_is_applied_but_marked_not_agreed():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    flow.feedback("r-1", "client-1", [item("old-style", "dislike", "f-string")])
    flow.feedback("r-1", "client-2", [item("def fmt", "like")])
    result = flow.integrate("r-1").integration
    assert result is not None
    assert len(result.applied) == 1 and not result.applied[0].agreed
    assert result.applied[0].clients == ("client-1",)
    assert result.likes_kept == ("def fmt",)


def test_like_vs_dislike_is_conflict_and_code_is_untouched():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    flow.feedback("r-1", "client-1", [item("def fmt", "dislike", "")])
    flow.feedback("r-1", "client-2", [item("def fmt", "like")])
    result = flow.integrate("r-1").integration
    assert result is not None and not result.improved
    assert result.code == CODE and not result.applied
    assert len(result.conflicts) == 1 and "лайком" in result.conflicts[0].reason


def test_different_replacements_are_conflict():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    flow.feedback("r-1", "client-1", [item("old-style", "dislike", "f-string")])
    flow.feedback("r-1", "client-2", [item("old-style", "dislike", "pep8")])
    result = flow.integrate("r-1").integration
    assert result is not None
    assert result.code == CODE and not result.applied
    assert "разные замены" in result.conflicts[0].reason


def test_replacement_that_keeps_target_is_not_counted_as_improvement():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    flow.feedback("r-1", "client-1", [item("old-style", "dislike", "old-style v2")])
    flow.feedback("r-1", "client-2", [item("old-style", "dislike", "old-style v2")])
    result = flow.integrate("r-1").integration
    assert result is not None and not result.improved
    assert "сохраняет" in result.conflicts[0].reason


def test_unknown_target_and_empty_item_fail_closed():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    with pytest.raises(ReviewError, match="отсутствует"):
        flow.feedback("r-1", "client-1", [item("missing", "dislike", "x")])
    with pytest.raises(ReviewError, match="пустая цель"):
        flow.feedback("r-1", "client-1", [item("  ", "dislike", "x")])
    with pytest.raises(ReviewError, match="неизвестный вердикт"):
        flow.feedback("r-1", "client-1", [item("old-style", "maybe", "x")])
    with pytest.raises(ReviewError, match="не может содержать замену"):
        flow.feedback("r-1", "client-1", [item("return", "like", "x")])
    assert len(flow.history()) == 1


def test_overlapping_targets_apply_longest_first_deterministically():
    code = "alpha beta gamma\n"
    def build() -> ReviewFlow:
        flow = ReviewFlow()
        flow.start("r-1", code)
        flow.feedback("r-1", "client-1", [item("alpha beta", "dislike", "AB")])
        flow.feedback("r-1", "client-2", [item("alpha", "dislike", "A")])
        return flow
    first = build().integrate("r-1").integration
    second = build().integrate("r-1").integration
    assert first == second
    assert first is not None and first.code == "AB gamma\n"
    assert [a.target for a in first.applied] == ["alpha beta"]
    assert [s.target for s in first.skipped] == ["alpha"]


def test_target_reintroduced_by_later_replacement_is_not_a_false_conflict():
    flow = ReviewFlow()
    flow.start("r-1", "foo x")
    flow.feedback("r-1", "client-1", [item("foo", "dislike", "bar")])
    flow.feedback("r-1", "client-2", [item("x", "dislike", "foo")])
    result = flow.integrate("r-1").integration
    assert result is not None and result.improved
    assert result.code == "bar foo"
    assert len(result.applied) == 2 and not result.conflicts
    assert flow.integrate("r-1").integration == result


def test_integration_and_feedback_are_idempotent():
    flow = prepared(ReviewFlow())
    first = flow.integrate("r-1")
    assert flow.integrate("r-1").to_dict() == first.to_dict()
    assert len(flow.history()) == 4
    flow.feedback("r-1", "client-1", standard_feedbacks()["client-1"])
    flow.feedback("r-1", "client-1", standard_feedbacks()["client-1"])
    assert len(flow.history()) == 4
    assert flow.state("r-1").integration == first.integration
    assert flow.state("r-1").revision == 1

    other = ReviewFlow()
    other.start("r-2", CODE)
    other.feedback("r-2", "client-1", [item("old-style", "dislike", "f-string")], key="k")
    other.feedback("r-2", "client-1", [item("old-style", "dislike", "f-string")], key="k")
    assert len(other.history()) == 2


def test_same_client_cannot_replace_already_submitted_feedback():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    flow.feedback("r-1", "client-1", [item("old-style", "dislike", "f-string")], key="v1")
    with pytest.raises(ReviewError, match="другим содержимым"):
        flow.feedback("r-1", "client-1", [item("old-style", "dislike", "other")], key="v2")
    assert flow.state("r-1").feedbacks["client-1"].key == "v1"
    assert len(flow.history()) == 2


def test_two_clients_can_submit_concurrently_without_losing_feedback():
    flow = ReviewFlow()
    flow.start("r-1", CODE)
    errors: list[ReviewError] = []

    def submit(client: str) -> None:
        try:
            flow.feedback("r-1", client, standard_feedbacks()[client])
        except ReviewError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=submit, args=(client,)) for client in CLIENT_IDS]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert flow.can_integrate("r-1")
    assert len(flow.history()) == 3
    assert len(flow.state("r-1").feedbacks) == 2
    result = flow.integrate("r-1").integration
    assert result is not None and result.improved


def test_pure_integrate_feedback_is_deterministic():
    from sqwidix.review import ClientFeedback

    feedbacks = {c: ClientFeedback(c, standard_feedbacks()[c]) for c in CLIENT_IDS}
    assert integrate_feedback(CODE, feedbacks) == integrate_feedback(CODE, feedbacks)
    with pytest.raises(ReviewError, match="два независимых"):
        integrate_feedback(CODE, {"client-1": feedbacks["client-1"]})


def test_persistent_state_replay_and_repeat_are_noops(tmp_path: Path):
    state_dir = tmp_path / "review"
    first = prepared(ReviewFlow(state_dir))
    expected = first.integrate("r-1")
    second = ReviewFlow(state_dir)
    assert second.state("r-1").to_dict() == expected.to_dict()
    assert len(second.history()) == 4
    assert second.start("r-1", CODE).to_dict() == expected.to_dict()
    assert second.integrate("r-1").to_dict() == expected.to_dict()
    assert load_review(state_dir, "r-1").to_dict() == expected.to_dict()
    assert load_review(state_dir, "missing") is None
    assert (state_dir / "review.jsonl").read_text(encoding="utf-8").count("\n") == 4


def test_state_is_replayed_from_journal_if_snapshot_is_missing(tmp_path: Path):
    state_dir = tmp_path / "review"
    prepared(ReviewFlow(state_dir)).integrate("r-1")
    (state_dir / "review.json").unlink()
    restored = ReviewFlow(state_dir).state("r-1")
    assert restored.status is ReviewStatus.integrated
    assert restored.integration is not None and "f-string" in restored.integration.code


def test_distinct_flows_do_not_overwrite_feedback_from_a_stale_snapshot(tmp_path: Path):
    first, second = ReviewFlow(tmp_path), ReviewFlow(tmp_path)
    first.start("r-1", CODE)
    assert first.history() == second.history()
    assert first.state("r-1") == second.state("r-1")

    first.feedback("r-1", "client-1", standard_feedbacks()["client-1"])
    second.feedback("r-1", "client-2", standard_feedbacks()["client-2"])

    assert first.can_integrate("r-1")
    result = second.integrate("r-1")
    assert first.integrate("r-1") == result
    assert result.integration is not None and result.integration.improved
    assert [event["kind"] for event in first.history()] == ["start", "feedback", "feedback", "integrate"]


def test_retry_recovers_feedback_committed_to_journal_before_snapshot(tmp_path: Path):
    flow = ReviewFlow(tmp_path)
    flow.start("r-1", CODE)
    snapshot = tmp_path / "review.json"
    stale = snapshot.read_bytes()
    feedback = standard_feedbacks()["client-1"]
    accepted = flow.feedback("r-1", "client-1", feedback)
    snapshot.write_bytes(stale)  # состояние диска при сбое после fsync журнала, до replace

    restarted = ReviewFlow(tmp_path)
    assert restarted.feedback("r-1", "client-1", feedback) == accepted
    assert len(restarted.history()) == 2
    restarted.feedback("r-1", "client-2", standard_feedbacks()["client-2"])
    assert restarted.integrate("r-1").revision == 1


@pytest.mark.parametrize("fname,content", [
    ("review.json", "{не json"),
    ("review.json", json.dumps({"schema_version": 999, "reviews": {}})),
    ("review.jsonl", "мусор\n"),
])
def test_corrupt_storage_fails_closed(tmp_path: Path, fname: str, content: str):
    state_dir = tmp_path / "review"
    prepared(ReviewFlow(state_dir)).integrate("r-1")
    (state_dir / fname).write_text(content, encoding="utf-8")
    if fname == "review.jsonl":
        (state_dir / "review.json").unlink()
    with pytest.raises(ReviewError):
        ReviewFlow(state_dir).state("r-1")
