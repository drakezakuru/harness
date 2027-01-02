// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { LanguageProvider } from "../../src/renderer/i18n";
import { CycleProvider } from "../../src/renderer/cycle/store";
import StatusCard from "../../src/renderer/cycle/components/StatusCard";
import { deriveDisplayStatus, displayStatusDetail, displayStatusLabel } from "../../src/renderer/cycle/display-status";
import { newRealRun, projectCycleEvent } from "../../src/renderer/cycle/reducer";
import type { CycleRunSnapshot } from "../../src/renderer/cycle/types";

afterEach(() => { cleanup(); localStorage.clear(); });

function event(snap: CycleRunSnapshot, seq: number, name: string, fields: Record<string, unknown> = {}) {
  return projectCycleEvent(snap, { v: 1, event: name, seq, ...fields });
}

function renderStatus(snap: CycleRunSnapshot) {
  render(
    <LanguageProvider>
      <CycleProvider initialEngineMode="fake" initialRuns={[snap]}>
        <StatusCard />
      </CycleProvider>
    </LanguageProvider>,
  );
}

describe("S134-16 extended cycle status map", () => {
  it("maps pending confirmations without inventing protocol states", () => {
    let snap = newRealRun("c-confirm", "f-1", "repo");
    snap = event(snap, 1, "permission.request", {
      permission_id: "p-1", action: "write", reason: "edit file", risk: "medium", files: ["src/app.ts"],
    });
    expect(snap.state).toBe("waiting_permission");
    expect(deriveDisplayStatus(snap)).toBe("awaiting_user_confirmation");
    expect(displayStatusLabel("awaiting_user_confirmation", "en")).toBe("Awaiting your confirmation");
    expect(displayStatusLabel("awaiting_user_confirmation", "ru")).toBe("Ждёт вашего подтверждения");

    let plan = newRealRun("c-plan", "f-1", "repo");
    plan = event(plan, 1, "plan.ready", { plan_id: "pl-1", summary: "Plan", files_planned: [] });
    expect(plan.state).toBe("waiting_plan");
    expect(deriveDisplayStatus(plan)).toBe("awaiting_user_confirmation");

    let question = newRealRun("c-question", "f-1", "repo");
    question = event(question, 1, "question", { question_id: "q-1", text: "Which file?" });
    expect(deriveDisplayStatus(question)).toBe("waiting_user");
  });

  it("shows rate_limited only while a provider retry is a rate-limit wait", () => {
    let snap = newRealRun("c-rate", "f-1", "repo");
    snap = event(snap, 1, "cycle.started");
    snap = event(snap, 2, "provider.retry", {
      attempt: 1, max_attempts: 3, delay_ms: 2000, reason: "rate_limit, HTTP 429", model: "m1",
    });
    expect(snap.modelWait?.reason).toContain("429");
    expect(deriveDisplayStatus(snap)).toBe("rate_limited");

    snap = event(snap, 3, "provider.fallback", { from_model: "m1", to_model: "m2", reason: "rate_limit" });
    expect(deriveDisplayStatus(snap)).toBe("running");

    let quota = newRealRun("c-quota", "f-1", "repo");
    quota = event(quota, 1, "cycle.started");
    quota = event(quota, 2, "provider.retry", { attempt: 1, max_attempts: 2, delay_ms: 100, reason: "quota_exhausted, HTTP 429" });
    expect(deriveDisplayStatus(quota)).toBe("rate_limited");

    let server = newRealRun("c-server", "f-1", "repo");
    server = event(server, 1, "cycle.started");
    server = event(server, 2, "provider.retry", { attempt: 1, max_attempts: 2, delay_ms: 100, reason: "server_error, HTTP 502" });
    expect(deriveDisplayStatus(server)).toBe("running");
  });

  it("turns a denied permission into user_rejected until the agent starts the next step", () => {
    let snap = newRealRun("c-deny", "f-1", "repo");
    snap = event(snap, 1, "permission.request", {
      step: 2, permission_id: "p-1", action: "write", reason: "edit file", risk: "high", files: ["src/app.ts"],
    });
    snap = event(snap, 2, "permission.resolved", { step: 2, permission_id: "p-1", decision: "deny", by: "owner" });
    expect(snap.state).toBe("running");
    expect(snap.lastUserDecision).toEqual({ kind: "permission_denied", step: 2 });
    expect(snap.lastPermissionOutcome ?? null).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("user_rejected");

    snap = event(snap, 3, "permission.request", {
      step: 2, permission_id: "p-2", action: "write", reason: "another edit", risk: "medium", files: [],
    });
    expect(deriveDisplayStatus(snap)).toBe("awaiting_user_confirmation");
    snap = event(snap, 4, "permission.resolved", { step: 2, permission_id: "p-2", decision: "allow_once", by: "owner" });
    expect(snap.lastUserDecision).toBeNull();
    expect(snap.lastPermissionOutcome ?? null).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("running");
  });

  it.each(["timeout", "disconnect", "stop", "policy"] as const)(
    "keeps non-owner %s resolution out of owner permission_denied until the next step",
    (by) => {
      let snap = newRealRun(`c-non-owner-${by}`, "f-1", "repo");
      snap = event(snap, 1, "permission.request", {
        step: 2, permission_id: "p-1", action: "write", reason: "edit file", risk: "high", files: ["src/app.ts"],
      });
      snap = event(snap, 2, "permission.resolved", { step: 2, permission_id: "p-1", decision: "deny", by });
      expect(snap.state).toBe("running");
      expect(snap.lastUserDecision).toBeNull();
      const expectedStatus = by === "timeout" ? "permission_timed_out" : "permission_cancelled";
      expect(snap.lastPermissionOutcome).toEqual({ kind: expectedStatus, step: 2, by });
      expect(deriveDisplayStatus(snap)).toBe(expectedStatus);
      expect(displayStatusLabel(expectedStatus, "en")).toBe(
        by === "timeout" ? "Permission request timed out" : "Permission request cancelled",
      );
      expect(displayStatusLabel(expectedStatus, "ru")).toBe(
        by === "timeout" ? "Запрос разрешения истёк" : "Запрос разрешения отменён",
      );
      expect(displayStatusDetail(expectedStatus, "en")).not.toContain("You rejected");
      expect(displayStatusDetail(expectedStatus, "en")).toContain(
        by === "timeout" ? "expired and was denied automatically" : "cancelled without an owner decision",
      );

      snap = event(snap, 3, "step", { step: 3, action: "read", phase: "started" });
      expect(snap.lastPermissionOutcome).toBeNull();
      expect(deriveDisplayStatus(snap)).toBe("running");
    },
  );

  it.each(["timeout", "disconnect", "stop"] as const)(
    "retains non-owner %s outcome across denied-action step_done bookkeeping and metadata until the next real action",
    (by) => {
      let snap = newRealRun(`c-bookkeeping-${by}`, "f-1", "repo");
      snap = event(snap, 1, "permission.request", {
        step: 6, permission_id: "p-1", action: "write", reason: "edit file", risk: "high", files: ["src/app.ts"],
      });
      // Sidecar emits permission.resolved without a step field.
      snap = event(snap, 2, "permission.resolved", { permission_id: "p-1", decision: "deny", by });
      expect(snap.lastUserDecision).toBeNull();
      const expectedStatus = by === "timeout" ? "permission_timed_out" : "permission_cancelled";
      expect(snap.lastPermissionOutcome).toEqual({ kind: expectedStatus, step: 6, by });
      expect(deriveDisplayStatus(snap)).toBe(expectedStatus);

      // Actual sidecar flow: denied action bookkeeping is a step_done envelope at the next step.
      snap = event(snap, 3, "step", {
        step: 7, action: "step_done", phase: "completed", note: "root шаг 1: write отказ владельца (режим careful)",
      });
      expect(snap.lastUserDecision).toBeNull();
      expect(snap.lastPermissionOutcome).toEqual({ kind: expectedStatus, step: 6, by });
      expect(deriveDisplayStatus(snap)).toBe(expectedStatus);

      // Permission policy/tool metadata records are not real actions and must not clear the notice.
      snap = event(snap, 4, "step", { step: 8, action: "permission_allowed", phase: "completed", note: "root: permission_allowed" });
      snap = event(snap, 5, "step", { step: 9, action: "step", phase: "completed", note: "root: step" });
      expect(snap.lastUserDecision).toBeNull();
      expect(snap.lastPermissionOutcome).toEqual({ kind: expectedStatus, step: 6, by });
      expect(deriveDisplayStatus(snap)).toBe(expectedStatus);

      // The next real action completion clears the notice.
      snap = event(snap, 6, "step", { step: 10, action: "step_done", phase: "completed", note: "root шаг 2: read ok" });
      expect(snap.lastPermissionOutcome).toBeNull();
      expect(snap.lastUserDecision).toBeNull();
      expect(deriveDisplayStatus(snap)).toBe("running");
    },
  );

  it.each([["owner"], [undefined]] as const)(
    "retains owner denial attribution (%s) across denied-action step_done bookkeeping",
    (by) => {
      let snap = newRealRun(`c-owner-bookkeeping-${by ?? "absent"}`, "f-1", "repo");
      snap = event(snap, 1, "permission.request", {
        step: 6, permission_id: "p-1", action: "write", reason: "edit file", risk: "high", files: ["src/app.ts"],
      });
      snap = event(snap, 2, "permission.resolved", {
        permission_id: "p-1", decision: "deny", ...(by === undefined ? {} : { by }),
      });
      expect(snap.lastUserDecision).toEqual({ kind: "permission_denied", step: 6 });
      expect(snap.lastPermissionOutcome ?? null).toBeNull();
      expect(deriveDisplayStatus(snap)).toBe("user_rejected");

      snap = event(snap, 3, "step", {
        step: 7, action: "step_done", phase: "completed", note: "root шаг 1: write отказ владельца (режим careful)",
      });
      expect(snap.lastUserDecision).toEqual({ kind: "permission_denied", step: 6 });
      expect(snap.lastPermissionOutcome ?? null).toBeNull();
      expect(deriveDisplayStatus(snap)).toBe("user_rejected");

      snap = event(snap, 4, "step", { step: 8, action: "permission_allowed", phase: "completed", note: "root: permission_allowed" });
      expect(snap.lastUserDecision).toEqual({ kind: "permission_denied", step: 6 });
      expect(deriveDisplayStatus(snap)).toBe("user_rejected");

      snap = event(snap, 5, "step", {
        step: 8, action: "progress_heartbeat", phase: "completed", note: "root шаг 1 (~10 с): пишу файл — цель: fixture",
      });
      snap = event(snap, 6, "step", {
        step: 8, action: "breakage_report", phase: "completed",
        note: "root: поломка watchdog · причина: timeout · деталь: fixture · действие: проверить журнал",
      });
      expect(snap.lastUserDecision).toEqual({ kind: "permission_denied", step: 6 });
      expect(snap.lastPermissionOutcome ?? null).toBeNull();
      expect(deriveDisplayStatus(snap)).toBe("user_rejected");

      snap = event(snap, 7, "step", { step: 10, action: "step_done", phase: "completed", note: "root шаг 2: read ok" });
      expect(snap.lastUserDecision).toBeNull();
      expect(snap.lastPermissionOutcome ?? null).toBeNull();
      expect(deriveDisplayStatus(snap)).toBe("running");
    },
  );

  it("retains non-owner outcome across live heartbeat/breakage and normalized metadata kinds", () => {
    let snap = newRealRun("c-live-metadata", "f-1", "repo");
    snap = event(snap, 1, "permission.request", {
      step: 6, permission_id: "p-1", action: 'write "f.txt"', reason: "режим careful", risk: "medium", files: ["f.txt"],
    });
    snap = event(snap, 2, "permission.resolved", { permission_id: "p-1", decision: "deny", by: "timeout" });
    expect(snap.lastUserDecision).toBeNull();
    expect(snap.lastPermissionOutcome).toEqual({ kind: "permission_timed_out", step: 6, by: "timeout" });
    snap = event(snap, 3, "step", {
      step: 7, action: "step_done", phase: "completed", note: "root шаг 1: write отказ владельца (режим careful)",
    });
    expect(deriveDisplayStatus(snap)).toBe("permission_timed_out");

    const metadata: Array<[number, string, string]> = [
      [8, "progress_heartbeat", "root шаг 1 (~10 с): пишу файл — цель: fixture"],
      [9, "breakage_report", "root: поломка watchdog · причина: timeout · деталь: fixture · действие: проверить журнал"],
      [10, "plan_ready", "root: plan_ready"],
      [11, "plan_approved", "root: plan_approved"],
      [12, "goal_verify", "root: goal_verify"],
      [13, "goal_circuit_breaker", "root: goal_circuit_breaker"],
      [14, "completion_gate_blocked", "root: completion_gate_blocked"],
      [15, "model_switched", "root: model_switched"],
      [16, "path_rule_error", "root: path_rule_error"],
      [17, "acceptance_revision", "root: acceptance_revision"],
    ];
    let seq = 4;
    for (const [step, action, note] of metadata) {
      snap = event(snap, seq++, "step", { step, action, phase: "completed", note });
      expect(snap.lastUserDecision).toBeNull();
      expect(snap.lastPermissionOutcome).toEqual({ kind: "permission_timed_out", step: 6, by: "timeout" });
      expect(deriveDisplayStatus(snap)).toBe("permission_timed_out");
    }
    // Normalization also tolerates raw dotted names if another producer forwards them.
    snap = event(snap, seq++, "step", { step: 18, action: "goal.verify", phase: "completed", note: "root: goal.verify" });
    expect(snap.lastPermissionOutcome).toEqual({ kind: "permission_timed_out", step: 6, by: "timeout" });
    expect(deriveDisplayStatus(snap)).toBe("permission_timed_out");

    snap = event(snap, seq++, "step", { step: 19, action: "step_done", phase: "completed", note: "root шаг 2: read ok" });
    expect(snap.lastUserDecision).toBeNull();
    expect(snap.lastPermissionOutcome).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("running");
  });

  it("does not swallow the first repair action after a review verification denial", () => {
    let snap = newRealRun("c-review-timeout", "f-1", "repo");
    snap = event(snap, 1, "permission.request", {
      step: 7, permission_id: "p-verify", action: "verify fixture", reason: "Run trusted local verification",
      risk: "high", files: [],
    });
    snap = event(snap, 2, "permission.resolved", {
      permission_id: "p-verify", decision: "deny", by: "timeout",
    });
    expect(snap.lastUserDecision).toBeNull();
    expect(snap.lastPermissionOutcome).toEqual({ kind: "permission_timed_out", step: 7, by: "timeout" });

    const repairMetadata: Array<[number, string]> = [
      [8, "run_start"], [9, "agent_started"], [10, "zero_step_preflight"], [10, "resource_passport"], [10, "resource_admission"], [10, "resource_issuance"], [10, "model_route"], [10, "delegation_decision"],
      [11, "system_reminder"], [12, "permission_allowed"], [13, "step"],
    ];
    let seq = 3;
    for (const [step, action] of repairMetadata) {
      snap = event(snap, seq++, "step", { step, action, phase: "completed", note: `root: ${action}` });
      expect(snap.lastPermissionOutcome).toEqual({ kind: "permission_timed_out", step: 7, by: "timeout" });
      expect(deriveDisplayStatus(snap)).toBe("permission_timed_out");
    }
    snap = event(snap, seq, "step", { step: 14, action: "step_done", phase: "completed", note: "root шаг 1: read ok" });
    expect(snap.lastUserDecision).toBeNull();
    expect(snap.lastPermissionOutcome).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("running");
  });

  it("clears an owner review verification denial at the next genuine action without spurious suppression", () => {
    let snap = newRealRun("c-review-owner", "f-1", "repo");
    snap = event(snap, 1, "permission.request", {
      step: 7, permission_id: "p-verify", action: "verify fixture", reason: "Run trusted local verification",
      risk: "high", files: [],
    });
    snap = event(snap, 2, "permission.resolved", {
      permission_id: "p-verify", decision: "deny", by: "owner",
    });
    expect(snap.lastUserDecision).toEqual({ kind: "permission_denied", step: 7 });
    expect(snap.lastPermissionOutcome ?? null).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("user_rejected");

    snap = event(snap, 3, "step", { step: 8, action: "step_done", phase: "completed", note: "root шаг 1: read ok" });
    expect(snap.lastUserDecision).toBeNull();
    expect(snap.lastPermissionOutcome ?? null).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("running");
  });

  it("clears a retained permission outcome on terminal transition", () => {
    let snap = newRealRun("c-bookkeeping-terminal", "f-1", "repo");
    snap = event(snap, 1, "permission.request", {
      step: 6, permission_id: "p-1", action: "write", reason: "edit file", risk: "high", files: ["src/app.ts"],
    });
    snap = event(snap, 2, "permission.resolved", { permission_id: "p-1", decision: "deny", by: "timeout" });
    snap = event(snap, 3, "step", { step: 7, action: "step_done", phase: "completed", note: "root шаг 1: write отказ владельца (режим careful)" });
    expect(snap.lastPermissionOutcome).toEqual({ kind: "permission_timed_out", step: 6, by: "timeout" });
    snap = event(snap, 4, "stopped", { reason: "disconnect", partial: true, aborted: false, effect: "none" });
    expect(snap.state).toBe("stopped");
    expect(snap.lastPermissionOutcome).toBeNull();
    expect(snap.lastUserDecision).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("stopped");
  });

  it("keeps absent-by owner denial compatible and clears a non-owner outcome before owner deny", () => {
    let legacy = newRealRun("c-legacy-deny", "f-1", "repo");
    legacy = event(legacy, 1, "permission.request", {
      step: 2, permission_id: "p-1", action: "write", reason: "edit file", risk: "medium", files: [],
    });
    legacy = event(legacy, 2, "permission.resolved", { step: 2, permission_id: "p-1", decision: "deny" });
    expect(legacy.lastUserDecision).toEqual({ kind: "permission_denied", step: 2 });
    expect(legacy.lastPermissionOutcome ?? null).toBeNull();
    expect(deriveDisplayStatus(legacy)).toBe("user_rejected");

    let snap = newRealRun("c-owner-after-timeout", "f-1", "repo");
    snap = event(snap, 1, "permission.request", {
      step: 2, permission_id: "p-1", action: "write", reason: "first", risk: "high", files: [],
    });
    snap = event(snap, 2, "permission.resolved", { step: 2, permission_id: "p-1", decision: "deny", by: "timeout" });
    expect(deriveDisplayStatus(snap)).toBe("permission_timed_out");
    snap = event(snap, 3, "permission.request", {
      step: 2, permission_id: "p-2", action: "write", reason: "second", risk: "high", files: [],
    });
    snap = event(snap, 4, "permission.resolved", { step: 2, permission_id: "p-2", decision: "deny", by: "owner" });
    expect(snap.lastUserDecision).toEqual({ kind: "permission_denied", step: 2 });
    expect(snap.lastPermissionOutcome).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("user_rejected");
  });

  it("treats a revised plan as user_rejected and leaves terminal truth untouched", () => {
    let snap = newRealRun("c-revise", "f-1", "repo");
    snap = event(snap, 1, "plan.ready", { step: 3, plan_id: "pl-1", summary: "Plan", files_planned: [] });
    snap = event(snap, 2, "plan.approved", { step: 3, plan_id: "pl-1", decision: "revise" });
    expect(snap.state).toBe("running");
    expect(deriveDisplayStatus(snap)).toBe("user_rejected");

    snap = event(snap, 3, "step", { step: 3, action: "read", phase: "started" });
    expect(deriveDisplayStatus(snap)).toBe("user_rejected"); // same step: still the rejection notice
    snap = event(snap, 4, "step", { step: 4, action: "write", phase: "started" });
    expect(snap.lastUserDecision).toBeNull();
    expect(deriveDisplayStatus(snap)).toBe("running");

    let terminal = event(newRealRun("c-term", "f-1", "repo"), 1, "stopped", { reason: "crash" });
    terminal = { ...terminal, lastUserDecision: { kind: "permission_denied", step: 4 } };
    expect(deriveDisplayStatus(terminal)).toBe("crashed");
  });

  it("renders the extended badge and the rejection banner", async () => {
    let waiting = newRealRun("c-badge", "f-1", "repo");
    waiting = event(waiting, 1, "permission.request", {
      permission_id: "p-1", action: "write", reason: "edit file", risk: "medium", files: [],
    });
    renderStatus(waiting);
    const badge = await screen.findByText("Awaiting your confirmation");
    expect(badge.getAttribute("data-state")).toBe("waiting_permission");
    expect(badge.getAttribute("data-status")).toBe("awaiting_user_confirmation");
    cleanup();

    let denied = newRealRun("c-banner", "f-1", "repo");
    denied = event(denied, 1, "permission.request", {
      permission_id: "p-1", action: "write", reason: "edit file", risk: "medium", files: [],
    });
    denied = event(denied, 2, "permission.resolved", { permission_id: "p-1", decision: "deny" });
    renderStatus(denied);
    expect((await screen.findByTestId("user-rejected-banner")).textContent).toContain("You rejected the agent's request");
    expect(screen.getByText("Rejected by you").getAttribute("data-status")).toBe("user_rejected");
  });

  it.each([
    ["timeout", "permission_timed_out", "Permission request timed out", "permission-timeout-banner", "expired and was denied automatically"],
    ["disconnect", "permission_cancelled", "Permission request cancelled", "permission-cancelled-banner", "cancelled without an owner decision"],
  ] as const)(
    "renders non-owner %s outcome after the denied-action step_done bookkeeping",
    async (by, expectedStatus, expectedLabel, bannerTestId, expectedDetail) => {
      let snap = newRealRun(`c-render-bookkeeping-${by}`, "f-1", "repo");
      snap = event(snap, 1, "permission.request", {
        step: 6, permission_id: "p-1", action: "write", reason: "edit file", risk: "medium", files: [],
      });
      snap = event(snap, 2, "permission.resolved", { permission_id: "p-1", decision: "deny", by });
      snap = event(snap, 3, "step", {
        step: 7, action: "step_done", phase: "completed", note: "root шаг 1: write отказ владельца (режим careful)",
      });
      expect(deriveDisplayStatus(snap)).toBe(expectedStatus);
      renderStatus(snap);
      const badge = await screen.findByText(expectedLabel);
      expect(badge.getAttribute("data-state")).toBe("running");
      expect(badge.getAttribute("data-status")).toBe(expectedStatus);
      expect((await screen.findByTestId(bannerTestId)).textContent).toContain(expectedDetail);
      expect(screen.queryByText("Rejected by you")).toBeNull();
      expect(screen.queryByTestId("user-rejected-banner")).toBeNull();
    },
  );

  it.each([
    ["timeout", "permission_timed_out", "Permission request timed out", "permission-timeout-banner", "expired and was denied automatically"],
    ["disconnect", "permission_cancelled", "Permission request cancelled", "permission-cancelled-banner", "cancelled without an owner decision"],
    ["stop", "permission_cancelled", "Permission request cancelled", "permission-cancelled-banner", "cancelled without an owner decision"],
    ["policy", "permission_cancelled", "Permission request cancelled", "permission-cancelled-banner", "cancelled without an owner decision"],
  ] as const)(
    "renders non-owner %s permission resolution truthfully without Rejected by you",
    async (by, expectedStatus, expectedLabel, bannerTestId, expectedDetail) => {
      let snap = newRealRun(`c-render-${by}`, "f-1", "repo");
      snap = event(snap, 1, "permission.request", {
        step: 2, permission_id: "p-1", action: "write", reason: "edit file", risk: "medium", files: [],
      });
      snap = event(snap, 2, "permission.resolved", { step: 2, permission_id: "p-1", decision: "deny", by });
      renderStatus(snap);
      const badge = await screen.findByText(expectedLabel);
      expect(badge.getAttribute("data-state")).toBe("running");
      expect(badge.getAttribute("data-status")).toBe(expectedStatus);
      expect((await screen.findByTestId(bannerTestId)).textContent).toContain(expectedDetail);
      expect(screen.queryByText("Rejected by you")).toBeNull();
      expect(screen.queryByTestId("user-rejected-banner")).toBeNull();
    },
  );
});
