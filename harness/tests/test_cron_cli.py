# SPDX-License-Identifier: MIT
"""Integration & CLI tests for cron_runner and `sqwidix cron` (`I1-CRON-CLI`, `S138-09`)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from sqwidix.cli import main
from sqwidix.cli_parser import _build_parser
from sqwidix.cron_runner import run_cron_tick
from sqwidix.cron_schedule import CronValidationError
from sqwidix.cron_store import CronDeliveryDispatcher, CronStore


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _dyn_api_key() -> str:
    return "-".join(["sk", "test" + ("a" * 20)])


def _run_cli(argv: list[str], *, environ: dict[str, str] | None = None) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    rc = main(argv, stdout=out, stderr=err, environ=environ)
    return rc, out.getvalue(), err.getvalue()


def test_tick_respects_default_off_scheduler_and_job_flags(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "cron")
    store.save_job(
        {
            "job_id": "daily-ok",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "seconds": 30,
            "steps": 4,
        }
    )
    store.save_job(
        {
            "job_id": "daily-off",
            "enabled": False,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "steps": 2,
        }
    )

    calls: list[tuple[str, datetime]] = []

    def runner(job: dict[str, Any], scheduled_at: datetime) -> tuple[bool, str]:
        calls.append((job["job_id"], scheduled_at))
        return True, "ran"

    # Global scheduler is disabled by default -> nothing runs.
    report_off = run_cron_tick(store, now_utc=_utc(2026, 12, 14, 9, 0, 15), task_runner=runner)
    assert report_off.scheduler_enabled is False
    assert report_off.executed == ()
    assert calls == []
    assert store.list_history() == []

    # respect_scheduler_flag=False runs enabled jobs only, skipping disabled ones.
    report_forced = run_cron_tick(
        store,
        now_utc=_utc(2026, 12, 14, 9, 0, 15),
        task_runner=runner,
        respect_scheduler_flag=False,
    )
    assert report_forced.scheduler_enabled is False
    assert len(report_forced.executed) == 1
    assert report_forced.executed[0].job_id == "daily-ok"
    assert report_forced.executed[0].status == "completed"
    assert report_forced.skipped_disabled == ("daily-off",)
    assert calls == [("daily-ok", _utc(2026, 12, 14, 9, 0))]


def test_tick_catch_up_claim_dedup_and_delivery_channels(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "cron")
    store.set_scheduler_enabled(True)
    store.save_job(
        {
            "job_id": "catchup-all",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "09:00",
            "catch_up": "all",
            "delivery": "both",
            "seconds": 25,
            "steps": 3,
            "prompt": "sync status",
        }
    )
    # Seed prior history: skipped_disabled should be ignored; completed@Dec10 is baseline.
    store.complete_occurrence("catchup-all", "2026-12-10T09:00:00Z", "completed", summary="seed")
    store.complete_occurrence("catchup-all", "2026-12-11T09:00:00Z", "skipped_disabled", summary="skip")

    # Pre-claim Dec 12 so only Dec 11 and Dec 13 run.
    pre_claim = store.claim_occurrence("catchup-all", "2026-12-12T09:00:00Z", worker_id="other")
    assert pre_claim.claimed is True

    tg_messages: list[str] = []
    local_events: list[dict[str, Any]] = []

    class FakeNotifier:
        def send(self, text: str) -> bool:
            tg_messages.append(text)
            return True

    dispatcher = CronDeliveryDispatcher(
        store,
        notifier=FakeNotifier(),
        local_handler=local_events.append,
    )

    seen: list[datetime] = []

    def runner(job: dict[str, Any], scheduled_at: datetime) -> tuple[bool, str]:
        seen.append(scheduled_at)
        if scheduled_at == _utc(2026, 12, 13, 9, 0):
            return False, "check failed"
        return True, f"ok {job['job_id']}"

    report = run_cron_tick(
        store,
        now_utc=_utc(2026, 12, 13, 10, 0),
        dispatcher=dispatcher,
        task_runner=runner,
    )
    assert report.scheduler_enabled is True
    assert seen == [_utc(2026, 12, 11, 9, 0), _utc(2026, 12, 13, 9, 0)]
    assert [(item.scheduled_at_utc, item.status) for item in report.executed] == [
        ("2026-12-11T09:00:00Z", "completed"),
        ("2026-12-13T09:00:00Z", "failed"),
    ]
    assert all(item.delivery_ok is True and item.delivery_channel == "both" for item in report.executed)
    assert all(item.seconds == 25 and item.steps == 3 for item in report.executed)
    assert ("catchup-all", "2026-12-12T09:00:00Z") in report.skipped_claimed
    assert len(local_events) == 2
    assert len(tg_messages) == 2

    # Second tick at same now_utc produces zero duplicate executions.
    report_again = run_cron_tick(
        store,
        now_utc=_utc(2026, 12, 13, 10, 0),
        dispatcher=dispatcher,
        task_runner=runner,
    )
    assert report_again.executed == ()
    assert len(seen) == 2


def test_tick_without_task_runner_delivers_receipt_and_handles_runner_exceptions(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "cron")
    store.set_scheduler_enabled(True)
    store.save_job(
        {
            "job_id": "notify-only",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "08:00",
            "steps": 1,
            "prompt": "morning digest",
        }
    )

    report = run_cron_tick(store, now_utc=_utc(2026, 12, 14, 8, 0, 20))
    assert len(report.executed) == 1
    occ = report.executed[0]
    assert occ.status == "completed"
    assert occ.summary == "morning digest"
    assert occ.receipt_path is not None and Path(occ.receipt_path).is_file()

    # Runner exception with secret in message is redacted and recorded as failed.
    secret = _dyn_api_key()
    store.save_job(
        {
            "job_id": "boom-job",
            "enabled": True,
            "rrule": "FREQ=DAILY",
            "timezone": "UTC",
            "at": "08:00",
            "seconds": 10,
        }
    )

    def crashing_runner(_job: dict[str, Any], _ts: datetime) -> tuple[bool, str]:
        raise RuntimeError(f"failed with {secret}")

    err_report = run_cron_tick(store, now_utc=_utc(2026, 12, 14, 8, 0, 20), task_runner=crashing_runner)
    assert len(err_report.executed) == 1
    failed = err_report.executed[0]
    assert failed.job_id == "boom-job"
    assert failed.status == "failed"
    assert failed.error is not None and secret not in failed.error
    history = store.list_history("boom-job")
    assert len(history) == 1 and history[0].status == "failed"
    assert history[0].error is not None and secret not in history[0].error


def test_tick_invalid_persisted_job_fails_closed_and_naive_now_rejected(tmp_path: Path) -> None:
    store = CronStore(tmp_path / "cron")
    store.set_scheduler_enabled(True)
    # Saved directly without A20 budget -> parse_cron_spec rejects inside tick.
    store.save_job({"job_id": "no-budget", "enabled": True, "rrule": "FREQ=DAILY", "timezone": "UTC"})

    with pytest.raises(CronValidationError):
        run_cron_tick(store, now_utc=datetime(2026, 12, 14, 9, 0))

    report = run_cron_tick(store, now_utc=_utc(2026, 12, 14, 9, 0, 5))
    assert report.executed == ()
    assert len(report.errors) == 1
    assert report.errors[0]["job_id"] == "no-budget"
    assert "budget.required" in report.errors[0]["error"]


def test_cli_cron_lifecycle_status_add_list_enable_tick_history(tmp_path: Path) -> None:
    state_dir = tmp_path / "cron_cli"

    # status: off by default, 0 jobs
    rc, out, err = _run_cli(["cron", "status", "--state-dir", str(state_dir), "--json"])
    assert rc == 0, err
    status_data = json.loads(out)
    assert status_data["scheduler_enabled"] is False
    assert status_data["jobs_count"] == 0

    # add: off by default without --enabled
    rc, out, err = _run_cli(
        [
            "cron", "add", "kyiv-daily",
            "--rrule", "freq=weekly;byday=mo,fr",
            "--tz", "Europe/Kyiv",
            "--at", "09:00",
            "--seconds", "45",
            "--steps", "5",
            "--catch-up", "latest",
            "--delivery", "local",
            "--prompt", "check repo",
            "--state-dir", str(state_dir),
            "--json",
        ]
    )
    assert rc == 0, err
    added = json.loads(out)
    assert added["ok"] is True
    assert added["job"]["enabled"] is False
    assert added["job"]["rrule"] == "FREQ=WEEKLY;BYDAY=MO,FR"
    assert added["job"]["timezone"] == "Europe/Kyiv"
    assert added["job"]["seconds"] == 45
    assert added["job"]["steps"] == 5

    # tick before enabling scheduler/job executes nothing
    # 2026-12-14 is Monday; Europe/Kyiv is +02:00 in winter -> 09:00 local == 07:00Z.
    rc, out, err = _run_cli(
        ["cron", "tick", "--now", "2026-12-14T07:00:15Z", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0, err
    t0 = json.loads(out)
    assert t0["scheduler_enabled"] is False
    assert t0["executed"] == []

    # enable scheduler, list, enable job
    rc, out, err = _run_cli(["cron", "enable-scheduler", "--state-dir", str(state_dir), "--json"])
    assert rc == 0 and json.loads(out)["scheduler_enabled"] is True

    rc, out, err = _run_cli(["cron", "list", "--state-dir", str(state_dir), "--json"])
    assert rc == 0
    listed = json.loads(out)
    assert listed["count"] == 1
    assert listed["jobs"][0]["job_id"] == "kyiv-daily"

    rc, out, err = _run_cli(["cron", "enable", "kyiv-daily", "--state-dir", str(state_dir), "--json"])
    assert rc == 0 and json.loads(out)["job"]["enabled"] is True

    # tick executes due occurrence once
    rc, out, err = _run_cli(
        ["cron", "tick", "--now", "2026-12-14T07:00:15Z", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0, err
    t1 = json.loads(out)
    assert t1["scheduler_enabled"] is True
    assert len(t1["executed"]) == 1
    assert t1["executed"][0]["job_id"] == "kyiv-daily"
    assert t1["executed"][0]["scheduled_at_utc"] == "2026-12-14T07:00:00Z"
    assert Path(t1["executed"][0]["receipt_path"]).is_file()

    # second tick at same timestamp must not duplicate
    rc, out, err = _run_cli(
        ["cron", "tick", "--now", "2026-12-14T07:00:30Z", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0
    assert json.loads(out)["executed"] == []

    # history shows the single run
    rc, out, err = _run_cli(
        ["cron", "history", "kyiv-daily", "--limit", "5", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0
    hist = json.loads(out)
    assert hist["count"] == 1
    assert hist["entries"][0]["job_id"] == "kyiv-daily"
    assert hist["entries"][0]["status"] == "completed"

    # disable job & disable scheduler
    rc, out, _ = _run_cli(["cron", "disable", "kyiv-daily", "--state-dir", str(state_dir), "--json"])
    assert rc == 0 and json.loads(out)["job"]["enabled"] is False
    rc, out, _ = _run_cli(["cron", "disable-scheduler", "--state-dir", str(state_dir), "--json"])
    assert rc == 0 and json.loads(out)["scheduler_enabled"] is False


def test_cli_cron_tick_recovers_dead_owner_claim_once_and_preserves_others(tmp_path: Path) -> None:
    state_dir = tmp_path / "cron_recovery"
    store = CronStore(state_dir)
    store.set_scheduler_enabled(True)
    slot = "2026-12-14T09:00:00Z"
    for job_id in ("dead-owner", "alive-owner", "completed-job"):
        store.save_job(
            {
                "job_id": job_id,
                "enabled": True,
                "rrule": "FREQ=DAILY",
                "timezone": "UTC",
                "at": "09:00",
                "seconds": 20,
                "steps": 2,
            }
        )

    # Seed one orphaned running claim with a dead owner, one live-owner claim,
    # and one already-completed claim.
    dead_claim = store.claim_occurrence("dead-owner", slot)
    assert dead_claim.claimed is True and dead_claim.claim_path is not None
    dead_payload = json.loads(dead_claim.claim_path.read_text(encoding="utf-8"))
    dead_payload["owner_pid"] = 999_999_999
    dead_payload["owner_started_at"] = 12345
    dead_claim.claim_path.write_text(json.dumps(dead_payload), encoding="utf-8")

    alive_claim = store.claim_occurrence("alive-owner", slot)
    assert alive_claim.claimed is True and alive_claim.execution_id is not None

    completed_claim = store.claim_occurrence("completed-job", slot)
    assert completed_claim.claimed is True and completed_claim.execution_id is not None
    store.complete_occurrence(
        "completed-job",
        slot,
        "completed",
        summary="done",
        execution_id=completed_claim.execution_id,
    )

    rc, out, err = _run_cli(
        ["cron", "tick", "--now", "2026-12-14T09:00:15Z", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0, err
    first = json.loads(out)
    assert first["scheduler_enabled"] is True
    assert len(first["recovered"]) == 1
    assert first["recovered"][0]["job_id"] == "dead-owner"
    assert first["recovered"][0]["scheduled_at_utc"] == slot
    assert first["recovered"][0]["status"] == "recovered"
    assert first["recovered"][0]["error"] == "interrupted_recovered"
    assert first["executed"] == []
    assert first["errors"] == []

    dead_after = store.read_claim("dead-owner", slot)
    assert dead_after is not None
    assert dead_after["status"] == "recovered"
    assert dead_after["execution_id"] is None
    assert dead_after["executionId"] is None
    alive_after = store.read_claim("alive-owner", slot)
    assert alive_after is not None
    assert alive_after["status"] == "running"
    assert alive_after["execution_id"] == alive_claim.execution_id
    completed_after = store.read_claim("completed-job", slot)
    assert completed_after is not None
    assert completed_after["status"] == "completed"
    assert completed_after["execution_id"] == completed_claim.execution_id
    assert [(entry.scheduled_at_utc, entry.status) for entry in store.list_history("dead-owner")] == [
        (slot, "recovered")
    ]
    assert store.list_history("alive-owner") == []
    assert [
        (entry.scheduled_at_utc, entry.status) for entry in store.list_history("completed-job")
    ] == [(slot, "completed")]

    # Second tick is idempotent: no duplicate recovery, no execution, claims untouched.
    rc, out, err = _run_cli(
        ["cron", "tick", "--now", "2026-12-14T09:00:30Z", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0, err
    second = json.loads(out)
    assert second["recovered"] == []
    assert second["executed"] == []
    assert second["errors"] == []
    dead_second = store.read_claim("dead-owner", slot)
    assert dead_second is not None and dead_second["status"] == "recovered"
    alive_second = store.read_claim("alive-owner", slot)
    assert alive_second is not None and alive_second["status"] == "running"
    completed_second = store.read_claim("completed-job", slot)
    assert completed_second is not None and completed_second["status"] == "completed"
    assert [(entry.scheduled_at_utc, entry.status) for entry in store.list_history("dead-owner")] == [
        (slot, "recovered")
    ]


def test_cli_cron_tick_scheduler_disabled_recovers_dead_owner_claim_once_and_preserves_others(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "cron_disabled_recovery"
    store = CronStore(state_dir)
    assert store.is_scheduler_enabled() is False
    slot = "2026-12-14T09:00:00Z"
    for job_id in ("dead-owner", "alive-owner", "completed-job"):
        store.save_job(
            {
                "job_id": job_id,
                "enabled": True,
                "rrule": "FREQ=DAILY",
                "timezone": "UTC",
                "at": "09:00",
                "seconds": 20,
                "steps": 2,
            }
        )

    # Seed one orphaned running claim with a dead owner, one live-owner claim,
    # and one already-completed claim while the scheduler flag stays disabled.
    dead_claim = store.claim_occurrence("dead-owner", slot)
    assert dead_claim.claimed is True and dead_claim.claim_path is not None
    dead_payload = json.loads(dead_claim.claim_path.read_text(encoding="utf-8"))
    dead_payload["owner_pid"] = 999_999_999
    dead_payload["owner_started_at"] = 12345
    dead_claim.claim_path.write_text(json.dumps(dead_payload), encoding="utf-8")

    alive_claim = store.claim_occurrence("alive-owner", slot)
    assert alive_claim.claimed is True and alive_claim.execution_id is not None

    completed_claim = store.claim_occurrence("completed-job", slot)
    assert completed_claim.claimed is True and completed_claim.execution_id is not None
    store.complete_occurrence(
        "completed-job",
        slot,
        "completed",
        summary="done",
        execution_id=completed_claim.execution_id,
    )

    # Control: library default tick (run_startup_recovery=False) with the scheduler
    # disabled must NOT recover the orphaned claim or execute anything.
    default_report = run_cron_tick(store, now_utc=_utc(2026, 12, 14, 9, 0, 15))
    assert default_report.scheduler_enabled is False
    assert default_report.recovered == ()
    assert default_report.executed == ()
    dead_untouched = store.read_claim("dead-owner", slot)
    assert dead_untouched is not None and dead_untouched["status"] == "running"
    assert store.list_history("dead-owner") == []

    # CLI tick explicitly enables startup recovery. Even with scheduler_enabled=False it
    # recovers exactly one orphaned dead-owner claim and runs no due jobs.
    rc, out, err = _run_cli(
        ["cron", "tick", "--now", "2026-12-14T09:00:15Z", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0, err
    first = json.loads(out)
    assert first["scheduler_enabled"] is False
    assert len(first["recovered"]) == 1
    assert first["recovered"][0]["job_id"] == "dead-owner"
    assert first["recovered"][0]["scheduled_at_utc"] == slot
    assert first["recovered"][0]["status"] == "recovered"
    assert first["recovered"][0]["error"] == "interrupted_recovered"
    assert first["executed"] == []
    assert first["errors"] == []
    assert store.is_scheduler_enabled() is False

    dead_after = store.read_claim("dead-owner", slot)
    assert dead_after is not None
    assert dead_after["status"] == "recovered"
    assert dead_after["execution_id"] is None
    assert dead_after["executionId"] is None
    alive_after = store.read_claim("alive-owner", slot)
    assert alive_after is not None
    assert alive_after["status"] == "running"
    assert alive_after["execution_id"] == alive_claim.execution_id
    completed_after = store.read_claim("completed-job", slot)
    assert completed_after is not None
    assert completed_after["status"] == "completed"
    assert completed_after["execution_id"] == completed_claim.execution_id
    assert [(entry.scheduled_at_utc, entry.status) for entry in store.list_history("dead-owner")] == [
        (slot, "recovered")
    ]
    assert store.list_history("alive-owner") == []
    assert [
        (entry.scheduled_at_utc, entry.status) for entry in store.list_history("completed-job")
    ] == [(slot, "completed")]

    # Second tick is idempotent: no duplicate recovery/history, no execution, claims untouched.
    rc, out, err = _run_cli(
        ["cron", "tick", "--now", "2026-12-14T09:00:30Z", "--state-dir", str(state_dir), "--json"]
    )
    assert rc == 0, err
    second = json.loads(out)
    assert second["scheduler_enabled"] is False
    assert second["recovered"] == []
    assert second["executed"] == []
    assert second["errors"] == []
    dead_second = store.read_claim("dead-owner", slot)
    assert dead_second is not None and dead_second["status"] == "recovered"
    alive_second = store.read_claim("alive-owner", slot)
    assert alive_second is not None and alive_second["status"] == "running"
    completed_second = store.read_claim("completed-job", slot)
    assert completed_second is not None and completed_second["status"] == "completed"
    assert [(entry.scheduled_at_utc, entry.status) for entry in store.list_history("dead-owner")] == [
        (slot, "recovered")
    ]


def test_cli_cron_env_state_dir_and_validation_rejections(tmp_path: Path) -> None:
    env_dir = tmp_path / "env_cron"
    env = {"SQWIDIX_CRON_DIR": str(env_dir)}

    rc, out, err = _run_cli(["cron", "status", "--json"], environ=env)
    assert rc == 0, err
    data = json.loads(out)
    assert data["state_dir"] == str(env_dir)
    assert data["scheduler_enabled"] is False

    # Missing A20 budget rejected
    rc, out, _ = _run_cli(
        ["cron", "add", "no-budget", "--rrule", "FREQ=DAILY", "--tz", "UTC", "--json"],
        environ=env,
    )
    assert rc == 2
    assert "budget.required" in json.loads(out)["issues"]

    # Invalid budget value rejected
    rc, out, _ = _run_cli(
        ["cron", "add", "zero-sec", "--rrule", "FREQ=DAILY", "--tz", "UTC", "--seconds", "0", "--json"],
        environ=env,
    )
    assert rc == 2
    assert "budget.positive-integers" in json.loads(out)["issues"]

    # Secret in prompt rejected
    rc, out, _ = _run_cli(
        [
            "cron", "add", "leak-job",
            "--rrule", "FREQ=DAILY",
            "--tz", "UTC",
            "--steps", "1",
            "--prompt", f"token {_dyn_api_key()}",
            "--json",
        ],
        environ=env,
    )
    assert rc == 2
    assert json.loads(out)["ok"] is False

    # Unknown job_id on enable
    rc, out, _ = _run_cli(["cron", "enable", "missing-job", "--json"], environ=env)
    assert rc == 2
    assert json.loads(out)["ok"] is False

    # Naive --now on tick rejected
    rc, out, _ = _run_cli(["cron", "tick", "--now", "2026-12-14T09:00:00", "--json"], environ=env)
    assert rc == 2
    assert json.loads(out)["ok"] is False


def test_cli_cron_validate_offline_drafts(tmp_path: Path) -> None:
    isolated_state = tmp_path / "should_not_exist"
    env = {"SQWIDIX_CRON_DIR": str(isolated_state)}

    valid_draft = json.dumps(
        {
            "rrule": "FREQ=DAILY",
            "tzid": "America/New_York",
            "at": "09:30",
            "budget": {"seconds": 60, "steps": 4},
            "catch_up": "none",
            "delivery": "local",
        }
    )
    rc, out, err = _run_cli(["cron", "validate", "--json-input", valid_draft, "--json"], environ=env)
    assert rc == 0, err
    res = json.loads(out)
    assert res["ok"] is True and res["valid"] is True
    assert res["spec"]["enabled"] is False
    # Offline validate must not touch/create state dir.
    assert not isolated_state.exists()

    draft_file = tmp_path / "draft.json"
    draft_file.write_text(valid_draft, encoding="utf-8")
    rc, out, err = _run_cli(["cron", "validate", "--file", str(draft_file), "--json"], environ=env)
    assert rc == 0, err
    assert json.loads(out)["valid"] is True

    # Symlink file rejected
    sym_file = tmp_path / "draft_sym.json"
    sym_file.symlink_to(draft_file)
    rc, out, _ = _run_cli(["cron", "validate", "--file", str(sym_file), "--json"], environ=env)
    assert rc == 2
    assert json.loads(out)["valid"] is False

    # Duplicate JSON keys rejected
    dup_json = '{"rrule":"FREQ=DAILY","rrule":"FREQ=WEEKLY","tzid":"UTC","budget":{"steps":1}}'
    rc, out, _ = _run_cli(["cron", "validate", "--json-input", dup_json, "--json"], environ=env)
    assert rc == 2
    assert json.loads(out)["issues"] == ["json.duplicate-key"]

    # A20 token budget rejected
    tok_json = '{"rrule":"FREQ=DAILY","tzid":"UTC","budget":{"max_tokens":1000}}'
    rc, out, _ = _run_cli(["cron", "validate", "--json-input", tok_json, "--json"], environ=env)
    assert rc == 2
    assert json.loads(out)["issues"] == ["budget.unknown-limit"]

    # Invalid IANA tzid & unsupported rrule rejected
    bad_spec = '{"rrule":"FREQ=MONTHLY","tzid":"posix/UTC","budget":{"steps":1}}'
    rc, out, _ = _run_cli(["cron", "validate", "--json-input", bad_spec, "--json"], environ=env)
    assert rc == 2
    assert set(json.loads(out)["issues"]) == {"rrule.unsupported", "tzid.unknown"}


def test_cron_registered_via_plugin_without_polluting_core_parser() -> None:
    parser = _build_parser()
    assert "cron" in getattr(parser, "_cli_plugins", {})
