"""Unified import facade for W1 clean-room swarm & reliability stdlib helpers.

Keeps `loop.py` and `cli.py` thin while providing a single runtime entry point
for TODO merge, promise guard, temporal awareness, idempotent spawn, process reaping,
delivery ledger, unchanged-skip cache, metadata-only trace capture, failure dedup,
bugfix spec trio, path-scoped steering, and hook trust gating.
"""

from __future__ import annotations

from .bugfix_spec import BugfixSpec, build_bugfix_spec
from .delta_review import (
    FAILURE_TAXONOMY,
    REVIEW_TAGS,
    DeltaReviewFinding,
    DeltaReviewTracker,
    build_reviewer_context,
    classify_failure,
)
from .delivery_ledger import DeliveryLedger
from .edit_memory import MIN_DISTINCT_CHATS, EditPattern, OwnerEditMemory
from .failure_intake import FailureDeduplicator, FailureRecord, fingerprint_failure
from .hook_trust import (
    InputValidationResult,
    hook_content_hash,
    is_hook_trusted,
    revalidate_updated_input,
)
from .manifest_lock import locked_manifest, update_manifest_atomic
from .midflight_steer import MidFlightSteerQueue, PartialResult, SteeringNote
from .plan_gate import EditablePlanGate
from .plugin_fallback import PluginLoadReport, load_plugins_safe
from .proc_reaper import reap_process_group, write_finish_marker
from .promise_guard import PromiseVerdict, detect_unfulfilled_promise
from .host_mode_bridge import (
    check_remote_outbound_host,
    load_remote_mode_module,
    strip_sensitive_remote_env,
)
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
from .trajectory_inspector import BashStep, TrajectoryInspector, run_stateless_bash
from .ui_cards_bridge import CardAction, InteractiveCard, build_validated_card
from .unchanged_skip import UnchangedCache
from .work_profiles import WORK_PROFILES, WorkProfile, resolve_work_profile
from .worktree_gate import GateStepResult, build_step_commit_argv, evaluate_worktree_gate
# v0.1.5.1 W4/W5/W6 clean-room modules
from .adversary_idle import AdversaryFinding, IdleTaskItem, IdleTaskQueue, run_adversary_check
from .architect_editor import LIBRARIAN_SPEC, ArchitectPlan
from .arena_race import ArenaCandidate, ArenaVerdict, SessionFork, evaluate_arena_race, plan_session_fork
from .session_transfer import HandoffBundle, build_handoff_bundle
from .key_rotation import ApiKeyRotationPool, KeySlotStatus
from .lsp_adapter import DiagnosticItem, build_repo_map_stdlib, parse_lsp_diagnostics
from .mcp_elicitation import ElicitationRequest, StatelessResourceSubscriptions, validate_elicitation
from .mission_contract import FailingTestFirstContract, MissionContract
from .otel_waterfall import OTelLatencyWaterfall
from .peer_mailbox import MailboxAccessError, PeerMailbox
from .host_takeover import PairLinkRecord, PairLinkRegistry, VpsEnvSnapshot, build_takeover_command, capture_env_snapshot, plan_ssh_takeover
from .stacked_diffs import DiffStackEntry, InlineDiffComment, StackedDiffs, deliver_inline_comment
from .telegram_steering import TelegramAccessError, TelegramSteeringConfig, authorize_telegram_command
from .tiered_memory import FactChain, FactEntry, KnowledgeNoteProposal, MemoryBlock, TieredMemory, build_knowledge_note
from .ui_selftest import SemanticTargetCache, UiSelfTestConfig
from .wave_scheduler import CyclicDependencyError, DagLockRegistry, DagTask, schedule_waves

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
