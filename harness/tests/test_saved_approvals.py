"""S133-03/A1-Z2: once/always/reject, project-store подтверждений и policy epoch."""

from __future__ import annotations

import json
import stat
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.actions import Action
from sqwidix.approvals import ConfirmationReason
from sqwidix.loop import run_task
from sqwidix.saved_approvals import (
    CHOICE_ALWAYS,
    CHOICE_ONCE,
    CHOICE_SESSION,
    EVENT_EPOCH_CHANGED,
    EVENT_REJECTED_ALL,
    EVENT_SAVE_REFUSED,
    EVENT_SAVED,
    STORE_RELATIVE_PATH,
    ApprovalStoreError,
    ProjectApprovalStore,
    SavedApprovals,
    approval_pattern,
    policy_epoch,
)


def write_action(path: str = "note.txt") -> Action:
    return Action("write", {"path": path, "content": "x"})


def mode_reason(text: str = "режим careful") -> ConfirmationReason:
    return ConfirmationReason(text, source="mode")


def make_book(cfg, **kw) -> SavedApprovals:
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    return SavedApprovals.for_config(cfg, **kw)


def store_file(cfg) -> Path:
    return Path(cfg.workspace.root) / STORE_RELATIVE_PATH


def event_names(book: SavedApprovals) -> list[str]:
    return [str(event.get("event")) for event in book.events]


def run_with(cfg, replies, answer, *, mode: str = "careful", session_id: str = "s1", **deps_kw):
    asked: list[str] = []

    def confirm(label: str, reason: str) -> bool | str:
        asked.append(label)
        return answer(label, reason) if callable(answer) else answer

    deps, lines = make_deps(FakeModel(replies), FakeBridge(), **deps_kw)
    deps = replace(deps, approval_mode=mode, confirm=confirm)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    report = run_task(cfg, deps, "t", session_id)
    return report, asked, lines


def session_records(cfg, session_id: str = "s1") -> list[dict]:
    path = Path(cfg.session.dir) / session_id / "session.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- store ---


