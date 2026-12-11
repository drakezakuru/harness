"""Host-side ToolPassport & batch barrier scheduler (`SID-11`).

Passports hold host metadata (`read_only`, `destructive`, `concurrent_safe`,
`risk_level`, `result_budget_bytes`, `timeout_ms`) NEVER exposed in model schemas.
`BatchBarrierScheduler` executes consecutive `read_only and concurrent_safe` calls in
a bounded parallel pool and drains at a strict barrier before any write/spawn/verify.
"""

from __future__ import annotations

import concurrent.futures
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_text
from harness.safety import redact
from harness.stop import CancelToken
from harness.tools import untrusted


@dataclass(frozen=True)
class ToolPassport:
    name: str
    read_only: bool
    destructive: bool
    concurrent_safe: bool
    risk_level: str  # "low" | "medium" | "high"
    result_budget_bytes: int = 32 * 1024
    timeout_ms: int = 30_000

    def public_schema_fields(self) -> tuple[str, ...]:
        """Host passport fields never leak into model action schema."""
        return ("name",)


PASSPORTS: dict[str, ToolPassport] = {
    "read": ToolPassport("read", read_only=True, destructive=False, concurrent_safe=True, risk_level="low"),
    "search_files": ToolPassport("search_files", read_only=True, destructive=False, concurrent_safe=True, risk_level="low"),
    "grep": ToolPassport("grep", read_only=True, destructive=False, concurrent_safe=True, risk_level="low"),
    "search_text": ToolPassport("search_text", read_only=True, destructive=False, concurrent_safe=True, risk_level="low"),
    "code_search": ToolPassport("code_search", read_only=True, destructive=False, concurrent_safe=True, risk_level="low"),
    "code_map": ToolPassport("code_map", read_only=True, destructive=False, concurrent_safe=True, risk_level="low"),
    "skill_view": ToolPassport("skill_view", read_only=True, destructive=False, concurrent_safe=True, risk_level="low"),
    "web_search": ToolPassport("web_search", read_only=True, destructive=False, concurrent_safe=True, risk_level="medium"),
    "web_fetch": ToolPassport("web_fetch", read_only=True, destructive=False, concurrent_safe=True, risk_level="medium"),
    "browser_screenshot": ToolPassport("browser_screenshot", read_only=True, destructive=False, concurrent_safe=False, risk_level="medium"),
    "browser_open": ToolPassport("browser_open", read_only=True, destructive=False, concurrent_safe=False, risk_level="medium"),
    "browser_click": ToolPassport("browser_click", read_only=False, destructive=False, concurrent_safe=False, risk_level="medium"),
    "browser_type": ToolPassport("browser_type", read_only=False, destructive=False, concurrent_safe=False, risk_level="medium"),
    "write": ToolPassport("write", read_only=False, destructive=True, concurrent_safe=False, risk_level="high"),
    "edit": ToolPassport("edit", read_only=False, destructive=True, concurrent_safe=False, risk_level="high"),
    "patch": ToolPassport("patch", read_only=False, destructive=True, concurrent_safe=False, risk_level="high"),
    "spawn": ToolPassport("spawn", read_only=False, destructive=False, concurrent_safe=False, risk_level="medium"),
    "wait_children": ToolPassport("wait_children", read_only=True, destructive=False, concurrent_safe=False, risk_level="low"),
    "verify_run": ToolPassport("verify_run", read_only=False, destructive=False, concurrent_safe=False, risk_level="medium", timeout_ms=120_000),
    "jev_ask": ToolPassport("jev_ask", read_only=True, destructive=False, concurrent_safe=False, risk_level="low"),
    "finish": ToolPassport("finish", read_only=True, destructive=False, concurrent_safe=False, risk_level="low"),
}


def get_passport(action_type: str) -> ToolPassport:
    """Return ToolPassport for `action_type`; fail-closed restrictive default if unknown."""
    found = PASSPORTS.get(action_type)
    if found is not None:
        return found
    return ToolPassport(
        name=action_type,
        read_only=False,
        destructive=True,
        concurrent_safe=False,
        risk_level="high",
    )


def apply_result_budget(
    raw_output: str,
    passport: ToolPassport,
    *,
    artifacts_dir: Path | None = None,
) -> str:
    """Redact output and offload to `artifacts_dir` if over `passport.result_budget_bytes`."""
    safe = redact(str(raw_output))
    encoded = safe.encode("utf-8", errors="replace")
    budget = max(512, passport.result_budget_bytes)
    if len(encoded) <= budget:
        return safe
    preview = encoded[: max(256, budget - 256)].decode("utf-8", errors="ignore")
    artifact_ref = ""
    if artifacts_dir is not None:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        art_name = f"tool-{uuid.uuid4().hex[:12]}.txt"
        atomic_write_text(artifacts_dir / art_name, safe, mode=0o600, create_parents=True)
        artifact_ref = f"\n[artifact_id: {art_name}; total_bytes: {len(encoded)}]"
    return untrusted(f"tool:{passport.name}", preview + artifact_ref)


class BatchBarrierScheduler:
    """Barrier scheduler: parallelizes `read_only && concurrent_safe` runs, drains before mutations."""

    def __init__(
        self,
        executor: Callable[[str, dict[str, Any]], str],
        *,
        session_artifacts_dir: Path | None = None,
        cancel: CancelToken | None = None,
        max_workers: int = 4,
    ) -> None:
        self._executor = executor
        self._artifacts_dir = session_artifacts_dir
        self._cancel = cancel
        self._max_workers = max(1, int(max_workers))

    def run_batch(self, items: Sequence[tuple[str, dict[str, Any]]]) -> list[str]:
        results: list[str] = [""] * len(items)
        idx = 0
        n = len(items)

        while idx < n:
            if self._cancel is not None and self._cancel.is_set:
                for rem in range(idx, n):
                    results[rem] = "aborted: cancelled before launch"
                break

            action_type, params = items[idx]
            passport = get_passport(action_type)

            if passport.read_only and passport.concurrent_safe:
                run_indices: list[int] = [idx]
                j = idx + 1
                while j < n:
                    nxt_p = get_passport(items[j][0])
                    if not (nxt_p.read_only and nxt_p.concurrent_safe):
                        break
                    run_indices.append(j)
                    j += 1

                if len(run_indices) == 1:
                    raw = self._executor(action_type, params)
                    results[idx] = apply_result_budget(raw, passport, artifacts_dir=self._artifacts_dir)
                else:
                    with concurrent.futures.ThreadPoolExecutor(max_workers=min(self._max_workers, len(run_indices))) as pool:
                        futures = {}
                        for k in run_indices:
                            if self._cancel is not None and self._cancel.is_set:
                                results[k] = "aborted: cancelled before launch"
                                continue
                            at, pr = items[k]
                            futures[pool.submit(self._executor, at, pr)] = (k, get_passport(at))
                        for fut, (k, p_obj) in futures.items():
                            results[k] = apply_result_budget(fut.result(), p_obj, artifacts_dir=self._artifacts_dir)
                idx = j
                continue

            # Strict barrier: non-concurrent/destructive item runs synchronously alone.
            raw = self._executor(action_type, params)
            results[idx] = apply_result_budget(raw, passport, artifacts_dir=self._artifacts_dir)
            idx += 1

        return results
