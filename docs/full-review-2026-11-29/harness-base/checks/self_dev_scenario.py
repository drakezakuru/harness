"""Real path scenario for H-SELF-DEV (role prompts from disk, journal/snapshot files,
SQLite self-review, two independent critics, 7-round bound, queue trigger, guards).

Scripted critic answers are declared as such; integration, file writes, DB updates,
idempotency and bounds are exercised by the real code. Writes
evidence/h-self-dev-scenario.json and prints a one-line summary.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from harness.memory import MemoryDB
from harness.review import digest
from harness.self_dev import (
    CLIENT_ROLES,
    DEFAULT_ROLES_DIR,
    MAX_ROUNDS,
    MIN_IDEAS,
    ROLE_NAMES,
    BacklogTask,
    ClientReview,
    SelfDevCycle,
    SelfDevError,
    SelfDevHooks,
    load_self_dev,
)
from harness.self_review import SelfReview
from harness.skills import SkillBook
from harness.soul import Persona

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence" / "h-self-dev-scenario.json"
OBSERVATIONS = (
    "tests: 3 падения в test_review",
    "review: 2 замечания критика",
    "latency: 900 мс на прогон",
    "memory: утечка в long-run",
    "safety: нет проверки входа",
)


def _build_ideas():
    from harness.self_dev import Idea
    return tuple(
        Idea(f"idea-{i:02d}", f"Идея {i}", OBSERVATIONS[i % len(OBSERVATIONS)],
             f"line-{i}\ntarget-{i}\ntail", 4, 2, 1)
        for i in range(MIN_IDEAS)
    )


def main() -> dict[str, object]:
    roles = {role: (DEFAULT_ROLES_DIR / f"{role}.md").read_text(encoding="utf-8") for role in ROLE_NAMES}
    assert all(role in roles[role] for role in ROLE_NAMES)
    work = Path(tempfile.mkdtemp(prefix="h-self-dev-scenario-"))
    state = work / "state"
    db = MemoryDB(work / "mem.db", clock=lambda: 1000.0)
    skills = SkillBook(db, clock=lambda: 1000.0)
    reviewer = SelfReview(db, "u1", skills, Persona(), work / "base-prompt.txt", clock=lambda: 1000.0)
    try:
        calls: list[str] = []

        def converge_critic(role, code, prompt):
            assert prompt == roles[role]
            calls.append(role)
            if "alpha" in code and role == CLIENT_ROLES[0]:
                return ClientReview(role, 9, ("tail",), {"alpha": "ALPHA"})
            if "beta" in code and role == CLIENT_ROLES[1]:
                return ClientReview(role, 9, ("tail",), {"beta": "BETA"})
            return ClientReview(role, 9, ("tail",), {})

        def bounded_critic(role, code, prompt):
            assert prompt == roles[role]
            for number in range(MAX_ROUNDS):
                target = f"v{number}"
                if target in code:
                    return ClientReview(role, 5, ("tail",), {target: f"ok{number}"})
            return ClientReview(role, 9, ("tail",), {})

        hooks = SelfDevHooks(lambda obs, prompt: _build_ideas(),
                             lambda idea, prompt: "alpha\nbeta\ntail", converge_critic)
        cycle = SelfDevCycle(state_dir=state, self_review=reviewer, hooks=hooks)
        first = cycle.run("scenario-converge", OBSERVATIONS,
                          tasks=[BacklogTask("prev", "done")])
        journal_before = len(cycle.journal("scenario-converge"))
        again = cycle.run("scenario-converge", OBSERVATIONS,
                          tasks=[BacklogTask("prev", "done")])
        skipped = cycle.run("scenario-queue", OBSERVATIONS,
                            tasks=[BacklogTask("prev", "done"), BacklogTask("next", "todo", ("prev",))])
        bounded_hooks = SelfDevHooks(lambda obs, prompt: _build_ideas(),
                                     lambda idea, prompt: " ".join(f"v{i}" for i in range(MAX_ROUNDS)) + " tail",
                                     bounded_critic)
        bounded = SelfDevCycle(state_dir=state / "bounded", hooks=bounded_hooks).run(
            "scenario-bounded", OBSERVATIONS)
        guard_cycle = SelfDevCycle(state_dir=state / "guard", hooks=hooks)
        try:
            guard_cycle.run("scenario-guard", ('api_key = "abcdefgh1234"',))
            guard_error = ""
        except SelfDevError as exc:
            guard_error = str(exc)
        prompt_text = (work / "base-prompt.txt").read_text(encoding="utf-8")
        skill_slug = first.self_review["skill_slug"]
        stored_skill = skills.get(skill_slug)
        checks = {
            "roles_from_disk": len(roles) == 4,
            "ideas_at_least_five": len(first.ideas) >= MIN_IDEAS,
            "two_independent_clients": len(set(calls)) == 2 and calls.count(CLIENT_ROLES[0]) >= 1
            and calls.count(CLIENT_ROLES[1]) >= 1,
            "both_edits_integrated": "ALPHA" in first.final_code and "BETA" in first.final_code,
            "converged": first.converged is True and first.rounds_used == 2,
            "bounded_seven": bounded.rounds_used == MAX_ROUNDS and bounded.converged is False,
            "queue_trigger_skipped": skipped.triggered is False and skipped.status == "skipped",
            "guard_refused": "секрет" in guard_error,
            "idempotent": again.to_dict() == first.to_dict()
            and len(cycle.journal("scenario-converge")) == journal_before,
            "snapshot_reload": load_self_dev(state, "scenario-converge").to_dict() == first.to_dict(),
            "self_review_updated": first.self_review["performed"] is True
            and "self-dev:" in prompt_text and stored_skill is not None,
            "journal_round_entries": len([e for e in cycle.journal("scenario-converge")
                                          if e["kind"] == "round"]) == 2,
        }
        evidence = {
            "roles_sha256": {role: hashlib.sha256(roles[role].encode()).hexdigest() for role in ROLE_NAMES},
            "cycle_id": "scenario-converge", "selected": first.selected, "ideas": len(first.ideas),
            "rounds": first.rounds_used, "converged": first.converged,
            "final_code_digest": digest(first.final_code),
            "bounded_rounds": bounded.rounds_used, "bounded_converged": bounded.converged,
            "queue_status": skipped.status, "guard_error": guard_error,
            "journal_events": [e["kind"] for e in cycle.journal("scenario-converge")],
            "journal_total_events": len(cycle.journal("scenario-converge")),
            "skill_slug": skill_slug, "skill_version": None if stored_skill is None else stored_skill.version,
            "facts": len(db.facts("u1")), "checks": checks,
            "all_checks_passed": all(checks.values()),
        }
        EVIDENCE.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                            encoding="utf-8")
        print(f"SCENARIO {'PASS' if evidence['all_checks_passed'] else 'FAIL'} "
              f"checks={sum(checks.values())}/{len(checks)} rounds={first.rounds_used} "
              f"bounded={bounded.rounds_used} guard={'yes' if guard_error else 'no'} "
              f"evidence={EVIDENCE}")
        return evidence
    finally:
        db.close()


if __name__ == "__main__":
    result = main()
    raise SystemExit(0 if result["all_checks_passed"] else 1)