def test_store_is_atomic_with_0600_and_project_schema(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    path = store_file(cfg)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert (payload["schema"], payload["scope"]) == (1, "project")
    assert payload["epoch"] == book.epoch and payload["updated_at"]
    assert len(payload["entries"]) == 1
    entry = payload["entries"][0]
    assert (entry["action"], entry["kind"], entry["pattern"], entry["epoch"]) == (
        "write", "path", "note.txt", book.epoch)
    assert [item.name for item in path.parent.iterdir()] == ["approvals.json"]
    # Повторная запись тоже атомарна и не оставляет temp/расширенных прав.
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [item.name for item in path.parent.iterdir()] == ["approvals.json"]


def test_store_must_stay_inside_the_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with pytest.raises(ApprovalStoreError):
        ProjectApprovalStore(workspace, tmp_path / "outside.json")
    with pytest.raises(ApprovalStoreError):
        ProjectApprovalStore(workspace, "../escape.json")


def test_once_is_not_written_to_disk(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    assert book.choose("once", write_action(), mode_reason()) == CHOICE_ONCE
    assert not store_file(cfg).exists()
    assert book.match(write_action()) is None


def test_always_lives_while_the_epoch_is_the_same(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    first = make_book(cfg)
    assert first.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    assert EVENT_SAVED in event_names(first)
    second = make_book(cfg)
    assert second.epoch == first.epoch
    assert second.match(write_action()) == CHOICE_ALWAYS
    assert second.match(write_action("other.txt")) is None


def test_epoch_change_invalidates_always_without_deleting_it(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    old = make_book(cfg)
    assert old.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    policy = Path(cfg.workspace.root) / ".harness" / "policy.toml"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text('[[rule]]\naction = "write"\nmatch = "prefix:docs/"\neffect = "ask"\n', encoding="utf-8")
    new = make_book(cfg)
    assert new.epoch != old.epoch
    assert new.match(write_action()) is None
    assert EVENT_EPOCH_CHANGED in event_names(new)
    payload = json.loads(store_file(cfg).read_text(encoding="utf-8"))
    assert len(payload["entries"]) == 1  # не удалены
    assert new.choose("always", write_action("other.txt"), mode_reason()) == CHOICE_ALWAYS
    payload = json.loads(store_file(cfg).read_text(encoding="utf-8"))
    assert {entry["pattern"] for entry in payload["entries"]} == {"note.txt", "other.txt"}
    old_entry = next(entry for entry in payload["entries"] if entry["pattern"] == "note.txt")
    assert old_entry["epoch"] == old.epoch != new.epoch


@pytest.mark.parametrize("reason", [
    ConfirmationReason("deny", effect="deny", source="host_permissions"),
    ConfirmationReason("human", source="human_only"),
    ConfirmationReason("floor", source="safety_floor"),
    ConfirmationReason("policy ask", source="workspace_policy"),
], ids=["deny", "human_only", "safety_floor", "policy_ask"])
def test_always_is_refused_for_stricter_sources(tmp_path: Path, reason: ConfirmationReason) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    assert book.choose("always", write_action(), reason) == CHOICE_ONCE
    assert not store_file(cfg).exists()
    assert EVENT_SAVE_REFUSED in event_names(book)


def test_always_needs_a_concrete_resource(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    finish = Action("finish", {"summary": "ok"})
    assert approval_pattern(finish) is None
    assert book.choose("always", finish, mode_reason()) == CHOICE_ONCE
    assert EVENT_SAVE_REFUSED in event_names(book)


def test_patterns_stay_specific_to_the_resource() -> None:
    assert approval_pattern(Action("skill_view", {"name": "review"})) == ("skill", "review")
    assert approval_pattern(Action("spawn", {"role": "researcher", "goal": "g"})) == ("role", "researcher")
    assert approval_pattern(Action("web_fetch", {"url": "https://e.invalid/a"})) == ("url", "https://e.invalid/a")
    assert approval_pattern(Action("browser_type", {"selector": "#p", "text": "secret"})) == ("selector", "#p")
    assert approval_pattern(Action("mcp_call", {"server": "srv", "tool": "tool"}))[0] == "mcp"
    assert approval_pattern(Action("browser_screenshot", {})) is None
    assert approval_pattern(Action("write", {"path": "../escape.txt", "content": "x"})) is None


def test_allow_session_lives_in_memory_only(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    assert book.choose("session", write_action(), mode_reason()) == CHOICE_SESSION
    assert book.match(write_action()) == CHOICE_SESSION
    assert not store_file(cfg).exists()
    assert make_book(cfg).match(write_action()) is None


def test_reject_rejects_everything_until_reset(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    assert book.reject() is True
    assert book.reject() is False  # повторный reject не дублирует событие
    assert book.rejected is True
    assert event_names(book).count(EVENT_REJECTED_ALL) == 1
    assert book.match(write_action()) is None
    book.clear_reject()
    assert book.rejected is False


def test_project_scope_does_not_see_a_neighbour_project(tmp_path: Path) -> None:
    one = make_config(tmp_path / "one")
    two = make_config(tmp_path / "two")
    first = make_book(one)
    assert first.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    second = make_book(two)
    assert second.match(write_action()) is None
    assert not store_file(two).exists()
    assert json.loads(store_file(one).read_text(encoding="utf-8"))["entries"][0]["pattern"] == "note.txt"


def test_epoch_is_stable_and_covers_policy_bytes(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={"human_only": ["write"]},
                      permissions={"rules": [{"action": "read", "resource": "path:docs/**",
                                              "effect": "allow"}]})
    Path(cfg.workspace.root).mkdir(parents=True)
    first = policy_epoch(cfg, cfg.workspace.root)
    assert first == policy_epoch(cfg, cfg.workspace.root)
    assert len(first) == 64


# --- цикл ---


def test_always_skips_the_mode_question_in_a_later_session(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    report, asked, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="first"), act("write", path="note.txt", content="second"),
         act("finish", summary="ok")],
        "always",
    )
    assert report.stop_reason == "finish"
    assert len(asked) == 1, "второй write должен снять сохранённый always"
    assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "second"
    asked_again: list[str] = []
    report2, _, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="third"), act("finish", summary="ok")],
        lambda label, reason: asked_again.append(label) or False,
        session_id="s2",
    )
    assert report2.stop_reason == "finish"
    assert asked_again == [], "always той же эпохи не спрашивает повторно"
    assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "third"


def test_once_in_the_loop_does_not_create_a_store(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    _, asked, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="a"), act("write", path="note.txt", content="b"),
         act("finish", summary="ok")],
        "once",
    )
    assert len(asked) == 2
    assert not store_file(cfg).exists()


