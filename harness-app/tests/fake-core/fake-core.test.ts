import { describe, expect, it, vi } from "vitest";
import { FakeCycleTransport } from "../../src/renderer/cycle/fake-core";
import type { CycleDraft } from "../../src/renderer/cycle/types";

function makeDraft(overrides: Partial<CycleDraft> = {}): CycleDraft {
  return {
    goal: "Fix edge case cleanly",
    preset: "bugfix",
    role: "qa-engineer",
    permission: "ask",
    planBeforeEdit: false,
    deadlineKind: "minutes",
    deadlineMinutes: 15,
    network: "denied",
    usageTracked: true,
    overrideBadge: false,
    ...overrides,
  };
}

describe("FakeCycleTransport", () => {
  it("runs deterministic cycle stages, pre-plan gate, question FIFO queue, permission scopes, budget and stop", () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);

    const transport = new FakeCycleTransport();
    const run = transport.startCycle({
      cycleId: "c-det-1",
      folderId: "f-1",
      folderToken: "sha256:11112222",
      folderName: "project-a",
      draft: makeDraft({ planBeforeEdit: true }),
      scenario: {
        emitStage: true,
        emitBudgetWarning: true,
        permissionRisk: "low",
      },
    });

    expect(run.state).toBe("waiting_plan");
    expect(run.stages).toHaveLength(2);
    expect(run.budgetWarning?.pct).toBe(82);

    // Enqueue second folder fails? No, same folder second cycle fails with cycle_active.
    expect(() =>
      transport.startCycle({
        cycleId: "c-det-2",
        folderId: "f-1",
        folderToken: "sha256:11112222",
        folderName: "project-a",
        draft: makeDraft(),
      }),
    ).toThrow(/cycle_active/);

    // Approve plan
    const running = transport.approvePlan("c-det-1", "approve");
    expect(running.state).toBe("running");

    // Push two FIFO questions
    transport.pushQuestion("c-det-1", {
      question_id: "q1",
      text: "First?",
      step: 2,
      branch: "main",
      source: "root",
      options: [{ id: "a", label: "Alpha" }],
    });
    transport.pushQuestion("c-det-1", {
      question_id: "q2",
      text: "Second?",
      step: 2,
      branch: "main",
      source: "root",
    });
    const afterQ1 = transport.answerQuestion("c-det-1", "q1", { optionId: "a" });
    expect(afterQ1.state).toBe("waiting_user");
    const afterQ2 = transport.answerQuestion("c-det-1", "q2", { text: "custom" });
    expect(afterQ2.state).toBe("running");

    // Push high-risk permission -> only allow_once / deny
    transport.pushPermission("c-det-1", {
      permission_id: "perm-hi",
      action: "write",
      reason: "high risk edit",
      risk: "high",
      files: ["src/a.ts"],
      expires_at: new Date(Date.now() + 60_000).toISOString(),
    });
    expect(() => transport.resolvePermission("c-det-1", "perm-hi", "allow_session")).toThrow(/forbidden/);
    const afterPerm = transport.resolvePermission("c-det-1", "perm-hi", "deny", "unsafe path");
    expect(afterPerm.state).toBe("running");

    // Raise limit clears warning
    const raised = transport.updateLimits("c-det-1", 10_000);
    expect(raised.budgetWarning).toBeNull();

    // Stop interrupt sets aborted + effect=none
    const stopped = transport.stop("c-det-1", "interrupt");
    expect(stopped.state).toBe("stopped");
    expect(stopped.partial).toBe(true);
    expect(stopped.aborted).toBe(true);
    expect(stopped.effect).toBe("none");
    expect(fetchSpy).not.toHaveBeenCalled();

    vi.unstubAllGlobals();
  });

  it("handles deferred interrupt and budget_exceeded fuse deterministically", () => {
    const transport = new FakeCycleTransport();
    const fuseRun = transport.startCycle({
      cycleId: "c-fuse",
      folderId: "f-fuse",
      folderToken: "sha256:fuse",
      folderName: "fuse-repo",
      draft: makeDraft(),
      scenario: { triggerBudgetFuse: true },
    });
    expect(fuseRun.state).toBe("stopped");
    expect(fuseRun.partial).toBe(true);
    expect(fuseRun.stopReason).toBe("budget_exceeded");

    const deferredRun = transport.startCycle({
      cycleId: "c-def",
      folderId: "f-def",
      folderToken: "sha256:def",
      folderName: "def-repo",
      draft: makeDraft(),
      scenario: { deferInterrupt: true },
    });
    expect(deferredRun.state).toBe("running");
    const afterStop = transport.stop("c-def", "interrupt");
    expect(afterStop.aborted).toBe(false);
    expect(afterStop.effect).toBe("applied");
    expect(afterStop.stopReason).toBe("user");
  });
});
