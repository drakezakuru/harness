"""Tests for CronStore and CronDeliveryDispatcher (`C2-CRON-STORE-DELIVERY`, `S138-09`)."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import threading
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from sqwidix.config import ConfigError
from sqwidix.cron_store import (
    CronDeliveryDispatcher,
    CronJob,
    CronJobNotFoundError,
    CronSecretError,
    CronStore,
    CronStoreError,
    CronSymlinkError,
)
from sqwidix.notify import TelegramNotifier


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _dyn_api_key() -> str:
    return "-".join(["sk", "test" + ("a" * 20)])


def _dyn_tg_token() -> str:
    return ":".join(["123456789", "fake_" + ("B" * 30)])


def _tg_env_lines(token: str, chat_id: str = "42") -> str:
    tok_key = "_".join(["TELEGRAM", "BOT", "TOKEN"])
    chat_key = "_".join(["TELEGRAM", "CHAT", "ID"])
    return f"{tok_key}={token}\n{chat_key}={chat_id}\n"


def test_store_layout_permissions_0700_and_atomic_json_0600(tmp_path: Path) -> None:
    old_umask = os.umask(0o000)
    try:
        store = CronStore(tmp_path / "cron_state")
        assert _mode(store.state_dir) == 0o700
        assert _mode(store.claims_dir) == 0o700
        assert _mode(store.history_dir) == 0o700
        assert _mode(store.deliveries_dir) == 0o700

        assert store.is_scheduler_enabled() is False
        assert store.set_scheduler_enabled(True) is True
        assert _mode(store.state_dir / "scheduler.json") == 0o600

        job = store.save_job({"job_id": "daily-check", "prompt": "check health", "seconds": 30, "steps": 5})
        assert job.enabled is False
        assert _mode(store.state_dir / "jobs.json") == 0o600

        claim = store.claim_occurrence("daily-check", "2026-12-14T10:00:00Z")
        assert claim.claimed is True and claim.claim_path is not None
        assert _mode(claim.claim_path) == 0o600

        store.complete_occurrence("daily-check", "2026-12-14T10:00:00Z", "completed", summary="ok", seconds=1.2, steps=2)
        assert _mode(store.history_dir / "daily-check.json") == 0o600
        assert _mode(store.history_dir / "index.json") == 0o600
    finally:
        os.umask(old_umask)


def test_default_off_flags_and_job_lifecycle_persistence(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    store = CronStore(state_dir)
    assert store.is_scheduler_enabled() is False

    saved = store.save_job(CronJob(job_id="nightly-sync", rrule="FREQ=DAILY", at="02:00"))
    assert saved.enabled is False
    assert saved.delivery == "local"

    with pytest.raises(CronJobNotFoundError):
        store.set_job_enabled("does-not-exist", True)

    store.set_scheduler_enabled(True)
    enabled_job = store.set_job_enabled("nightly-sync", True)
    assert enabled_job.enabled is True

    reloaded = CronStore(state_dir)
    assert reloaded.is_scheduler_enabled() is True
    got = reloaded.get_job("nightly-sync")
    assert got is not None and got.enabled is True
    assert [j.job_id for j in reloaded.list_jobs(enabled_only=True)] == ["nightly-sync"]

    reloaded.set_job_enabled("nightly-sync", False)
    assert reloaded.list_jobs(enabled_only=True) == []
    assert reloaded.delete_job("nightly-sync") is True
    assert reloaded.delete_job("nightly-sync") is False


def test_symlink_rejection_on_dirs_and_files(tmp_path: Path) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_dir)
    with pytest.raises(CronSymlinkError):
        CronStore(sym_root)

    # Symlink subdir before init
    s1 = tmp_path / "s1"
    s1.mkdir()
    target_sub = tmp_path / "outside"
    target_sub.mkdir()
    (s1 / "claims").symlink_to(target_sub)
    with pytest.raises(CronSymlinkError):
        CronStore(s1)

    # Symlink JSON files on read & write
    store = CronStore(tmp_path / "s2")
    decoy = tmp_path / "decoy.json"
    decoy.write_text("{}", encoding="utf-8")

    (store.state_dir / "jobs.json").symlink_to(decoy)
    with pytest.raises(CronSymlinkError):
        store.get_job("a1")
    with pytest.raises(CronSymlinkError):
        store.save_job({"job_id": "a1"})
    (store.state_dir / "jobs.json").unlink()

    (store.state_dir / "scheduler.json").symlink_to(decoy)
    with pytest.raises(CronSymlinkError):
        store.is_scheduler_enabled()
    with pytest.raises(CronSymlinkError):
        store.set_scheduler_enabled(True)
    (store.state_dir / "scheduler.json").unlink()

    (store.history_dir / "index.json").symlink_to(decoy)
    with pytest.raises(CronSymlinkError):
        store.list_history()
    with pytest.raises(CronSymlinkError):
        store.complete_occurrence("a1", "2026-12-14T10:00:00Z", "completed")
    (store.history_dir / "index.json").unlink()

    # Symlink pre-planted at claim slot
    first = store.claim_occurrence("a1", "2026-12-14T10:00:00Z")
    assert first.claim_path is not None
    first.claim_path.unlink()
    first.claim_path.symlink_to(decoy)
    with pytest.raises(CronSymlinkError):
        store.claim_occurrence("a1", "2026-12-14T10:00:00Z")


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        ".",
        "..",
        "../escape",
        "a/b",
        "a\\b",
        ".hidden",
        "-leading-dash",
        "_leading_underscore",
        "bad.ext",
        "space id",
        "a" * 65,
        "nl\n1",
    ],
)
def test_job_id_path_traversal_rejected(tmp_path: Path, bad_id: str) -> None:
    store = CronStore(tmp_path / "state")
    dispatcher = CronDeliveryDispatcher(store)
    with pytest.raises(CronStoreError):
        store.save_job({"job_id": bad_id})
    with pytest.raises(CronStoreError):
        store.get_job(bad_id)
    with pytest.raises(CronStoreError):
        store.set_job_enabled(bad_id, True)
    with pytest.raises(CronStoreError):
        store.claim_occurrence(bad_id, "2026-12-14T10:00:00Z")
    with pytest.raises(CronStoreError):
        store.complete_occurrence(bad_id, "2026-12-14T10:00:00Z", "completed")
    with pytest.raises(CronStoreError):
        store.list_history(bad_id)
    with pytest.raises(CronStoreError):
        dispatcher.dispatch(bad_id, "2026-12-14T10:00:00Z", "completed")


def test_secret_and_a20_budget_rejection_in_schedule_json(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "state")
    api_key = _dyn_api_key()
    tg_token = _dyn_tg_token()

    with pytest.raises(CronSecretError):
        store.save_job({"job_id": "j1", "prompt": f"use {api_key}"})
    with pytest.raises(CronSecretError):
        store.save_job({"job_id": "j2", "metadata": {"note": tg_token}})
    with pytest.raises(CronSecretError):
        store.save_job({"job_id": "j3", "metadata": {"password": "hunter2-value"}})

    with pytest.raises(CronStoreError, match="A20"):
        store.save_job({"job_id": "j4", "metadata": {"max_tokens": 1000}})
    with pytest.raises(CronStoreError, match="A20"):
        store.save_job({"job_id": "j5", "seconds": 0})
    with pytest.raises(CronStoreError, match="A20"):
        store.save_job({"job_id": "j6", "steps": 3, "cycles": 3})

    valid = store.save_job({"job_id": "j-ok", "cycles": 4, "seconds": 60, "telegram_key_file": "/etc/tg.env"})
    assert valid.steps == 4 and valid.seconds == 60


@pytest.mark.parametrize(
    "field",
    [
        "max_tokens", "maxTokens", "MAX-TOKENS", "max_completion_tokens",
        "maxCompletionTokens", "max_completionTokens", "max-output-tokens",
        "providerMaxOutputTokens", "tokenBudget", "MAX_KB",
    ],
)
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested-list"])
def test_a20_budget_aliases_and_explicit_null_are_rejected(
    tmp_path: Path, field: str, nested: bool
) -> None:
    store = CronStore(tmp_path / "state")
    job: dict[str, Any] = {"job_id": "null-budget"}
    if nested:
        job["metadata"] = {"echo": [{"deeper": {field: None}}]}
    else:
        job[field] = None
    with pytest.raises(CronStoreError, match="A20"):
        store.save_job(job)
    assert store.get_job("null-budget") is None


def test_sensitive_credential_null_handling_remains_separate(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "state")
    saved = store.save_job({
        "job_id": "credential-placeholders",
        "metadata": {"password": None, "api_key": "", "token": None},
    })
    assert saved.metadata == {"password": None, "api_key": "", "token": None}
    empty_token = store.save_job({"job_id": "empty-token", "metadata": {"token": ""}})
    assert empty_token.metadata == {"token": ""}
    with pytest.raises(CronSecretError):
        store.save_job({"job_id": "credential-value", "metadata": {"token": "synthetic-value"}})
    with pytest.raises(CronStoreError, match="A20"):
        store.save_job({"job_id": "null-token-budget", "metadata": {"tokens": None}})


def test_at_most_once_claim_and_multithreaded_race_single_winner(tmp_path: Path) -> None:
    state_dir = tmp_path / "race"
    CronStore(state_dir)

    num_threads = 8
    barrier = threading.Barrier(num_threads)
    results: list[bool] = []
    reasons: list[str] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        local_store = CronStore(state_dir)
        barrier.wait(timeout=5.0)
        res = local_store.claim_occurrence("job-race", "2026-12-14T10:00:00Z", worker_id=f"w-{idx}")
        with lock:
            results.append(res.claimed)
            reasons.append(res.reason)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == num_threads
    assert sum(1 for ok in results if ok) == 1
    assert reasons.count("claimed") == 1
    assert reasons.count("already_claimed") == num_threads - 1

    # Equivalent UTC offset representation maps to the exact same slot and is rejected.
    store = CronStore(state_dir)
    dup = store.claim_occurrence("job-race", "2026-12-14T12:00:00+02:00")
    assert dup.claimed is False and dup.reason == "already_claimed"

    # Naive datetimes are rejected.
    with pytest.raises(CronStoreError):
        store.claim_occurrence("job-race", dt.datetime(2026, 12, 14, 10, 0, 0))


def test_claim_respect_enabled_and_bounded_history_with_redaction(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "hist", max_history=4)
    store.save_job({"job_id": "j1", "enabled": False})

    r1 = store.claim_occurrence("j1", "2026-12-14T08:00:00Z", respect_enabled=True)
    assert r1.claimed is False and r1.reason == "scheduler_disabled"

    store.set_scheduler_enabled(True)
    r2 = store.claim_occurrence("j1", "2026-12-14T08:00:00Z", respect_enabled=True)
    assert r2.claimed is False and r2.reason == "job_disabled"

    store.complete_occurrence("j1", "2026-12-14T08:00:00Z", "skipped_disabled", summary="disabled")
    # Skipped occurrence does not consume the claim lock if enabled later.
    store.set_job_enabled("j1", True)
    r3 = store.claim_occurrence("j1", "2026-12-14T08:00:00Z", respect_enabled=True)
    assert r3.claimed is True

    secret = _dyn_api_key()
    for hour in range(9, 14):
        ts = f"2026-12-14T{hour:02d}:00:00Z"
        status = "failed" if hour == 11 else "completed"
        store.complete_occurrence(
            "j1",
            ts,
            status,
            summary=f"run {hour} key={secret}",
            error=f"err {secret}" if status == "failed" else None,
            seconds=1.5,
            steps=3,
        )

    entries = store.list_history("j1")
    assert len(entries) == 4
    assert [e.scheduled_at_utc for e in entries] == [
        "2026-12-14T13:00:00Z",
        "2026-12-14T12:00:00Z",
        "2026-12-14T11:00:00Z",
        "2026-12-14T10:00:00Z",
    ]
    assert all(secret not in e.summary for e in entries)
    assert entries[2].error is not None and secret not in entries[2].error
    assert len(store.list_history(limit=2)) == 2


def test_local_delivery_writes_0600_receipt_without_secrets_and_calls_handler(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "state")
    store.save_job({"job_id": "report", "delivery": "local"})

    received: list[dict[str, Any]] = []
    dispatcher = CronDeliveryDispatcher(store, local_handler=received.append)
    secret = _dyn_api_key()

    res = dispatcher.dispatch(
        "report",
        "2026-12-14T10:00:00Z",
        "completed",
        summary=f"done with {secret}",
        seconds=4.5,
        steps=7,
    )
    assert res.ok is True
    assert res.channel == "local"
    assert res.receipt_path is not None and _mode(res.receipt_path) == 0o600

    disk_payload = json.loads(res.receipt_path.read_text(encoding="utf-8"))
    assert set(disk_payload.keys()) == {"job_id", "scheduled_at", "status", "summary", "seconds", "steps"}
    assert disk_payload["job_id"] == "report"
    assert disk_payload["scheduled_at"] == "2026-12-14T10:00:00Z"
    assert disk_payload["status"] == "completed"
    assert disk_payload["seconds"] == 4.5
    assert disk_payload["steps"] == 7
    assert secret not in disk_payload["summary"]
    assert received == [disk_payload]

    # Symlink receipt target is rejected
    decoy = tmp_path / "decoy.json"
    decoy.write_text("{}", encoding="utf-8")
    res.receipt_path.unlink()
    res.receipt_path.symlink_to(decoy)
    with pytest.raises(CronSymlinkError):
        dispatcher.dispatch("report", "2026-12-14T10:00:00Z", "completed", summary="x")


def test_telegram_delivery_key_perms_mock_and_failure_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = CronStore(tmp_path / "state")
    token = _dyn_tg_token()
    key_file = tmp_path / "tg.env"
    key_file.write_text(_tg_env_lines(token), encoding="utf-8")
    os.chmod(key_file, 0o644)

    with pytest.raises(ConfigError, match="600"):
        CronDeliveryDispatcher(store, telegram_key_file=key_file)

    sym_key = tmp_path / "tg_sym.env"
    sym_key.symlink_to(key_file)
    with pytest.raises(CronSymlinkError):
        CronDeliveryDispatcher(store, telegram_key_file=sym_key)

    os.chmod(key_file, 0o600)

    # Mock urlopen failure: must not raise and must never leak token
    def fail_urlopen(req: Any, timeout: float = 10.0) -> Any:
        raise urllib.error.URLError(f"network error for bot{token}")

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)
    dispatcher = CronDeliveryDispatcher(store, telegram_key_file=key_file)
    res_fail = dispatcher.dispatch(
        "tg-job",
        "2026-12-14T10:00:00Z",
        "failed",
        summary=f"boom {token}",
        seconds=2.0,
        steps=1,
        channel="telegram",
    )
    assert res_fail.ok is False
    assert res_fail.channel == "telegram"
    assert res_fail.error is not None and token not in res_fail.error

    # Custom Notifier raising an exception with token must not escape or leak token
    class ExplodingNotifier:
        def send(self, text: str) -> bool:
            raise RuntimeError(f"transport failed https://api.telegram.org/bot{token}/sendMessage")

    exploding_disp = CronDeliveryDispatcher(store, notifier=ExplodingNotifier())
    res_exc = exploding_disp.dispatch(
        "tg-job",
        "2026-12-14T10:00:00Z",
        "completed",
        summary="ok",
        channel="telegram",
    )
    assert res_exc.ok is False
    assert res_exc.error is not None and token not in res_exc.error

    # Successful delivery via injected Notifier + "both" channel
    sent_texts: list[str] = []

    class OkNotifier:
        def send(self, text: str) -> bool:
            sent_texts.append(text)
            return True

    ok_disp = CronDeliveryDispatcher(store, notifier=OkNotifier())
    res_both = ok_disp.dispatch(
        "tg-job",
        "2026-12-14T10:00:00Z",
        "completed",
        summary="all good",
        seconds=3.0,
        steps=4,
        channel="both",
    )
    assert res_both.ok is True
    assert res_both.channel == "both"
    assert res_both.receipt_path is not None and res_both.receipt_path.is_file()
    assert len(sent_texts) == 1 and "tg-job" in sent_texts[0] and "all good" in sent_texts[0]
    assert isinstance(TelegramNotifier(str(key_file)), TelegramNotifier)