def test_always_never_overrides_human_only(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, approvals={"human_only": ["write"]})
    report, asked, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="a"), act("write", path="note.txt", content="b"),
         act("finish", summary="ok")],
        "always",
        mode="ultra",
    )
    assert report.stop_reason == "finish"
    assert len(asked) == 2, "human_only спрашивает каждый раз"
    assert not store_file(cfg).exists()
    records = session_records(cfg)
    assert any(record.get("kind") == EVENT_SAVE_REFUSED for record in records)
    assert any(record.get("kind") == "permission_ask" for record in records)


def test_always_never_overrides_deny(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [{"action": "write",
                                                        "resource": "path:blocked.txt",
                                                        "effect": "deny"}]})
    calls: list[str] = []
    report, _, _ = run_with(
        cfg,
        [act("write", path="blocked.txt", content="x"), act("finish", summary="ok")],
        lambda label, reason: calls.append(label) or "always",
        mode="ultra",
    )
    assert report.stop_reason == "finish"
    assert calls == [], "deny отклоняется до вопроса владельцу"
    assert not (Path(cfg.workspace.root) / "blocked.txt").exists()


def test_reject_blocks_all_following_confirmations_in_the_session(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    report, asked, _ = run_with(
        cfg,
        [act("write", path="a.txt", content="a"), act("write", path="b.txt", content="b"),
         act("finish", summary="ok")],
        "reject",
    )
    assert report.stop_reason == "finish"
    assert len(asked) == 1, "после reject новые подтверждения не задаются"
    assert not (Path(cfg.workspace.root) / "a.txt").exists()
    assert not (Path(cfg.workspace.root) / "b.txt").exists()
    assert any(record.get("kind") == EVENT_REJECTED_ALL for record in session_records(cfg))
    # Новая сессия сбрасывает reject.
    assert make_book(cfg).rejected is False


def test_reject_survives_a_checkpoint_and_resets_in_a_new_session(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    book.reject()
    state = book.state()
    restored = make_book(cfg)
    restored.restore(state)
    assert restored.rejected is True
    fresh = make_book(cfg)
    assert fresh.rejected is False


def test_approvals_saved_and_store_config_keys(tmp_path: Path) -> None:
    """PHASES 3.3.6: [approvals].saved/store объявлены и строго разбираются."""
    from sqwidix.config import ConfigError, parse

    base = {"workspace": {"root": str(tmp_path)}}
    cfg = parse({**base, "approvals": {"saved": False, "store": ".harness/custom.json"}})
    assert cfg.approvals.saved is False
    assert cfg.approvals.store == ".harness/custom.json"
    defaults = parse(base)
    assert defaults.approvals.saved is True
    assert defaults.approvals.store == str(STORE_RELATIVE_PATH)
    with pytest.raises(ConfigError):
        parse({**base, "approvals": {"saved": "yes"}})
    with pytest.raises(ConfigError):
        parse({**base, "approvals": {"store": "/etc/approvals.json"}})
    with pytest.raises(ConfigError):
        parse({**base, "approvals": {"store": "../approvals.json"}})
