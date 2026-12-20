"""Thin per-run runtime wiring coordinator for v0.1.5.0/v0.1.5.1 clean-room helpers.

Provides a single lightweight facade called from `loop.py`, `children.py`, and
`cli_extras.py` so monolith files stay lean while every helper is actually wired
into the live lifecycle:
- secret scrubbing on events, summaries, JSONL, and exceptions (`secret_bridge`)
- `view.json` (`0600`) swarm status snapshots (`swarm_runtime`)
- open-item-preserving TODO merges (`todo_merge`)
- promised-next-step stall detection (`promise_guard`)
- A20 temporal awareness & remaining-time forwarding (`temporal`)
- idempotent `(parent_id, spawn_key)` & cancel-tree (`spawn_idempotency`)
- finish marker & orphaned group reaping (`proc_reaper`)
- durable `0600` delivery ledger with ACK & `recovered` (`delivery_ledger`)
- unchanged verification skip cache (`unchanged_skip`)
- metadata-only `0600` trace capture (`trace_capture`)
- failure fingerprinting & dedup (`failure_intake`)
- bugfix spec trio (`bugfix_spec`) & path-scoped steering (`scoped_steering`)
- hook content-hash trust & `updatedInput` revalidation (`hook_trust`)
- work profiles (`work_profiles`), background read-only Reviewer (`delta_review`)
- zone merge gates (`zone_merge`), editable plan gate (`plan_gate`)
- mid-flight steering (`midflight_steer`), worktree gate (`worktree_gate`)
- plugin fallback / `--standalone` (`plugin_fallback`), manifest lock (`manifest_lock`)

Pure Python standard library only.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .bugfix_spec import BugfixSpec, build_bugfix_spec
from .delta_review import DeltaReviewTracker, build_reviewer_context, classify_failure
from .delivery_ledger import DeliveryLedger
from .failure_intake import FailureDeduplicator, FailureRecord
from .hook_trust import InputValidationResult, is_hook_trusted, revalidate_updated_input
from .manifest_lock import update_manifest_atomic
from .midflight_steer import MidFlightSteerQueue, PartialResult, SteeringNote
from .plan_gate import EditablePlanGate
from .plugin_fallback import PluginLoadReport, load_plugins_safe
from .proc_reaper import reap_process_group, write_finish_marker
from .promise_guard import PromiseVerdict, detect_unfulfilled_promise
from .scoped_steering import ScopedRule, match_steering_rules, render_scoped_rules
from .secret_bridge import (
    scrub_event_payload,
    scrub_exception_message,
    scrub_jsonl_record,
    scrub_summary,
    scrub_text_safe,
)
from .secret_manager import SecretManager
from .spawn_idempotency import SpawnNode, SpawnRegistry
from .swarm_runtime import BoardPost, MemberState, StallAlert, SwarmRuntime
from .temporal import TemporalContext, build_temporal_context, remaining_time_for_subagent
from .todo_merge import merge_todos
from .trace_capture import TraceCapture
from .unchanged_skip import UnchangedCache
from .work_profiles import WorkProfile, resolve_work_profile
from .worktree_gate import GateStepResult, build_step_commit_argv, evaluate_worktree_gate
from .zone_merge import check_merge_gates, validate_owned_paths_fail_closed


class RuntimeContext:
    """Holds per-run instances of the wired clean-room helpers."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        secret_manager: SecretManager | None = None,
        work_profile_id: str | None = None,
        task_deadline_ts: float | None = None,
        standalone: bool = False,
        stuck_threshold_s: float = 600.0,
    ) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self.secret_manager = secret_manager
        self.work_profile: WorkProfile = resolve_work_profile(work_profile_id)
        self.task_deadline_ts = task_deadline_ts
        self.standalone = bool(standalone)

        view_path = (self.state_dir / "swarm" / "view.json") if self.state_dir is not None else None
        ledger_path = (self.state_dir / "swarm" / "delivery_ledger.jsonl") if self.state_dir is not None else None
        trace_path = (self.state_dir / "traces" / "trace.jsonl") if self.state_dir is not None else None

        self.swarm = SwarmRuntime(view_path=view_path, stuck_threshold_s=stuck_threshold_s)
        self.spawns = SpawnRegistry()
        self.delivery_ledger = DeliveryLedger(ledger_path) if ledger_path is not None else None
        self.trace_capture = TraceCapture(trace_path) if trace_path is not None else None
        self.unchanged_cache = UnchangedCache()
        self.failures = FailureDeduplicator()
        self.reviewer = DeltaReviewTracker()
        self.steering = MidFlightSteerQueue()
        self.plan_gate: EditablePlanGate | None = None
        self.bugfix_spec: BugfixSpec | None = None
        self._last_message_ts: float | None = None
        self._enqueued_ts: float | None = None

    # --- Secret scrubbing boundaries ---------------------------------------

    def scrub_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return scrub_event_payload(self.secret_manager, payload)

    def scrub_record(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return scrub_jsonl_record(self.secret_manager, record)

    def scrub_summary_map(self, summary: Mapping[str, Any]) -> dict[str, Any]:
        return scrub_summary(self.secret_manager, summary)

    def scrub_text(self, text: str) -> str:
        return scrub_text_safe(self.secret_manager, text)

    def scrub_exc(self, exc: BaseException) -> str:
        return scrub_exception_message(self.secret_manager, exc)

    # --- TODO merge & promise guard ----------------------------------------

    @staticmethod
    def merge_todo_items(
        existing: Sequence[Mapping[str, Any]],
        incoming: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        return merge_todos(existing, incoming)

    @staticmethod
    def check_promise_stall(
        reply_text: str,
        *,
        had_tool_call_in_turn: bool,
        emitted_next_action: bool,
    ) -> PromiseVerdict:
        return detect_unfulfilled_promise(
            reply_text,
            had_tool_call_in_turn=had_tool_call_in_turn,
            emitted_next_action=emitted_next_action,
        )

    # --- Temporal awareness (A20) ------------------------------------------

    def mark_message_ts(self, ts: float | None = None) -> None:
        self._last_message_ts = time.time() if ts is None else ts

    def mark_enqueued_ts(self, ts: float | None = None) -> None:
        self._enqueued_ts = time.time() if ts is None else ts

    def temporal_context(
        self,
        *,
        now_ts: float | None = None,
        steps_used: int | None = None,
        max_steps: int | None = None,
    ) -> TemporalContext:
        ts = time.time() if now_ts is None else now_ts
        return build_temporal_context(
            now_ts=ts,
            last_message_ts=self._last_message_ts,
            enqueued_ts=self._enqueued_ts,
            task_deadline_ts=self.task_deadline_ts,
            steps_used=steps_used,
            max_steps=max_steps,
        )

    def subagent_remaining_time_s(self, *, now_ts: float | None = None, reserve_s: float = 10.0) -> float | None:
        ts = time.time() if now_ts is None else now_ts
        return remaining_time_for_subagent(self.task_deadline_ts, now_ts=ts, reserve_s=reserve_s)

    # --- Swarm lifecycle & process reaping ---------------------------------

    def register_spawn(self, *, parent_id: str, spawn_key: str, child_id: str) -> tuple[str, bool]:
        return self.spawns.claim(parent_id, spawn_key, child_id)

    def cancel_spawn_tree(self, root_child_id: str) -> list[str]:
        return self.spawns.cancel_tree(root_child_id)

    def update_swarm_view(
        self,
        *,
        headline: str,
        members: Sequence[MemberState],
        posts: Sequence[BoardPost] = (),
        goal_title: str = "",
        phase_label: str = "Execution",
        phase_index: int = 1,
        phase_total: int = 1,
        job_done: bool = False,
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any], StallAlert | None]:
        return self.swarm.tick(
            headline=headline,
            members=members,
            posts=posts,
            goal_title=goal_title,
            phase_label=phase_label,
            phase_index=phase_index,
            phase_total=phase_total,
            job_done=job_done,
            now_ts=now_ts,
        )

    def record_delivery(self, *, delivery_id: str, payload_digest: str, source: str = "") -> dict[str, Any] | None:
        if self.delivery_ledger is None:
            return None
        return self.delivery_ledger.enqueue(delivery_id, payload_digest, source=self.scrub_text(source))

    def ack_delivery(self, delivery_id: str, *, recovered: bool = False) -> dict[str, Any] | None:
        if self.delivery_ledger is None:
            return None
        return self.delivery_ledger.ack(delivery_id, recovered=recovered)

    def recover_pending_deliveries(self) -> list[dict[str, Any]]:
        if self.delivery_ledger is None:
            return []
        return self.delivery_ledger.mark_all_pending_recovered()

    def record_finish_and_reap(
        self,
        *,
        worker_id: str,
        exit_code: int,
        pgid: int | None = None,
    ) -> dict[str, Any]:
        if self.state_dir is not None:
            marker = self.state_dir / "swarm" / f"{worker_id}.finish.json"
            log_path = self.state_dir / "swarm" / f"{worker_id}.reap.log"
            write_finish_marker(marker, worker_id=worker_id, exit_code=exit_code, pgid=pgid)
            if pgid is not None:
                return reap_process_group(pgid, worker_id=worker_id, marker_path=marker, log_path=log_path)
            return {"worker_id": worker_id, "reaped": False, "marker": str(marker)}
        if pgid is not None:
            return reap_process_group(pgid, worker_id=worker_id)
        return {"worker_id": worker_id, "reaped": False}

    # --- Verification skip cache & metadata-only trace ---------------------

    def should_skip_unchanged(self, key: str, parts: Mapping[str, str | bytes]) -> tuple[bool, str]:
        return self.unchanged_cache.should_skip(key, parts)

    def invalidate_unchanged(self, key: str) -> None:
        self.unchanged_cache.invalidate(key)

    def capture_trace(self, raw_metadata: Mapping[str, Any]) -> dict[str, Any] | None:
        if self.trace_capture is None:
            return None
        safe_meta = self.scrub_event(raw_metadata)
        return self.trace_capture.record(safe_meta)

    # --- Failures, bugfix spec, scoped steering, hook trust ----------------

    def ingest_failure(self, error_type: str, trace_text: str, *, worker_id: str | None = None) -> tuple[FailureRecord, bool]:
        return self.failures.intake(error_type, self.scrub_text(trace_text), worker_id=worker_id)

    def set_bugfix_spec(self, *, current: str, expected: str, unchanged: str) -> BugfixSpec:
        self.bugfix_spec = build_bugfix_spec(current=current, expected=expected, unchanged=unchanged)
        return self.bugfix_spec

    @staticmethod
    def resolve_scoped_steering(
        rules: Sequence[ScopedRule],
        owned_paths: Sequence[str],
        *,
        max_chars: int = 4000,
    ) -> str:
        matched = match_steering_rules(rules, owned_paths)
        return render_scoped_rules(matched, max_chars=max_chars)

    @staticmethod
    def verify_hook(content: str | bytes, trusted_hashes: set[str]) -> tuple[bool, str]:
        return is_hook_trusted(content, trusted_hashes)

    @staticmethod
    def validate_hook_input(updated: Mapping[str, Any], *, allowed_keys: set[str]) -> InputValidationResult:
        return revalidate_updated_input(updated, allowed_keys=allowed_keys)

    # --- Reviewer, zone merge, plan gate, midflight steer, worktree gate ---

    def build_persistent_reviewer_context(
        self,
        *,
        goal: str,
        delta_files: Sequence[str],
        diff_text: str,
    ) -> dict[str, object] | None:
        if not self.work_profile.background_reviewer:
            return None
        return build_reviewer_context(
            goal=goal,
            delta_files=delta_files,
            diff_text=self.scrub_text(diff_text),
            bugfix_spec=self.bugfix_spec,
        )

    @staticmethod
    def classify_review_failure(diff_text: str, error_text: str = "") -> str:
        return classify_failure(diff_text, error_text)

    @staticmethod
    def check_zone_merge_safety(
        *,
        diff_text: str,
        zones_owned: Sequence[Sequence[str]] | None = None,
        touches_protected: bool = False,
        protected_confirmed: bool = False,
    ) -> tuple[bool, str | None]:
        if zones_owned is not None:
            ok_owned, reason_owned = validate_owned_paths_fail_closed(zones_owned)
            if not ok_owned:
                return False, reason_owned
        return check_merge_gates(
            diff_text=diff_text,
            touches_protected=touches_protected,
            protected_confirmed=protected_confirmed,
        )

    def create_plan_gate(self, steps: Sequence[str], target_files: Sequence[str] = ()) -> EditablePlanGate:
        self.plan_gate = EditablePlanGate(steps=list(steps), target_files=list(target_files))
        return self.plan_gate

    def enqueue_steering(self, worker_id: str, instruction: str, *, stop_early: bool = False) -> SteeringNote:
        return self.steering.push(worker_id, self.scrub_text(instruction), stop_early=stop_early)

    def drain_steering(self, worker_id: str) -> list[SteeringNote]:
        return self.steering.drain(worker_id)

    def record_partial_result(
        self,
        *,
        worker_id: str,
        summary: str,
        modified_files: Sequence[str],
        stopped_early: bool,
    ) -> PartialResult:
        return self.steering.save_partial(
            worker_id,
            summary=self.scrub_text(summary),
            modified_files=tuple(modified_files),
            stopped_early=stopped_early,
        )

    @staticmethod
    def evaluate_worker_gate(results: Sequence[GateStepResult]) -> tuple[bool, str | None]:
        return evaluate_worktree_gate(results)

    @staticmethod
    def worker_step_commit_argv(worktree: Path | str, message: str, files: Sequence[str]) -> list[tuple[str, ...]]:
        return build_step_commit_argv(worktree, message, files)

    # --- Plugin fallback & manifest lock -----------------------------------

    def load_plugins(self, loaders: dict[str, Callable[[], Any]]) -> PluginLoadReport:
        return load_plugins_safe(loaders, standalone=self.standalone)

    @staticmethod
    def update_manifest(path: Path | str, updater: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        return update_manifest_atomic(path, updater)


__all__ = ["RuntimeContext"]
