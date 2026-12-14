import { describe, expect, it } from "vitest";
import { newRealRun, projectCycleEvent } from "../../src/renderer/cycle/reducer";
import { foreignClaims } from "../../src/renderer/shell/fileClaims";

describe("live sidecar display metadata", () => {
  it("projects a stalled worker, matching claim time and completed suggestions", () => {
    const running = { ...newRealRun("cycle1", "folder1"), state: "running" as const };
    const idle = projectCycleEvent(running, {
      event: "heartbeat", seq: 1, idle: "stalled",
      claims: [{ path: "notes.txt", worker_id: "worker1", tab_id: "tab2", expires_at: 120 }],
    });
    expect(idle.idle).toBe("stalled");
    expect(foreignClaims(idle.claims, "tab1", 119000)).toEqual([
      { path: "notes.txt", workerId: "worker1", tabId: "tab2", expiresAt: 120000 },
    ]);
    expect(foreignClaims(idle.claims, "tab1", 120000)).toEqual([]);
    const done = projectCycleEvent(idle, {
      event: "finished", seq: 2, partial: false, stop_reason: "finish", summary: "Done",
      suggestions: [{ label: "Review notes", prompt: "Review the notes." }],
    });
    expect(done.idle).toBe("active");
    expect(done.claims).toEqual([]);
    expect(done.suggestions?.[0]?.label).toBe("Review notes");
  });
});
