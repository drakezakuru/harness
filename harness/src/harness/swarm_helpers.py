"""Unified import facade for W1 clean-room swarm & reliability stdlib helpers.

Keeps `loop.py` and `cli.py` thin while providing a single runtime entry point
for TODO merge, promise guard, temporal awareness, idempotent spawn, process reaping,
delivery ledger, unchanged-skip cache, metadata-only trace capture, failure dedup,
bugfix spec trio, path-scoped steering, and hook trust gating.
"""

from __future__ import annotations

from .bugfix_spec import BugfixSpec, build_bugfix_spec
from .delivery_ledger import DeliveryLedger
from .failure_intake import FailureDeduplicator, FailureRecord, fingerprint_failure
from .hook_trust import (
    InputValidationResult,
    hook_content_hash,
    is_hook_trusted,
    revalidate_updated_input,
)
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
from .spawn_idempotency import SpawnNode, SpawnRegistry
from .swarm_runtime import BoardPost, MemberState, StallAlert, SwarmRuntime
from .temporal import TemporalContext, build_temporal_context, remaining_time_for_subagent
from .todo_merge import dropped_open_items, merge_todos
from .trace_capture import TraceCapture, filter_trace_metadata
from .unchanged_skip import UnchangedCache

__all__ = [
    "BoardPost",
    "BugfixSpec",
    "DeliveryLedger",
    "FailureDeduplicator",
    "FailureRecord",
    "InputValidationResult",
    "MemberState",
    "PromiseVerdict",
    "ScopedRule",
    "SpawnNode",
    "SpawnRegistry",
    "StallAlert",
    "SwarmRuntime",
    "TemporalContext",
    "TraceCapture",
    "UnchangedCache",
    "build_bugfix_spec",
    "build_temporal_context",
    "detect_unfulfilled_promise",
    "dropped_open_items",
    "filter_trace_metadata",
    "fingerprint_failure",
    "hook_content_hash",
    "is_hook_trusted",
    "match_steering_rules",
    "reap_process_group",
    "remaining_time_for_subagent",
    "render_scoped_rules",
    "revalidate_updated_input",
    "scrub_event_payload",
    "scrub_exception_message",
    "scrub_jsonl_record",
    "scrub_summary",
    "scrub_text_safe",
    "write_finish_marker",
]
