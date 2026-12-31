"""S133-03/A1-Z2: once/always/reject, project-store подтверждений и policy epoch."""

from __future__ import annotations

import json
import multiprocessing
import os
import stat
import threading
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
    EVENT_DURABILITY_UNKNOWN,
    EVENT_EPOCH_CHANGED,
    EVENT_REJECTED_ALL,
    EVENT_SAVE_REFUSED,
    EVENT_SAVED,
    EVENT_STORE_ERROR,
    STORE_RELATIVE_PATH,
    ApprovalEntry,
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


def _private_mkdir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def write_policy(cfg, text: str) -> Path:
    path = Path(cfg.workspace.root) / ".harness" / "policy.toml"
    _private_mkdir(path.parent)
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def write_store_payload(cfg, payload: dict) -> Path:
    path = store_file(cfg)
    _private_mkdir(path.parent)
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def store_payload(cfg) -> dict:
    return json.loads(store_file(cfg).read_text(encoding="utf-8"))


def rule_text(prefix: str) -> str:
    return f'[[rule]]\naction = "write"\nmatch = "prefix:{prefix}"\neffect = "ask"\n'


# --- store ---


def test_store_is_atomic_with_0600_and_project_schema(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    book = make_book(cfg)
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    path = store_file(cfg)
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert (payload["schema"], payload["scope"]) == (2, "project")
    assert payload["epoch"] == book.epoch and payload["updated_at"]
    assert payload["enabled"] is True and payload["generation"] == 1
    assert len(payload["entries"]) == 1
    entry = payload["entries"][0]
    assert (entry["action"], entry["kind"], entry["pattern"], entry["epoch"]) == (
        "write", "path", "note.txt", book.epoch)
    assert entry["generation"] == 1 and entry["legacy"] is False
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
    _private_mkdir(policy.parent)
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


def test_repeated_action_only_reuses_the_approved_path(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    answers = iter(["session", False])
    _, asked, _ = run_with(cfg, [act("write", path="note.txt", content="first"),
                                 act("write", path="note.txt", content="second"),
                                 act("write", path="other.txt", content="outside"),
                                 act("finish", summary="ok")], lambda label, reason: next(answers))
    assert len(asked) == 2 and "note.txt" in asked[0] and "other.txt" in asked[1]
    assert (Path(cfg.workspace.root) / "note.txt").read_text() == "second"
    assert not (Path(cfg.workspace.root) / "other.txt").exists()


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


# --- observed lineage: policy round-trips, disabled/legacy, concurrency, typed failures ---


def _valid_schema2_payload(epoch: str = "ep-test", patterns: tuple[str, ...] = ()) -> dict:
    entries = [
        {
            "action": "write",
            "kind": "path",
            "pattern": pattern,
            "epoch": epoch,
            "saved_at": "2026-01-01T00:00:00Z",
            "generation": 1,
            "legacy": False,
        }
        for pattern in patterns
    ]
    return {
        "schema": 2,
        "scope": "project",
        "epoch": epoch,
        "enabled": True,
        "generation": 1,
        "entries": entries,
        "updated_at": "2026-01-01T00:00:00Z",
    }


def test_policy_round_trip_does_not_revive_stored_always_or_auto_approve(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    write_policy(cfg, rule_text("docs/"))
    first = make_book(cfg)
    assert first.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    epoch_a = first.epoch
    generation_a = store_payload(cfg)["generation"]

    write_policy(cfg, rule_text("other/"))
    middle = SavedApprovals.for_config(cfg)
    epoch_b = middle.epoch
    assert epoch_b != epoch_a
    payload_mid = store_payload(cfg)
    assert payload_mid["epoch"] == epoch_b and payload_mid["generation"] > generation_a
    assert EVENT_EPOCH_CHANGED in event_names(middle)
    assert middle.match(write_action()) is None

    write_policy(cfg, rule_text("docs/"))
    back = SavedApprovals.for_config(cfg)
    assert back.epoch == epoch_a != epoch_b
    payload_back = store_payload(cfg)
    assert payload_back["epoch"] == epoch_a and payload_back["generation"] > payload_mid["generation"]
    assert back.match(write_action()) is None
    assert EVENT_EPOCH_CHANGED in event_names(back)
    entries = payload_back["entries"]
    assert len(entries) == 1
    assert entries[0]["pattern"] == "note.txt"
    assert entries[0]["epoch"] == epoch_a and entries[0]["generation"] == generation_a

    asked: list[str] = []
    report, _, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="third"), act("finish", summary="ok")],
        lambda label, reason: asked.append(label) or False,
        session_id="roundtrip",
    )
    assert report.stop_reason == "finish"
    assert asked, "после A->B->A сохранённый always не должен снимать вопрос"
    assert not (root / "note.txt").exists()

    # Новый явный жест после перехода фиксирует текущее поколение и снова живёт до
    # следующего наблюдённого изменения политики.
    assert back.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    payload_fresh = store_payload(cfg)
    fresh_entry = payload_fresh["entries"][-1]
    assert fresh_entry["pattern"] == "note.txt"
    assert fresh_entry["epoch"] == back.epoch == epoch_a
    assert fresh_entry["generation"] == payload_fresh["generation"] == back.generation
    assert fresh_entry["legacy"] is False
    assert make_book(cfg).match(write_action()) == CHOICE_ALWAYS
    write_policy(cfg, rule_text("later/"))
    assert make_book(cfg).match(write_action()) is None


def test_disable_reenable_observes_revocation_metadata_and_never_resurrects(tmp_path: Path) -> None:
    cfg_on = make_config(tmp_path, approvals={"saved": True})
    root = Path(cfg_on.workspace.root)
    root.mkdir(parents=True)
    book = make_book(cfg_on)
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    payload_on = store_payload(cfg_on)
    assert payload_on["enabled"] is True and payload_on["generation"] == 1
    entries_before = payload_on["entries"]

    cfg_off = make_config(tmp_path, approvals={"saved": False})
    off = SavedApprovals.for_config(cfg_off)
    assert off.enabled is False
    assert off.match(write_action()) is None
    payload_off = store_payload(cfg_off)
    assert payload_off["enabled"] is False
    assert payload_off["generation"] > payload_on["generation"]
    assert payload_off["entries"] == entries_before, "disabled-наблюдение не добавляет гранты и не стирает аудит"
    assert EVENT_EPOCH_CHANGED in event_names(off)
    raw_after_off = store_file(cfg_on).read_bytes()
    assert off.match(write_action()) is None
    assert store_file(cfg_on).read_bytes() == raw_after_off, "повторное неизменное наблюдение не переписывает store"

    cfg_reenabled = make_config(tmp_path, approvals={"saved": True})
    again = SavedApprovals.for_config(cfg_reenabled)
    assert again.enabled is True
    assert again.match(write_action()) is None
    payload_again = store_payload(cfg_on)
    assert payload_again["enabled"] is True
    assert payload_again["generation"] > payload_off["generation"]
    assert payload_again["entries"] == entries_before

    asked: list[str] = []
    report, _, _ = run_with(
        cfg_reenabled,
        [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        lambda label, reason: asked.append(label) or False,
        session_id="reenabled",
    )
    assert report.stop_reason == "finish"
    assert asked
    assert not (root / "note.txt").exists()
    assert again.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    assert make_book(cfg_reenabled).match(write_action()) == CHOICE_ALWAYS


def test_legacy_schema1_is_audit_only_and_fresh_gesture_preserves_profile(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    epoch = policy_epoch(cfg, cfg.workspace.root)
    legacy = {
        "schema": 1,
        "scope": "project",
        "epoch": epoch,
        "entries": [
            {"action": "write", "kind": "path", "pattern": "note.txt", "epoch": epoch,
             "saved_at": "2026-01-01T00:00:00Z"},
            {"action": "write", "kind": "path", "pattern": "other.txt", "epoch": "old-epoch",
             "saved_at": "2025-01-01T00:00:00Z"},
        ],
        "updated_at": "2026-01-01T00:00:00Z",
    }
    write_store_payload(cfg, legacy)

    book = make_book(cfg)
    assert book.match(write_action("note.txt")) is None
    assert book.match(write_action("other.txt")) is None
    migrated = store_payload(cfg)
    assert migrated["schema"] == 2 and migrated["generation"] == 1
    assert migrated["enabled"] is True and migrated["epoch"] == epoch
    entries = migrated["entries"]
    assert {item["pattern"] for item in entries} == {"note.txt", "other.txt"}
    assert all(item["legacy"] is True and item["generation"] == 0 for item in entries)

    assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
    after = store_payload(cfg)
    entries = after["entries"]
    assert [item["pattern"] for item in entries].count("note.txt") == 2
    assert any(item["pattern"] == "other.txt" and item["legacy"] is True for item in entries)
    legacy_entries = [item for item in entries if item["legacy"]]
    assert len(legacy_entries) == 2
    assert all(item["generation"] == 0 for item in legacy_entries)
    fresh_entries = [item for item in entries if not item["legacy"]]
    assert len(fresh_entries) == 1
    fresh = fresh_entries[0]
    assert fresh["pattern"] == "note.txt" and fresh["epoch"] == book.epoch
    assert fresh["generation"] == after["generation"] == 1
    assert book.match(write_action("note.txt")) == CHOICE_ALWAYS
    assert book.match(write_action("other.txt")) is None


def test_legacy_schema1_never_authorizes_across_disabled_reenabled(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    epoch = policy_epoch(cfg, cfg.workspace.root)
    write_store_payload(cfg, {
        "schema": 1, "scope": "project", "epoch": epoch,
        "entries": [{"action": "write", "kind": "path", "pattern": "note.txt",
                     "epoch": epoch, "saved_at": "2026-01-01T00:00:00Z"}],
        "updated_at": "2026-01-01T00:00:00Z",
    })
    off = SavedApprovals.for_config(make_config(tmp_path, approvals={"saved": False}))
    assert off.match(write_action()) is None
    on = SavedApprovals.for_config(make_config(tmp_path, approvals={"saved": True}))
    assert on.match(write_action()) is None
    payload = store_payload(cfg)
    assert payload["schema"] == 2 and payload["enabled"] is True
    assert payload["entries"][0]["legacy"] is True
    assert payload["entries"][0]["generation"] == 0


def test_unchanged_valid_schema2_is_not_rewritten(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    book = make_book(cfg)
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    path = store_file(cfg)
    before = path.read_bytes()
    before_stat = path.stat()
    again = make_book(cfg)
    assert again.match(write_action()) == CHOICE_ALWAYS
    assert path.read_bytes() == before
    assert path.stat().st_ino == before_stat.st_ino
    assert path.stat().st_mtime_ns == before_stat.st_mtime_ns
    assert [item.name for item in path.parent.iterdir()] == ["approvals.json"]


def _bad_store_setup(cfg, tmp_path: Path, kind: str) -> tuple[str, object]:
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    path = store_file(cfg)
    if kind == "malformed-json":
        _private_mkdir(path.parent)
        path.write_bytes(b"{not json")
        os.chmod(path, 0o600)
        return "store_malformed", path
    if kind == "root-list":
        _private_mkdir(path.parent)
        path.write_bytes(b"[]")
        os.chmod(path, 0o600)
        return "store_malformed", path
    if kind == "duplicate-json":
        _private_mkdir(path.parent)
        path.write_bytes(b'{"schema":2,"schema":2,"scope":"project"}')
        os.chmod(path, 0o600)
        return "store_malformed", path
    if kind == "unknown-schema":
        payload = _valid_schema2_payload()
        payload["schema"] = 99
        write_store_payload(cfg, payload)
        return "store_schema_unsupported", path
    if kind == "wrong-type":
        payload = _valid_schema2_payload()
        payload["generation"] = "1"
        write_store_payload(cfg, payload)
        return "store_malformed", path
    if kind == "missing-enabled":
        payload = _valid_schema2_payload()
        del payload["enabled"]
        write_store_payload(cfg, payload)
        return "store_malformed", path
    if kind == "malformed-legacy":
        write_store_payload(cfg, {"schema": 1, "scope": "project", "epoch": "e",
                                  "entries": [{"action": "write", "kind": "path", "pattern": 3}]})
        return "store_malformed", path
    if kind == "symlink-file":
        target = root / "target.json"
        payload = _valid_schema2_payload("e")
        target.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(target, 0o600)
        _private_mkdir(path.parent)
        os.symlink(target, path)
        return "store_symlink", path
    if kind == "symlink-dir":
        outside = root / "outside-harness"
        outside.mkdir()
        payload = _valid_schema2_payload("e")
        outside_store = outside / "approvals.json"
        outside_store.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(outside_store, 0o600)
        os.symlink(outside, path.parent)
        return "store_symlink", path
    if kind == "nonprivate":
        payload = _valid_schema2_payload("e")
        write_store_payload(cfg, payload)
        os.chmod(path, 0o644)
        return "store_nonprivate", path
    if kind == "unreadable":
        payload = _valid_schema2_payload("e")
        write_store_payload(cfg, payload)
        os.chmod(path, 0o000)
        return "store_unreadable", path
    if kind == "directory":
        _private_mkdir(path.parent)
        path.mkdir(parents=True, exist_ok=True)
        return "store_not_regular", path
    if kind == "world-writable-dir":
        payload = _valid_schema2_payload("e")
        write_store_payload(cfg, payload)
        os.chmod(path.parent, 0o777)
        return "store_nonprivate", path
    if kind == "hardlink":
        target = root / "target.json"
        payload = _valid_schema2_payload("e")
        target.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(target, 0o600)
        _private_mkdir(path.parent)
        os.link(target, path)
        return "store_hardlink", path
    raise AssertionError(kind)


@pytest.mark.parametrize(("kind", "code"), [
    ("malformed-json", "store_malformed"),
    ("root-list", "store_malformed"),
    ("duplicate-json", "store_malformed"),
    ("unknown-schema", "store_schema_unsupported"),
    ("wrong-type", "store_malformed"),
    ("missing-enabled", "store_malformed"),
    ("malformed-legacy", "store_malformed"),
    ("symlink-file", "store_symlink"),
    ("symlink-dir", "store_symlink"),
    ("nonprivate", "store_nonprivate"),
    ("unreadable", "store_unreadable"),
    ("directory", "store_not_regular"),
    ("world-writable-dir", "store_nonprivate"),
    ("hardlink", "store_hardlink"),
])
def test_bad_store_is_typed_failure_without_clobber(tmp_path: Path, kind: str, code: str) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    expected_code, path = _bad_store_setup(cfg, tmp_path, kind)
    assert expected_code == code
    before_target: bytes | None = None
    if kind == "symlink-file":
        before_target = (root / "target.json").read_bytes()
    elif kind == "symlink-dir":
        before_target = (root / "outside-harness" / "approvals.json").read_bytes()
    elif kind in {"malformed-json", "root-list", "duplicate-json", "unknown-schema", "wrong-type",
                  "missing-enabled", "malformed-legacy", "nonprivate", "hardlink"}:
        before_target = path.read_bytes()
    # Для unreadable файл уже chmod 000: проверяем режим/неизменность после возврата прав в finally.

    store = ProjectApprovalStore(root)
    with pytest.raises(ApprovalStoreError) as excinfo:
        store.load()
    assert excinfo.value.code == code

    book = make_book(cfg)
    book_code = code
    assert book.store_error is not None and book.store_error.code == book_code
    assert book.match(write_action()) is None
    assert any(event.get("event") == EVENT_STORE_ERROR and event.get("error_code") == book_code
               for event in book.events)
    result = book.choose("always", write_action(), mode_reason())
    assert result == CHOICE_ONCE
    assert any(event.get("event") == EVENT_SAVE_REFUSED and event.get("error_code") == book_code
               for event in book.events)

    try:
        if kind == "symlink-file":
            assert path.is_symlink()
            assert (root / "target.json").read_bytes() == before_target
        elif kind == "symlink-dir":
            assert path.parent.is_symlink()
            assert (root / "outside-harness" / "approvals.json").read_bytes() == before_target
        elif kind == "directory":
            assert path.is_dir()
        elif kind == "unreadable":
            assert stat.S_IMODE(path.stat().st_mode) == 0o000
        else:
            if before_target is not None:
                assert path.read_bytes() == before_target
            if kind == "nonprivate":
                assert stat.S_IMODE(path.stat().st_mode) == 0o644
            elif kind == "world-writable-dir":
                assert stat.S_IMODE(path.parent.stat().st_mode) == 0o777
                assert [item.name for item in path.parent.iterdir()] == ["approvals.json"]
            elif kind in {"malformed-json", "root-list", "duplicate-json", "unknown-schema",
                          "wrong-type", "missing-enabled", "malformed-legacy"}:
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        if kind == "unreadable":
            os.chmod(path, 0o600)
        if kind == "world-writable-dir":
            os.chmod(path.parent, 0o700)
    if kind == "unreadable":
        assert json.loads(path.read_text(encoding="utf-8")) == _valid_schema2_payload("e")


def test_policy_absent_empty_readable_and_bad_sources_are_typed(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    absent = policy_epoch(cfg, cfg.workspace.root)
    assert len(absent) == 64
    policy = root / ".harness" / "policy.toml"
    _private_mkdir(policy.parent)
    policy.write_text("", encoding="utf-8")
    os.chmod(policy, 0o600)
    assert stat.S_ISREG(policy.lstat().st_mode)
    empty = policy_epoch(cfg, cfg.workspace.root)
    assert len(empty) == 64 and empty != absent
    policy.write_text(rule_text("docs/"), encoding="utf-8")
    os.chmod(policy, 0o600)
    content = policy_epoch(cfg, cfg.workspace.root)
    assert content != empty

    os.chmod(policy, 0o000)
    try:
        with pytest.raises(ApprovalStoreError) as excinfo:
            policy_epoch(cfg, cfg.workspace.root)
        assert excinfo.value.code == "policy_unreadable"
    finally:
        os.chmod(policy, 0o600)

    outside = tmp_path / "outside.toml"
    outside.write_text(rule_text("outside/"), encoding="utf-8")
    os.chmod(outside, 0o600)
    policy.unlink()
    os.symlink(outside, policy)
    with pytest.raises(ApprovalStoreError) as excinfo:
        policy_epoch(cfg, cfg.workspace.root)
    assert excinfo.value.code == "policy_symlink"
    # for_config тоже не выдаёт разрешения при плохом policy.toml и даёт типизированный код
    book = make_book(cfg)
    assert book.store_error is not None and book.store_error.code == "policy_symlink"
    assert book.match(write_action()) is None
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ONCE
    assert not store_file(cfg).exists()


def test_epoch_includes_effective_enabled(tmp_path: Path) -> None:
    cfg_on = make_config(tmp_path, approvals={"saved": True})
    cfg_off = make_config(tmp_path, approvals={"saved": False})
    root = Path(cfg_on.workspace.root)
    root.mkdir(parents=True)
    assert policy_epoch(cfg_on, root) != policy_epoch(cfg_off, root)
    assert policy_epoch(cfg_on, root, enabled=False) == policy_epoch(cfg_off, root)
    assert policy_epoch(cfg_on, root, enabled=True) == policy_epoch(cfg_on, root)


def test_state_restore_binds_generation_and_policy_transition(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    book = make_book(cfg)
    assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
    assert book.choose("session", write_action("session.txt"), mode_reason()) == CHOICE_SESSION
    state = book.state()
    assert state["epoch"] == book.epoch and state["generation"] == book.generation == 1
    assert state["enabled"] is True

    restored = make_book(cfg)
    restored.restore(state)
    assert restored.session_entries
    assert restored.match(write_action("session.txt")) == CHOICE_SESSION
    assert restored.match(write_action("note.txt")) == CHOICE_ALWAYS

    old_state_without_generation = {k: v for k, v in state.items() if k != "generation"}
    write_policy(cfg, rule_text("docs/"))
    changed = make_book(cfg)
    changed.restore(state)
    assert changed.session_entries == ()
    assert changed.match(write_action("session.txt")) is None
    assert "generation" in changed.state()

    # даже если старый epoch случайно совпадает, checkpoint без generation не продолжает сессию
    rerenabled = make_book(cfg)
    rerenabled.restore({**old_state_without_generation, "epoch": rerenabled.epoch})
    assert rerenabled.session_entries == ()
    assert rerenabled.match(write_action("session.txt")) is None


def test_concurrent_choose_threads_preserve_both_resources(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    barrier = threading.Barrier(2)
    results: list[str | None] = [None, None]

    def worker(index: int, pattern: str) -> None:
        book = SavedApprovals(ProjectApprovalStore(root), epoch="ep-concurrent")
        barrier.wait(timeout=10)
        results[index] = book.choose("always", write_action(pattern), mode_reason())

    threads = [
        threading.Thread(target=worker, args=(0, "one.txt")),
        threading.Thread(target=worker, args=(1, "two.txt")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert results == [CHOICE_ALWAYS, CHOICE_ALWAYS]
    payload = store_payload(cfg)
    assert sorted(item["pattern"] for item in payload["entries"]) == ["one.txt", "two.txt"]
    assert payload["generation"] == 1
    assert all(item["generation"] == 1 and item["epoch"] == "ep-concurrent" for item in payload["entries"])


def _process_choose_worker(workspace: str, pattern: str, epoch: str, barrier, queue) -> None:
    try:
        book = SavedApprovals(ProjectApprovalStore(workspace), epoch=epoch)
        barrier.wait(timeout=15)
        result = book.choose("always", write_action(pattern), mode_reason())
        queue.put((pattern, result, book.generation))
    except BaseException as exc:  # pragma: no cover - диагностика дочернего процесса
        queue.put((pattern, f"ERROR:{type(exc).__name__}:{exc}", -1))


def test_concurrent_choose_processes_preserve_both_resources(tmp_path: Path, monkeypatch) -> None:
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("fork недоступен")
    ctx = multiprocessing.get_context("fork")
    private_home = tmp_path / "private-home"
    private_home.mkdir()
    monkeypatch.setenv("HOME", str(private_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(private_home / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(private_home / "state"))
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True)
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    workers = [
        ctx.Process(target=_process_choose_worker, args=(str(root), pattern, "ep-mp", barrier, queue))
        for pattern in ("one.txt", "two.txt")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)
        assert worker.exitcode == 0
    records = [queue.get(timeout=5) for _ in workers]
    assert sorted(record[0] for record in records) == ["one.txt", "two.txt"]
    assert all(record[1] == CHOICE_ALWAYS for record in records)
    payload = store_payload(cfg)
    assert sorted(item["pattern"] for item in payload["entries"]) == ["one.txt", "two.txt"]
    assert payload["generation"] == 1
    assert all(item["generation"] == 1 for item in payload["entries"])


# --- review repair regressions: generation floor, durability, root store, recursion, symlink root, observer audit ---


def test_generation_floor_survives_removed_store_and_rejects_old_checkpoint(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
    assert book.choose("session", write_action("sess.txt"), mode_reason()) == CHOICE_SESSION
    state = book.state()
    assert state["generation"] == 1
    assert len(state["session"]) == 1
    path = store_file(cfg)
    path.unlink()

    assert book.match(write_action("note.txt")) is None
    assert book.generation == 2
    assert book.match(write_action("sess.txt")) is None
    assert book.session_entries == ()

    result = book.choose("always", write_action("other.txt"), mode_reason())
    assert result == CHOICE_ALWAYS
    payload = store_payload(cfg)
    assert payload["generation"] > 2, "после наблюдённого reset нельзя писать generation=1/2"
    assert payload["entries"][-1]["pattern"] == "other.txt"
    assert payload["entries"][-1]["generation"] == payload["generation"]

    fresh = SavedApprovals.for_config(cfg)
    fresh.restore(state)
    assert fresh.session_entries == ()
    assert fresh.match(write_action("sess.txt")) is None
    assert fresh.match(write_action("note.txt")) is None
    assert fresh.match(write_action("other.txt")) == CHOICE_ALWAYS

    book.restore(state)
    assert book.session_entries == ()
    assert book.match(write_action("sess.txt")) is None
    assert book.match(write_action("note.txt")) is None
    assert book.match(write_action("other.txt")) == CHOICE_ALWAYS


def test_generation_floor_heals_stale_header_rollback_and_invalidates_old_state(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
    backup_generation_1 = store_file(cfg).read_bytes()
    state_generation_1 = book.state()

    write_policy(cfg, rule_text("docs/"))
    assert book.match(write_action("note.txt")) is None
    assert book.generation == 2
    assert store_payload(cfg)["generation"] == 2

    # Наблюдённый откат файла к старому валидному заголовку generation=1 не должен оживлять грант.
    store_file(cfg).write_bytes(backup_generation_1)
    os.chmod(store_file(cfg), 0o600)
    assert book.match(write_action("note.txt")) is None
    healed = store_payload(cfg)
    assert healed["generation"] == 3
    assert healed["entries"][0]["generation"] == 1
    assert book.generation == 3
    assert book.match(write_action("note.txt")) is None

    fresh = SavedApprovals.for_config(cfg)
    assert fresh.generation == 3
    assert fresh.match(write_action("note.txt")) is None
    fresh.restore(state_generation_1)
    assert fresh.session_entries == ()
    assert fresh.match(write_action("note.txt")) is None
    assert book.generation >= 3


def test_direct_store_write_generation_cannot_regress_or_reuse_and_rejects_bool(tmp_path: Path) -> None:
    root = tmp_path / "work"
    root.mkdir(mode=0o700)
    store = ProjectApprovalStore(root)
    entry = ApprovalEntry("write", "path", "note.txt", epoch="ep")
    first = store.write([entry], epoch="ep", generation=1)
    assert first.generation == 1
    assert first.durability_unknown is False
    store_path = root / STORE_RELATIVE_PATH
    before = store_path.read_bytes()

    with pytest.raises(ApprovalStoreError) as excinfo:
        store.write([entry], epoch="ep", generation=1)
    assert excinfo.value.code == "store_generation_regression"
    with pytest.raises(ApprovalStoreError) as excinfo:
        store.write([entry], epoch="ep", generation=0)
    assert excinfo.value.code == "store_invalid_argument"
    for bad in (True, False, 1.5, "2"):
        with pytest.raises(ApprovalStoreError) as excinfo:
            store.write([entry], epoch="ep", generation=bad)  # type: ignore[arg-type]
        assert excinfo.value.code == "store_invalid_argument"
    assert store_path.read_bytes() == before
    assert store.load().generation == 1

    second = store.write([entry, ApprovalEntry("write", "path", "two.txt", epoch="ep")], epoch="ep", generation=2)
    assert second.generation == 2
    assert store.load().generation == 2


def test_generation_floor_legacy_after_observed_store_never_authorizes(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
    state = book.state()
    epoch = book.epoch
    write_store_payload(cfg, {
        "schema": 1, "scope": "project", "epoch": epoch,
        "entries": [{"action": "write", "kind": "path", "pattern": "note.txt",
                     "epoch": epoch, "saved_at": "2026-01-01T00:00:00Z"}],
        "updated_at": "2026-01-01T00:00:00Z",
    })
    assert book.match(write_action("note.txt")) is None
    payload = store_payload(cfg)
    assert payload["schema"] == 2 and payload["generation"] > 1
    assert payload["entries"][0]["legacy"] is True and payload["entries"][0]["generation"] == 0
    assert book.match(write_action("note.txt")) is None
    fresh = SavedApprovals.for_config(cfg)
    fresh.restore(state)
    assert fresh.session_entries == ()
    assert fresh.match(write_action("note.txt")) is None


def test_session_grant_generation_consistency_around_missing_reset(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    assert book.choose("session", write_action("sess.txt"), mode_reason()) == CHOICE_SESSION
    assert book.generation == 1
    assert book.match(write_action("sess.txt")) == CHOICE_SESSION
    # Первая запись store в непрерывной свежей линии сохраняет generation=1 и сессионный грант.
    assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
    assert store_payload(cfg)["generation"] == 1
    assert book.match(write_action("sess.txt")) == CHOICE_SESSION
    state = book.state()
    store_file(cfg).unlink()
    assert book.match(write_action("sess.txt")) is None
    assert book.generation == 2
    assert book.choose("session", write_action("sess2.txt"), mode_reason()) == CHOICE_SESSION
    assert book.match(write_action("sess2.txt")) == CHOICE_SESSION
    assert book.choose("always", write_action("other.txt"), mode_reason()) == CHOICE_ALWAYS
    payload = store_payload(cfg)
    assert payload["generation"] == 3
    assert book.match(write_action("sess.txt")) is None
    assert book.match(write_action("sess2.txt")) is None, "generation сменился после reset"
    fresh = SavedApprovals.for_config(cfg)
    fresh.restore(state)
    assert fresh.session_entries == ()
    assert fresh.match(write_action("sess.txt")) is None


def test_post_replace_directory_fsync_failure_is_consistent_availability_with_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    real_fsync = os.fsync

    def faulty_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "injected directory fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", faulty_fsync)
    result = book.choose("always", write_action("note.txt"), mode_reason())
    monkeypatch.setattr(os, "fsync", real_fsync)

    assert result == CHOICE_ALWAYS
    assert book.store_error is None
    assert book.durability_unknown is True
    assert any(event.get("event") == EVENT_DURABILITY_UNKNOWN
               and event.get("durability_unknown") is True for event in book.events)
    saved = [event for event in book.events if event.get("event") == EVENT_SAVED]
    assert saved and saved[-1]["durability_unknown"] is True
    assert all(event.get("durable", False) is not True for event in book.events)
    assert book.match(write_action("note.txt")) == CHOICE_ALWAYS
    fresh = SavedApprovals.for_config(cfg)
    assert fresh.store_error is None
    assert fresh.match(write_action("note.txt")) == CHOICE_ALWAYS
    payload = store_payload(cfg)
    assert payload["generation"] == 1 and payload["entries"][0]["pattern"] == "note.txt"
    assert [item.name for item in store_file(cfg).parent.iterdir()] == ["approvals.json"]


def test_post_replace_directory_fsync_failure_direct_store_write_reports_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "work"
    root.mkdir(mode=0o700)
    store = ProjectApprovalStore(root)
    real_fsync = os.fsync

    def faulty_fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "injected directory fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", faulty_fsync)
    outcome = store.write([ApprovalEntry("write", "path", "note.txt", epoch="ep")], epoch="ep")
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert outcome.durability_unknown is True
    assert outcome.generation == 1
    assert store.last_write_durability_unknown is True
    snapshot = store.load()
    assert snapshot.generation == 1 and snapshot.exists
    assert SavedApprovals(store, epoch="ep").match(write_action("note.txt")) == CHOICE_ALWAYS


def test_fsync_failure_before_replace_refuses_without_installed_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)

    def fail_file_fsync(fd: int) -> None:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "injected temp fsync failure")
        return real_fsync(fd)

    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", fail_file_fsync)
    result = book.choose("always", write_action("note.txt"), mode_reason())
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert result == CHOICE_ONCE
    assert not store_file(cfg).exists()
    assert book.match(write_action("note.txt")) is None
    assert any(event.get("event") == EVENT_SAVE_REFUSED
               and event.get("error_code") == "store_write_failed" for event in book.events)
    assert SavedApprovals.for_config(cfg).match(write_action("note.txt")) is None


def test_replace_failure_refuses_without_installed_grant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    real_replace = os.replace

    def failing_replace(*args, **kwargs):
        raise OSError(5, "injected replace failure")

    monkeypatch.setattr(os, "replace", failing_replace)
    result = book.choose("always", write_action("note.txt"), mode_reason())
    monkeypatch.setattr(os, "replace", real_replace)
    assert result == CHOICE_ONCE
    assert not store_file(cfg).exists()
    assert book.match(write_action("note.txt")) is None
    assert [item.name for item in store_file(cfg).parent.iterdir()] == []


def test_post_replace_verification_mismatch_quarantines_without_deleting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    original = ProjectApprovalStore._read_existing_locked
    calls = {"count": 0}

    def tampered(self, parent_fd: int, name: str):
        raw, identity = original(self, parent_fd, name)
        calls["count"] += 1
        # Первое чтение после replace возвращает байты, не совпадающие с записанными.
        if calls["count"] == 1:
            return raw.replace(b"note.txt", b"evil.txt"), identity
        return raw, identity

    monkeypatch.setattr(ProjectApprovalStore, "_read_existing_locked", tampered)
    result = book.choose("always", write_action("note.txt"), mode_reason())
    monkeypatch.setattr(ProjectApprovalStore, "_read_existing_locked", original)
    assert result == CHOICE_ONCE
    assert any(event.get("event") == EVENT_SAVE_REFUSED
               and event.get("error_code") == "store_verify_failed" for event in book.events)
    assert not store_file(cfg).exists()
    quarantined = [item for item in store_file(cfg).parent.iterdir() if item.name.endswith(".quarantine")]
    assert len(quarantined) == 1
    assert b"note.txt" in quarantined[0].read_bytes(), "непроверенный файл сохранён, не удалён"
    assert book.match(write_action("note.txt")) is None
    assert SavedApprovals.for_config(cfg).match(write_action("note.txt")) is None


def test_root_custom_store_requires_private_owned_parent(tmp_path: Path) -> None:
    for mode in (0o777, 0o775):
        cfg = make_config(tmp_path / f"bad-{oct(mode)}", approvals={"store": "approvals.json"})
        root = Path(cfg.workspace.root)
        root.mkdir(parents=True, mode=0o700)
        os.chmod(root, mode)
        book = make_book(cfg)
        assert book.store_error is not None and book.store_error.code == "store_nonprivate"
        assert book.choose("always", write_action(), mode_reason()) == CHOICE_ONCE
        assert not (root / "approvals.json").exists()
        assert book.match(write_action()) is None

    for mode in (0o700, 0o755):
        cfg = make_config(tmp_path / f"good-{oct(mode)}", approvals={"store": "approvals.json"})
        root = Path(cfg.workspace.root)
        root.mkdir(parents=True, mode=0o700)
        os.chmod(root, mode)
        book = make_book(cfg)
        assert book.store_error is None
        assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
        path = root / "approvals.json"
        assert path.is_file() and stat.S_IMODE(path.stat().st_mode) == 0o600
        assert book.match(write_action("note.txt")) == CHOICE_ALWAYS
        assert SavedApprovals.for_config(cfg).match(write_action("note.txt")) == CHOICE_ALWAYS


def test_nested_harness_directory_must_be_private_not_group_or_world_writable(tmp_path: Path) -> None:
    for mode in (0o775, 0o777):
        cfg = make_config(tmp_path / f"bad-{oct(mode)}")
        root = Path(cfg.workspace.root)
        root.mkdir(parents=True, mode=0o700)
        harness = root / ".harness"
        harness.mkdir(mode=0o700)
        os.chmod(harness, mode)
        book = make_book(cfg)
        assert book.store_error is not None and book.store_error.code == "store_nonprivate"
        assert book.choose("always", write_action(), mode_reason()) == CHOICE_ONCE
        assert not (root / ".harness" / "approvals.json").exists()
        assert book.match(write_action()) is None
        with pytest.raises(ApprovalStoreError) as excinfo:
            policy_epoch(cfg, root)
        assert excinfo.value.code == "policy_nonprivate"


def test_root_world_writable_ancestor_fails_closed_for_policy_and_store(tmp_path: Path) -> None:
    cfg = make_config(tmp_path / "root777")
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    os.chmod(root, 0o777)
    with pytest.raises(ApprovalStoreError) as excinfo:
        policy_epoch(cfg, root)
    assert excinfo.value.code == "policy_nonprivate"
    book = make_book(cfg)
    assert book.store_error is not None and book.store_error.code == "store_nonprivate"
    assert book.match(write_action()) is None


def test_deep_nested_store_json_is_typed_failure_without_clobber(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    path = store_file(cfg)
    _private_mkdir(path.parent)
    deep = ("[" * 10000 + "]" * 10000).encode()
    assert len(deep) >= 20_000
    path.write_bytes(deep)
    os.chmod(path, 0o600)

    store = ProjectApprovalStore(root)
    with pytest.raises(ApprovalStoreError) as excinfo:
        store.load()
    assert excinfo.value.code == "store_malformed"
    assert "RecursionError" not in str(excinfo.value)
    assert str(root) not in str(excinfo.value) and "[[[[" not in str(excinfo.value)

    book = SavedApprovals.for_config(cfg)
    assert book.store_error is not None and book.store_error.code == "store_malformed"
    assert book.match(write_action()) is None
    assert book.saved_entries == ()
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ONCE
    assert any(event.get("event") == EVENT_STORE_ERROR and event.get("error_code") == "store_malformed"
               for event in book.events)
    assert any(event.get("event") == EVENT_SAVE_REFUSED and event.get("error_code") == "store_malformed"
               for event in book.events)
    assert path.read_bytes() == deep
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # Инициализация цикла с битым store не падает и не выдаёт разрешение.
    report, asked, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        "once",
        session_id="deep-json",
    )
    assert report.stop_reason == "finish"
    assert asked, "битый store не даёт сохранённого разрешения"
    assert path.read_bytes() == deep


def test_symlink_workspace_root_resolves_consistently_for_store_and_policy(tmp_path: Path) -> None:
    real = tmp_path / "real-workspace"
    real.mkdir(mode=0o700)
    link = tmp_path / "linked-workspace"
    os.symlink(real, link)
    write_policy_file = real / ".harness" / "policy.toml"
    _private_mkdir(write_policy_file.parent)
    write_policy_file.write_text(rule_text("docs/"), encoding="utf-8")
    os.chmod(write_policy_file, 0o600)
    cfg = make_config(tmp_path, workspace={"root": str(link)})

    assert policy_epoch(cfg, link) == policy_epoch(cfg, real)
    store = ProjectApprovalStore(link)
    assert store.workspace == real.resolve()
    assert store.path == real.resolve() / ".harness" / "approvals.json"
    book = SavedApprovals.for_config(cfg)
    assert book.store_error is None
    assert book.choose("always", write_action("note.txt"), mode_reason()) == CHOICE_ALWAYS
    assert (real / ".harness" / "approvals.json").is_file()
    assert link.is_symlink()
    assert book.match(write_action("note.txt")) == CHOICE_ALWAYS
    fresh = SavedApprovals.for_config(cfg, workspace=link)
    assert fresh.store_error is None
    assert fresh.match(write_action("note.txt")) == CHOICE_ALWAYS

    write_policy_file.write_text(rule_text("other/"), encoding="utf-8")
    os.chmod(write_policy_file, 0o600)
    changed = SavedApprovals.for_config(cfg)
    assert changed.store_error is None
    assert changed.epoch != book.epoch
    assert changed.match(write_action("note.txt")) is None


def test_symlink_workspace_root_does_not_loosen_file_redirects_or_nonprivate_target(tmp_path: Path) -> None:
    real = tmp_path / "real-workspace"
    real.mkdir(mode=0o700)
    _private_mkdir(real / ".harness")
    outside = tmp_path / "outside-policy.toml"
    outside.write_text(rule_text("outside/"), encoding="utf-8")
    os.chmod(outside, 0o600)
    os.symlink(outside, real / ".harness" / "policy.toml")
    link = tmp_path / "linked-workspace"
    os.symlink(real, link)
    cfg = make_config(tmp_path / "redirect", workspace={"root": str(link)})
    with pytest.raises(ApprovalStoreError) as excinfo:
        policy_epoch(cfg, link)
    assert excinfo.value.code == "policy_symlink"
    book = SavedApprovals.for_config(cfg)
    assert book.store_error is not None and book.store_error.code == "policy_symlink"
    assert book.match(write_action()) is None

    os.unlink(real / ".harness" / "policy.toml")
    os.chmod(real, 0o777)
    with pytest.raises(ApprovalStoreError) as excinfo:
        policy_epoch(cfg, link)
    assert excinfo.value.code == "policy_nonprivate"
    bad_book = SavedApprovals.for_config(cfg)
    assert bad_book.store_error is not None and bad_book.store_error.code == "store_nonprivate"
    assert bad_book.match(write_action()) is None
    with pytest.raises(ApprovalStoreError):
        ProjectApprovalStore(link).load()


def test_second_observer_reports_moved_epoch_generation_exactly_once(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    write_policy(cfg, rule_text("docs/"))
    first = SavedApprovals.for_config(cfg)
    assert first.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    old_epoch = first.epoch
    second = SavedApprovals.for_config(cfg)
    assert second.match(write_action()) == CHOICE_ALWAYS
    assert EVENT_EPOCH_CHANGED not in event_names(second)

    write_policy(cfg, rule_text("other/"))
    assert first.match(write_action()) is None
    payload_after_first = store_file(cfg).read_bytes()
    assert EVENT_EPOCH_CHANGED in event_names(first)

    assert second.match(write_action()) is None
    assert second.generation == first.generation
    changed = [event for event in second.events if event.get("event") == EVENT_EPOCH_CHANGED]
    assert len(changed) == 1
    assert changed[0]["stored_epoch"] == old_epoch
    assert changed[0]["epoch"] == second.epoch
    assert changed[0]["stored_generation"] == 1
    assert changed[0]["generation"] == 2
    assert store_file(cfg).read_bytes() == payload_after_first, "второй наблюдатель не переписывает store"
    # Повторное чтение неизменного заголовка не дублирует событие.
    assert second.match(write_action()) is None
    assert [event.get("event") for event in second.events].count(EVENT_EPOCH_CHANGED) == 1
    assert store_file(cfg).read_bytes() == payload_after_first


def test_invalid_fake_header_is_store_error_not_epoch_change(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, mode=0o700)
    book = make_book(cfg)
    assert book.choose("always", write_action(), mode_reason()) == CHOICE_ALWAYS
    assert EVENT_EPOCH_CHANGED not in event_names(book)
    before = store_file(cfg).read_bytes()
    # Валидная schema2 без обязательного enabled — не переход, а типизированная ошибка.
    fake = json.dumps({
        "schema": 2, "scope": "project", "epoch": "fake", "generation": 99,
        "entries": [], "updated_at": "2026-01-01T00:00:00Z",
    }).encode()
    store_file(cfg).write_bytes(fake)
    os.chmod(store_file(cfg), 0o600)
    assert book.match(write_action()) is None
    assert EVENT_EPOCH_CHANGED not in event_names(book)
    assert any(event.get("event") == EVENT_STORE_ERROR and event.get("error_code") == "store_malformed"
               for event in book.events)
    assert store_file(cfg).read_bytes() == fake
    assert book.generation >= 1
    store_file(cfg).write_bytes(before)
    os.chmod(store_file(cfg), 0o600)
    assert book.match(write_action()) == CHOICE_ALWAYS
